"""SafeFetcher: Registry에 등록·활성화된 출처만 요청하는 SSRF 방어 HTTPS 조회기.

이 모듈은 **네트워크 라이브러리를 임포트하는 유일한 운영 모듈**이다(`socket`, `ssl`, `http.client`). 그러나 임포트하는 것만으로는
어떤 연결도 만들지 않으며, 아무 곳에서도 기본 인스턴스를 만들지 않는다: `SafeFetcher`는 resolver와 transport를 **반드시** 직접
받는다(기본값 없음). 실제 구현(`SystemResolver`, `PinnedHttpsTransport`, `SafeFetcher.system()`)은 이 파일 밖의 운영 코드가
호출하지 않으며(정적 테스트로 고정), 현재 Registry가 비어 있으므로 호출하더라도 첫 단계에서 차단된다.

요청 하나(`fetch`)의 단계 — 모든 단계가 실패하면 예외 없이 `FetchResult(ok=False, code=...)`로 차단한다(fail-closed)
1. URL: `source_registry.check_public_link`(P5-1 `validate_url`: https, 포트 443, 사용자 정보·쿼리·프래그먼트·IP·내부 도메인 거부).
2. Registry: `decide_url` — 등록되고 활성화됐고 라이선스가 승인됐고 이용 범위에 `use`가 있는 출처의 정확히 일치하는 호스트만.
3. robots.txt: 같은 파이프라인으로 조회한다(404/410만 "파일 없음=허용", 그 외 조회 실패·4xx·5xx·타임아웃·사용 불가 형식은 모두 차단).
   24시간 캐시(성공만). `Crawl-delay`와 호스트별 최소 간격을 지킨다.
4. DNS: 호스트를 **요청마다 한 번** 해석하고 모든 결과가 공인 주소(IPv4/IPv6, 특수·사설·루프백·링크로컬·멀티캐스트·예약·문서화·
   NAT64·6to4·Teredo·IPv4-mapped 제외)일 때만 진행한다. 하나라도 비공인이면 차단한다(혼합 응답 포함).
5. 연결: 검증한 IP로 **고정**해 TCP 연결하고(재해석 없음 → DNS 재바인딩 방지) TLS는 원래 호스트 이름으로 SNI와 인증서 검증을 한다.
   `Host` 헤더도 원래 호스트다.
6. 응답: 상태 줄·헤더 크기, 본문 크기, 연결/읽기/전체 시간, 콘텐츠 유형(허용 목록), `Content-Encoding`(identity만)을 제한한다.
   4xx/5xx·HEAD 응답은 본문을 읽지 않는다.
7. 리다이렉트: 자동으로 따라가지 않는다. 301/302/303/307/308은 `Location`을 직접 해석해 **1~6단계를 처음부터** 다시 거치며,
   횟수 상한·루프 감지·요청 예산이 있다.

한계(문서화): DNS 해석(`getaddrinfo`)에는 시간 제한이 없다. HTTP/1.1만, 프록시·쿠키·인증·keep-alive·압축 미지원, 동시 호출은
지원하지 않는다(스레드 안전하지 않음). robots 캐시는 메모리 안에만 있다. 인증서 검증은 시스템 CA를 쓴다.
"""

from __future__ import annotations

import http.client
import io
import ipaddress
import socket
import ssl
import time
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlsplit

import robots_matcher
from content_quality import StatusProvider
from source_registry import check_public_link, decide_url

USER_AGENT = "MUWA-source-fetch/1.0"
ROBOTS_AGENT = "MUWA-source-fetch"  # robots.txt 그룹 매칭용 제품 토큰
HTTPS_PORT = 443

REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
SKIP_BODY_STATUSES = frozenset({204, 304})
STATUS_FALLBACK_TO_GET = frozenset({400, 403, 405, 501})
MAX_ADDRESSES = 16
MAX_LOCATION_LEN = 2048

DEFAULT_CONTENT_TYPES = (
    "text/html", "application/xhtml+xml", "text/plain", "application/json", "application/xml", "text/xml",
    "application/rss+xml", "application/atom+xml",
)

BLOCK_CODES = (
    "url_invalid", "source_invalid", "source_unregistered", "source_disabled", "license_unverified",
    "use_not_permitted", "registry_missing", "registry_corrupt", "registry_schema", "registry_error",
    "method_not_allowed", "dns_failed", "ip_not_public", "robots_disallowed", "robots_unavailable",
    "robots_unusable", "crawl_delay_too_long", "redirect_invalid", "redirect_loop", "redirect_limit",
    "content_type_not_allowed", "content_encoding_not_allowed", "response_too_large", "header_too_large",
    "timeout", "tls_error", "transport_error", "request_budget", "internal_error",
)

# ---------------------------------------------------------------------------
# 공인 IP 판정
# ---------------------------------------------------------------------------

_V4_BLOCKED = tuple(ipaddress.ip_network(n) for n in (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12", "192.0.0.0/24",
    "192.0.2.0/24", "192.88.99.0/24", "192.168.0.0/16", "198.18.0.0/15", "198.51.100.0/24", "203.0.113.0/24",
    "224.0.0.0/4", "240.0.0.0/4", "255.255.255.255/32",
))
_V6_BLOCKED = tuple(ipaddress.ip_network(n) for n in (
    "::/128", "::1/128", "::ffff:0:0/96", "64:ff9b::/96", "64:ff9b:1::/48", "100::/64", "2001::/23", "2001:db8::/32",
    "2002::/16", "3fff::/20", "fc00::/7", "fe80::/10", "fec0::/10", "ff00::/8",
))


def ip_block_reason(value):
    """공인 주소면 None, 아니면 사유 문자열. 정규 형태의 IPv4/IPv6 문자열만 받는다(구현이 풀어 주지 않는다)."""
    if type(value) is not str or not value or "%" in value or "/" in value:
        return "invalid_ip"
    try:
        ip = ipaddress.ip_address(value)
    except ValueError:
        return "invalid_ip"
    if str(ip) != value:  # "127.1"·"0x7f000001"은 파싱 단계에서, 대소문자·0 압축이 다른 형태는 여기서 거부한다
        return "invalid_ip"
    for net in (_V4_BLOCKED if ip.version == 4 else _V6_BLOCKED):
        if ip in net:
            return "special_range"
    if not ip.is_global:
        return "not_global"
    return None


def is_public_ip(value) -> bool:
    return ip_block_reason(value) is None


# ---------------------------------------------------------------------------
# 설정·결과 타입
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FetchPolicy:
    connect_timeout: float = 5.0
    read_timeout: float = 10.0
    total_timeout: float = 20.0  # 요청 하나
    overall_timeout: float = 60.0  # fetch 한 번(robots·리다이렉트 포함)
    max_header_bytes: int = 16 * 1024
    max_body_bytes: int = 1024 * 1024
    max_redirects: int = 3
    max_requests: int = 10  # fetch 한 번에 보낼 수 있는 요청 수(robots·리다이렉트 포함)
    min_interval: float = 1.0  # 같은 호스트 요청 사이 최소 간격(초)
    max_crawl_wait: float = 30.0  # robots Crawl-delay가 이보다 크면 차단
    robots_ttl: float = 86400.0
    content_types: tuple = DEFAULT_CONTENT_TYPES

    def __post_init__(self):
        checks = (
            (0 < self.connect_timeout <= 30), (0 < self.read_timeout <= 60), (0 < self.total_timeout <= 120),
            (0 < self.overall_timeout <= 300), (1024 <= self.max_header_bytes <= 64 * 1024),
            (1 <= self.max_body_bytes <= 8 * 1024 * 1024), (0 <= self.max_redirects <= 5), (1 <= self.max_requests <= 20),
            (0 <= self.min_interval <= 60), (0 < self.max_crawl_wait <= 120), (0 < self.robots_ttl <= 86400),
            (isinstance(self.content_types, tuple) and self.content_types
             and all(isinstance(t, str) and t == t.lower() and "/" in t and ";" not in t for t in self.content_types)),
        )
        if not all(checks):
            raise ValueError("invalid FetchPolicy")


@dataclass(frozen=True)
class FetchRequest:
    ip: str
    port: int
    host: str
    method: str
    path: str
    connect_timeout: float
    read_timeout: float
    total_timeout: float
    max_header_bytes: int
    max_body_bytes: int
    accept: str


@dataclass(frozen=True)
class RawResponse:
    status: int
    headers: tuple  # ((이름, 값), ...) 순서·중복 유지
    body: bytes


@dataclass(frozen=True)
class FetchResult:
    ok: bool  # 차단되지 않고 HTTP 응답을 받았다(상태 코드는 별개)
    code: str  # "ok" 또는 차단 사유
    status: int = 0
    final_url: str = ""
    content_type: str = ""
    body: bytes = b""
    redirects: tuple = ()
    requests_made: int = 0


class TransportError(Exception):
    """transport가 던지는 고정 코드 오류."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class FetchBlocked(RuntimeError):
    """`StatusProvider`가 차단을 알릴 때 던진다. 입력 값은 담지 않는다."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code if code in BLOCK_CODES else "internal_error"


class _Blocked(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code if code in BLOCK_CODES else "internal_error"


# ---------------------------------------------------------------------------
# 실제 구현: resolver, transport (테스트에서는 가짜로 대체한다)
# ---------------------------------------------------------------------------


class SystemResolver:
    """`socket.getaddrinfo`로 호스트를 해석한다(시간 제한 없음 — 한계로 문서화)."""

    def __init__(self, getaddrinfo=None):
        self._getaddrinfo = getaddrinfo or socket.getaddrinfo

    def resolve(self, host: str, port: int) -> list:
        infos = self._getaddrinfo(host, port, type=socket.SOCK_STREAM)
        out = []
        for info in infos:
            addr = info[4][0]
            if addr not in out:
                out.append(addr)
        return out


class _BudgetExceeded(Exception):
    pass


class _BoundedRaw(io.RawIOBase):
    """소켓을 읽되 전체 시간과 헤더 바이트 예산을 넘으면 중단한다."""

    def __init__(self, sock, clock, deadline, header_budget):
        super().__init__()
        self._sock = sock
        self._clock = clock
        self._deadline = deadline
        self.budget = header_budget  # None이면 무제한(본문 단계)

    def readable(self):
        return True

    def readinto(self, buf):
        if self._clock() > self._deadline:
            raise TimeoutError("deadline")
        data = self._sock.recv(len(buf))
        n = len(data)
        if self.budget is not None:
            self.budget -= n
            if self.budget < 0:
                raise _BudgetExceeded()
        buf[:n] = data
        return n


class _FileShim:
    """`http.client.HTTPResponse`가 요구하는 `makefile` 하나만 제공한다."""

    def __init__(self, reader):
        self._reader = reader

    def makefile(self, *args, **kwargs):
        return self._reader


_PATH_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._~/%:+-")
_HOST_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789.-")


class PinnedHttpsTransport:
    """검증한 IP에 연결을 고정하고(`req.ip`) TLS는 `req.host`로 SNI·인증서 검증을 한다.

    `connect(address, timeout)`·`tls_wrap(sock, server_hostname)`·`clock`은 테스트용 주입점이며 기본은 실제 구현이다.
    """

    def __init__(self, *, connect=None, tls_wrap=None, clock=None, ssl_context=None):
        self._connect = connect or socket.create_connection
        self.ssl_context = None  # 기본 TLS 래퍼를 쓸 때만 설정된다(인증서·호스트 이름 검증, TLS 1.2 이상)
        if tls_wrap is None:
            ctx = ssl_context or ssl.create_default_context()
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            self.ssl_context = ctx

            def tls_wrap(sock, server_hostname):
                return ctx.wrap_socket(sock, server_hostname=server_hostname)
        self._wrap = tls_wrap
        self._clock = clock or time.monotonic

    def _request_bytes(self, req: FetchRequest) -> bytes:
        if req.method not in ("GET", "HEAD") or not req.path.startswith("/") or set(req.path) - _PATH_CHARS \
                or not req.host or set(req.host) - _HOST_CHARS or req.port != HTTPS_PORT:
            raise TransportError("transport_error")
        lines = (f"{req.method} {req.path} HTTP/1.1", f"Host: {req.host}", f"User-Agent: {USER_AGENT}",
                 f"Accept: {req.accept}", "Accept-Encoding: identity", "Connection: close", "", "")
        return "\r\n".join(lines).encode("ascii")

    def request(self, req: FetchRequest, accept) -> RawResponse:
        payload = self._request_bytes(req)
        deadline = self._clock() + req.total_timeout
        sock = None
        response = None
        reader = None
        error = None
        result = None
        try:
            sock = self._connect((req.ip, req.port), req.connect_timeout)
            sock = self._wrap(sock, req.host)
            sock.settimeout(req.read_timeout)
            sock.sendall(payload)
            raw = _BoundedRaw(sock, self._clock, deadline, req.max_header_bytes + 4096)
            reader = io.BufferedReader(raw, buffer_size=4096)
            response = http.client.HTTPResponse(_FileShim(reader), method=req.method)
            response.begin()
            raw.budget = None
            status = response.status
            expected = response.length  # Content-Length가 있으면 그 값, 아니면 None(chunked·연결 종료까지)
            headers = tuple((str(k), str(v)) for k, v in response.getheaders())
            code, want_body = accept(status, headers)
            if code:
                raise TransportError(code)
            body = b""
            if want_body and req.method != "HEAD":
                parts, total = [], 0
                while True:
                    chunk = response.read(min(8192, req.max_body_bytes + 1 - total))
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > req.max_body_bytes:
                        raise TransportError("response_too_large")
                    parts.append(chunk)
                body = b"".join(parts)
                if expected is not None and len(body) != expected:
                    raise TransportError("transport_error")  # 연결이 일찍 끊겨 본문이 잘렸다
            result = RawResponse(status, headers, body)
        except TransportError as e:
            error = e.code
        except _BudgetExceeded:
            error = "header_too_large"
        except TimeoutError:
            error = "timeout"
        except ssl.SSLError:
            error = "tls_error"
        except (OSError, http.client.HTTPException, ValueError):
            error = "transport_error"
        finally:
            for closable in (response, reader, sock):  # 응답 → 버퍼 → 소켓 순으로 닫는다
                if closable is not None:
                    try:
                        closable.close()
                    except (OSError, ValueError):
                        pass
        if error is not None:
            raise TransportError(error)
        return result


# ---------------------------------------------------------------------------
# SafeFetcher
# ---------------------------------------------------------------------------


@dataclass
class _Budget:
    left: int
    used: int = 0

    def take(self):
        if self.left <= 0:
            raise _Blocked("request_budget")
        self.left -= 1
        self.used += 1


@dataclass(frozen=True)
class _Response:
    status: int
    headers: dict = field(default_factory=dict)  # 소문자 이름 -> 값 목록
    body: bytes = b""


def _single(headers: dict, name: str):
    values = headers.get(name, [])
    return values[0] if len(values) == 1 else None


class SafeFetcher:
    def __init__(self, *, resolver, transport, policy: FetchPolicy | None = None, clock=None, sleep=None):
        self._resolver = resolver
        self._transport = transport
        self.policy = policy or FetchPolicy()
        self._clock = clock or time.monotonic
        self._sleep = sleep or time.sleep
        self._robots: dict = {}  # host -> (만료 시각, Robots | None[파일 없음])
        self._last_request: dict = {}  # host -> 마지막 요청 시각

    @classmethod
    def system(cls, policy: FetchPolicy | None = None):
        """실제 DNS·소켓을 쓰는 인스턴스. 운영 코드는 아직 호출하지 않는다(Registry가 비어 있어 호출해도 차단된다)."""
        return cls(resolver=SystemResolver(), transport=PinnedHttpsTransport(), policy=policy)

    # -- 공개 API ----------------------------------------------------------

    def fetch(self, url, *, method: str = "GET", use: str = "link") -> FetchResult:
        """URL을 안전하게 조회한다. 어떤 실패도 예외 없이 `ok=False` 결과로 돌려준다."""
        budget = _Budget(self.policy.max_requests)
        started = self._clock()
        try:
            if method not in ("GET", "HEAD"):
                raise _Blocked("method_not_allowed")
            return self._fetch(url, method, use, budget, started, check_robots=True)
        except _Blocked as e:
            return FetchResult(False, e.code, requests_made=budget.used)
        except Exception:
            return FetchResult(False, "internal_error", requests_made=budget.used)

    def status_provider(self, use: str = "link") -> StatusProvider:
        """`content_quality.check_url/filter_items`에 주입할 수 있는 유일한 상태 확인기."""
        return _SafeStatus(self, use)

    # -- 내부 ----------------------------------------------------------------

    def _validate(self, url, use):
        clean, _reason = check_public_link(url)
        if not clean:
            raise _Blocked("url_invalid")
        decision = decide_url(clean, use)
        if not decision.allowed:
            raise _Blocked(decision.code)
        parts = urlsplit(clean)
        return clean, parts.hostname, (parts.path or "/")

    def _fetch(self, url, method, use, budget, started, *, check_robots):
        current = url
        seen = set()
        chain = []
        for hop in range(self.policy.max_redirects + 1):
            if self._clock() - started > self.policy.overall_timeout:
                raise _Blocked("timeout")
            try:
                clean, host, path = self._validate(current, use)
            except _Blocked as e:
                raise _Blocked("redirect_invalid" if hop > 0 and e.code == "url_invalid" else e.code)
            if clean in seen:
                raise _Blocked("redirect_loop")
            seen.add(clean)
            delay = self._check_robots(host, path, use, budget, started) if check_robots else 0.0
            response = self._request(host, path, method, budget, kind="page" if check_robots else "robots",
                                     crawl_delay=delay)
            if response.status in REDIRECT_STATUSES:
                if hop >= self.policy.max_redirects:
                    raise _Blocked("redirect_limit")
                current = self._redirect_target(clean, response.headers)
                chain.append(current)
                continue
            ctype = (_single(response.headers, "content-type") or "").split(";")[0].strip().lower()
            body = response.body if 200 <= response.status < 300 and method == "GET" else b""
            return FetchResult(True, "ok", response.status, clean, ctype, body, tuple(chain), budget.used)
        raise _Blocked("redirect_limit")

    def _redirect_target(self, base, headers):
        location = _single(headers, "location")
        if not location or len(location) > MAX_LOCATION_LEN or location != location.strip() \
                or any(ord(c) < 0x21 or ord(c) > 0x7e or c == "\\" for c in location):
            raise _Blocked("redirect_invalid")
        return urljoin(base, location)

    def _resolve(self, host):
        failed = False
        try:
            answers = self._resolver.resolve(host, HTTPS_PORT)
        except Exception:
            failed = True
            answers = None
        if failed or not isinstance(answers, (list, tuple)) or not answers or len(answers) > MAX_ADDRESSES:
            raise _Blocked("dns_failed")
        for ip in answers:
            if ip_block_reason(ip) is not None:  # 하나라도 비공인이면 전체를 거부한다(혼합 응답)
                raise _Blocked("ip_not_public")
        return answers[0]

    def _wait(self, host, extra_delay=0.0):
        delay = max(self.policy.min_interval, extra_delay)
        last = self._last_request.get(host)
        if last is not None:
            remaining = delay - (self._clock() - last)
            if remaining > 0:
                self._sleep(remaining)

    @staticmethod
    def _inspect(status, headers, method, allowed, max_body):
        """응답 헤더 검사. (차단 코드 | None, 본문을 읽을지). transport와 SafeFetcher가 같은 규칙을 각각 적용한다."""
        multi = {}
        for name, value in headers:
            multi.setdefault(str(name).lower(), []).append(str(value))
        if status in REDIRECT_STATUSES or status in SKIP_BODY_STATUSES or not 200 <= status < 300:
            return None, False, multi  # 리다이렉트·오류 응답은 본문을 읽지 않는다
        if method == "HEAD":
            return None, False, multi
        encoding = multi.get("content-encoding")
        if encoding and any(v.strip().lower() not in ("", "identity") for v in encoding):
            return "content_encoding_not_allowed", False, multi
        ctype = _single(multi, "content-type")
        if ctype is None or ctype.split(";")[0].strip().lower() not in allowed:
            return "content_type_not_allowed", False, multi
        lengths = multi.get("content-length")
        if lengths:
            first = lengths[0].strip()
            if len(set(v.strip() for v in lengths)) != 1 or not (first.isascii() and first.isdigit()):
                return "transport_error", False, multi
            if int(first) > max_body:
                return "response_too_large", False, multi
        return None, True, multi

    def _request(self, host, path, method, budget, *, kind, crawl_delay=0.0):
        budget.take()
        ip = self._resolve(host)  # 요청마다 한 번만 해석하고, 아래 연결은 이 IP에 고정한다
        self._wait(host, crawl_delay)
        policy = self.policy
        is_robots = kind == "robots"
        max_body = robots_matcher.MAX_BYTES if is_robots else policy.max_body_bytes
        allowed = ("text/plain",) if is_robots else policy.content_types
        req = FetchRequest(ip=ip, port=HTTPS_PORT, host=host, method=method, path=path,
                           connect_timeout=policy.connect_timeout, read_timeout=policy.read_timeout,
                           total_timeout=policy.total_timeout, max_header_bytes=policy.max_header_bytes,
                           max_body_bytes=max_body, accept="text/plain" if is_robots else "*/*")

        def accept(status, headers):
            code, want, _multi = self._inspect(status, headers, method, allowed, max_body)
            return code, want

        error = None
        raw = None
        try:
            raw = self._transport.request(req, accept)
        except TransportError as e:
            error = e.code
        except Exception:
            error = "transport_error"
        self._last_request[host] = self._clock()
        if error is not None:
            raise _Blocked(error)
        if not isinstance(raw, RawResponse) or type(raw.status) is not int or not isinstance(raw.body, bytes) \
                or not isinstance(raw.headers, tuple):
            raise _Blocked("transport_error")
        # 방어적 재검사: transport가 accept를 호출하지 않았거나 잘못 구현돼도 같은 규칙을 적용한다.
        code, want, multi = self._inspect(raw.status, raw.headers, method, allowed, max_body)
        if code:
            raise _Blocked(code)
        if len(raw.body) > max_body:
            raise _Blocked("response_too_large")
        return _Response(raw.status, multi, raw.body if want else b"")

    # -- robots.txt -------------------------------------------------------------

    def _check_robots(self, host, path, use, budget, started):
        """robots.txt로 허용 여부를 판정한다. 반환: 페이지 요청 전에 지킬 Crawl-delay(초). 차단이면 _Blocked."""
        robots = self._robots_for(host, use, budget, started)
        if robots is None:  # robots.txt 없음(404/410) = 제한 없음
            return 0.0
        failed = False
        allowed = False
        try:
            allowed = robots.is_allowed(ROBOTS_AGENT, path)
        except robots_matcher.RobotsError:
            failed = True
        if failed:
            raise _Blocked("robots_unusable")
        if not allowed:
            raise _Blocked("robots_disallowed")
        delay = robots.crawl_delay(ROBOTS_AGENT) or 0.0
        if delay > self.policy.max_crawl_wait:
            raise _Blocked("crawl_delay_too_long")
        return float(delay)

    def _robots_for(self, host, use, budget, started):
        cached = self._robots.get(host)
        now = self._clock()
        if cached is not None and now < cached[0]:
            return cached[1]
        failed = False
        result = None
        try:
            result = self._fetch_robots(host, use, budget, started)
        except _Blocked:
            failed = True
        if failed:
            raise _Blocked("robots_unavailable")
        if result is _NO_ROBOTS:
            robots = None
        else:
            parse_failed = False
            robots = None
            try:
                robots = robots_matcher.parse(result).ensure_usable()
            except robots_matcher.RobotsError:
                parse_failed = True
            if parse_failed:
                raise _Blocked("robots_unusable")
        self._robots[host] = (self._clock() + self.policy.robots_ttl, robots)
        return robots

    def _fetch_robots(self, host, use, budget, started):
        """robots.txt를 같은 파이프라인(1~6단계, robots 검사만 제외)으로 조회한다."""
        result = self._fetch(f"https://{host}/robots.txt", "GET", use, budget, started, check_robots=False)
        if result.status in (404, 410):
            return _NO_ROBOTS
        if result.status != 200:  # 200만 성공으로 본다(204 등 다른 2xx도 조회 실패로 취급)
            raise _Blocked("robots_unavailable")
        return result.body


_NO_ROBOTS = object()


class _SafeStatus(StatusProvider):
    """HEAD로 상태를 확인하고, 일부 상태(400/403/405/501)는 GET으로 한 번 더 확인한다. 차단되면 FetchBlocked."""

    def __init__(self, fetcher: SafeFetcher, use: str):
        self._fetcher = fetcher
        self._use = use

    def __call__(self, url) -> int:
        result = self._fetcher.fetch(url, method="HEAD", use=self._use)
        if result.ok and result.status in STATUS_FALLBACK_TO_GET:
            result = self._fetcher.fetch(url, method="GET", use=self._use)
        if not result.ok:
            raise FetchBlocked(result.code)
        return result.status
