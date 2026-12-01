"""SafeFetcher(P5-4): Registry 게이트, 공인 IP 검증, DNS 재바인딩 방지(IP 고정), 수동 리다이렉트 재검증, robots.txt,
크기·시간·콘텐츠 유형 제한, 상태 확인기 연동.

DNS·HTTP·TLS는 모두 가짜 resolver/transport/socket으로만 실행한다. 실제 네트워크·프로세스 호출이 일어나면 실패한다.
"""

import ast
import collections
import contextlib
import hashlib
import http.client
import io
import json
import socket
import ssl
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

import content_quality as cq
import safe_fetch as sf
import source_registry
from dates import WeekPeriod
from tests.fetch_stubs import StubStatus
from tests.test_source_registry import lic, reg, src

ROOT = Path(__file__).resolve().parent.parent
PERIOD = WeekPeriod(year=2026, week_label="2026-09-W3", start=date(2026, 9, 21), end=date(2026, 9, 27))

PUBLIC_V4 = "93.184.216.34"
PUBLIC_V4_B = "8.8.8.8"
PUBLIC_V6 = "2606:4700:4700::1111"
HOST = "news.example.com"
OTHER = "other.example.com"
OFF = "off.example.com"


# ---------------------------------------------------------------------------
# 가짜 부품
# ---------------------------------------------------------------------------


class FakeClock:
    def __init__(self, start=1000.0):
        self.now = start
        self.sleeps = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


class Seq:
    """호출 순서대로 다른 답을 돌려주는 resolver 항목(마지막 답을 반복한다)."""

    def __init__(self, *answers):
        self.answers = answers


class FakeResolver:
    def __init__(self, table=None):
        self.table = dict(table or {})
        self.calls = []

    def resolve(self, host, port):
        index = sum(1 for h, _ in self.calls if h == host)
        self.calls.append((host, port))
        value = self.table.get(host, [])
        if isinstance(value, Seq):
            value = value.answers[min(index, len(value.answers) - 1)]
        if isinstance(value, Exception):
            raise value
        return value


def html(body=b"<html>ok</html>", status=200, ctype="text/html; charset=utf-8", headers=()):
    base = [("Content-Type", ctype)] if ctype is not None else []
    return sf.RawResponse(status, tuple(base) + tuple(headers), body)


def redirect(location, status=302, extra=()):
    hdr = (("Location", location),) if location is not None else ()
    return sf.RawResponse(status, hdr + tuple(extra), b"")


def robots(text, status=200, ctype="text/plain; charset=utf-8"):
    return html(text.encode("utf-8") if isinstance(text, str) else text, status=status, ctype=ctype)


def missing_robots():
    return sf.RawResponse(404, (("Content-Type", "text/html"),), b"")


class FakeTransport:
    """(host, path) → RawResponse | 예외 | 함수 | 순서대로 쓰는 list. `accept`를 실제 transport처럼 호출한다."""

    def __init__(self, routes=None, enforce_limits=True):
        self.routes = dict(routes or {})
        self.requests = []
        self.enforce_limits = enforce_limits

    def request(self, req, accept):
        self.requests.append(req)
        route = self.routes.get((req.host, req.path))
        if route is None and req.path == "/robots.txt":
            route = missing_robots()
        if isinstance(route, list):
            index = sum(1 for r in self.requests[:-1] if (r.host, r.path) == (req.host, req.path))
            route = route[min(index, len(route) - 1)]
        if callable(route) and not isinstance(route, sf.RawResponse):
            route = route(req)
        if isinstance(route, Exception):
            raise route
        if route is None:
            raise sf.TransportError("transport_error")
        if not self.enforce_limits:
            return route
        code, want = accept(route.status, route.headers)
        if code:
            raise sf.TransportError(code)
        body = route.body if want and req.method != "HEAD" else b""
        if len(body) > req.max_body_bytes:
            raise sf.TransportError("response_too_large")
        return sf.RawResponse(route.status, route.headers, body)


def registry_two_sources():
    return reg(
        src(),
        src(id="news_b", name="Other News", domains=[OTHER], license=lic(evidence_url="https://other.example.com/terms"),
            attribution={"required": False, "text": ""}),
        src(id="news_off", name="Off News", enabled=False, domains=[OFF], permitted_use=["link"],
            license=lic(status="pending", type="unknown", evidence_url="", reviewed_on="", reviewed_by=""),
            attribution={"required": False, "text": ""}),
    )


class FetchCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.trips = []

        def trip(*a, **k):
            self.trips.append(a[:1])
            raise AssertionError("real network/process call attempted")

        for target in ("socket.socket.connect", "socket.socket.connect_ex", "socket.create_connection",
                       "socket.getaddrinfo", "socket.gethostbyname", "urllib.request.urlopen",
                       "http.client.HTTPConnection.connect", "ssl.SSLContext.wrap_socket", "subprocess.Popen"):
            p = mock.patch(target, side_effect=trip)
            p.start()
            self.addCleanup(p.stop)
        self.before = snapshot()

    def tearDown(self):
        self.assertEqual(self.trips, [])
        self.assertEqual(snapshot(), self.before)

    def use_registry(self, data=None, name="r.json"):
        p = self.dir / name
        p.write_text(json.dumps(data if data is not None else registry_two_sources()), encoding="utf-8")
        patcher = mock.patch.object(source_registry, "REGISTRY_PATH", str(p))
        patcher.start()
        self.addCleanup(patcher.stop)
        return p

    def make(self, routes=None, dns=None, policy=None, registry=True, enforce_limits=True):
        if registry:
            self.use_registry()
        self.clock = FakeClock()
        table = {HOST: [PUBLIC_V4], OTHER: [PUBLIC_V4_B], OFF: [PUBLIC_V4]}
        table.update(dns or {})
        self.resolver = FakeResolver(table)
        self.transport = FakeTransport(routes, enforce_limits=enforce_limits)
        policy = policy or sf.FetchPolicy(min_interval=0.0)
        self.fetcher = sf.SafeFetcher(resolver=self.resolver, transport=self.transport, policy=policy,
                                      clock=self.clock, sleep=self.clock.sleep)
        return self.fetcher

    def page_requests(self):
        return [r for r in self.transport.requests if r.path != "/robots.txt"]


def snapshot():
    files = []
    for d in ("data", "ops", "api"):
        base = ROOT / d
        if base.exists():
            files += sorted(p for p in base.rglob("*") if p.is_file())
    return {str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest() for p in files}


# ---------------------------------------------------------------------------
# 공인 IP 판정
# ---------------------------------------------------------------------------


class TestIpClassification(unittest.TestCase):
    PUBLIC = ("8.8.8.8", "1.1.1.1", "93.184.216.34", "172.32.0.1", "172.15.255.255", "100.63.255.255", "100.128.0.1",
              "192.0.1.1", "198.17.255.255", "198.20.0.1", "223.255.255.255", "126.255.255.255", "128.0.0.1",
              "2606:4700:4700::1111", "2001:4860:4860::8888", "2a00:1450:4001::1", "2620:fe::fe", "2400:cb00::1")
    SPECIAL = (
        "0.0.0.0", "0.1.2.3", "10.0.0.1", "10.255.255.255", "100.64.0.1", "100.127.255.255", "127.0.0.1", "127.255.255.254",
        "169.254.169.254", "169.254.0.1", "172.16.0.1", "172.31.255.255", "192.0.0.1", "192.0.0.9", "192.0.2.1",
        "192.88.99.1", "192.168.0.1", "192.168.255.255", "198.18.0.1", "198.19.255.255", "198.51.100.7", "203.0.113.9",
        "224.0.0.1", "239.255.255.250", "240.0.0.1", "255.255.255.254", "255.255.255.255",
        "::", "::1", "::ffff:127.0.0.1", "::ffff:8.8.8.8", "::ffff:0:8.8.8.8", "64:ff9b::808:808", "64:ff9b:1::1",
        "100::1", "2001::1", "2001:0:4136:e378:8000:63bf:3fff:fdd2", "2001:db8::1", "2002:7f00:1::1", "2002:808:808::1",
        "3fff::1", "fc00::1", "fd12:3456:789a::1", "fe80::1", "fec0::1", "ff02::1", "ff00::",
    )
    INVALID = ("127.1", "0x7f000001", "2130706433", "1.2.3", "1.2.3.4.5", " 8.8.8.8", "8.8.8.8 ", "8.8.8.8\n", "08.8.8.8",
               "", "[::1]", "8.8.8.8/32", "localhost", "example.com", "::1%1", "fe80::1%eth0", "2606:4700:4700::1111%1",
               "2606:4700:4700:0:0:0:0:1111", "2606:4700:4700::1111 ", "ＦＥ80::1", "８.8.8.8", "8.8.8.８", "::FFFF:1.2.3.4",
               "256.1.1.1", "1.1.1.-1", "0177.0.0.1", "0b1.0.0.1")

    def test_public_addresses_are_accepted(self):
        for ip in self.PUBLIC:
            with self.subTest(ip=ip):
                self.assertIsNone(sf.ip_block_reason(ip))
                self.assertTrue(sf.is_public_ip(ip))

    def test_special_purpose_addresses_are_rejected(self):
        for ip in self.SPECIAL:
            with self.subTest(ip=ip):
                self.assertIsNotNone(sf.ip_block_reason(ip))
                self.assertFalse(sf.is_public_ip(ip))

    def test_malformed_and_alternate_notations_are_rejected(self):
        for ip in self.INVALID:
            with self.subTest(ip=ip):
                self.assertEqual(sf.ip_block_reason(ip), "invalid_ip")
                self.assertFalse(sf.is_public_ip(ip))

    def test_non_string_inputs_are_rejected(self):
        for ip in (None, 5, b"8.8.8.8", ["8.8.8.8"], object(), 134744072, True):
            with self.subTest(ip=type(ip).__name__):
                self.assertEqual(sf.ip_block_reason(ip), "invalid_ip")

    def test_blocklists_are_version_independent(self):
        # `ipaddress.is_global`의 파이썬 버전별 차이에 의존하지 않도록 명시 목록이 먼저 거부한다.
        for ip in ("100.64.0.1", "198.18.0.1", "192.0.0.9", "2001::1", "64:ff9b::1", "2002::1"):
            self.assertEqual(sf.ip_block_reason(ip), "special_range")


# ---------------------------------------------------------------------------
# 게이트 순서·기본 차단
# ---------------------------------------------------------------------------


class TestGateOrder(FetchCase):
    def test_shipped_empty_registry_blocks_everything_without_dns_or_connect(self):
        resolver = FakeResolver({HOST: [PUBLIC_V4]})
        transport = FakeTransport()
        fetcher = sf.SafeFetcher(resolver=resolver, transport=transport)
        for url in (f"https://{HOST}/a", "https://a.com/x", "https://www.chosun.com/a/b"):
            result = fetcher.fetch(url)
            self.assertEqual((result.ok, result.code, result.status), (False, "source_unregistered", 0))
        self.assertEqual((resolver.calls, transport.requests), ([], []))

    def test_system_components_are_blocked_by_the_empty_registry_before_any_network(self):
        fetcher = sf.SafeFetcher.system()
        self.assertIsInstance(fetcher._resolver, sf.SystemResolver)
        self.assertIsInstance(fetcher._transport, sf.PinnedHttpsTransport)
        for url in (f"https://{HOST}/a", "https://127.0.0.1/a", "http://a.com/x"):
            self.assertFalse(fetcher.fetch(url).ok)
        self.assertEqual(fetcher.fetch(f"https://{HOST}/a").code, "source_unregistered")

    def test_constructor_requires_explicit_components(self):
        import inspect
        params = inspect.signature(sf.SafeFetcher.__init__).parameters
        for name in ("resolver", "transport"):
            self.assertEqual(params[name].kind, inspect.Parameter.KEYWORD_ONLY)
            self.assertIs(params[name].default, inspect.Parameter.empty)
        with self.assertRaises(TypeError):
            sf.SafeFetcher()
        with self.assertRaises(TypeError):
            sf.SafeFetcher(FakeResolver(), FakeTransport())

    def test_invalid_urls_are_rejected_before_registry_dns_or_connect(self):
        fetcher = self.make()
        for url in ("http://news.example.com/a", "https://news.example.com/a?x=1", "https://news.example.com/a#f",
                    "https://user@news.example.com/a", "https://news.example.com:8443/a", "https://127.0.0.1/a",
                    "https://[::1]/a", "https://localhost/a", "https://NEWS.example.com/a", "ftp://news.example.com/a",
                    "javascript:alert(1)", "file:///etc/passwd", "", None, 5, b"https://news.example.com/",
                    "https://news.example.com/한글", "https://news.example.com/" + "a" * 300):
            with self.subTest(url=repr(url)[:50]):
                result = fetcher.fetch(url)
                self.assertEqual((result.ok, result.code), (False, "url_invalid"))
        self.assertEqual((self.resolver.calls, self.transport.requests), ([], []))

    def test_unregistered_disabled_and_unpermitted_sources_are_blocked(self):
        fetcher = self.make({(HOST, "/a"): html()})
        self.assertEqual(fetcher.fetch("https://unknown.example.com/a").code, "source_unregistered")
        self.assertEqual(fetcher.fetch(f"https://www.{HOST}/a").code, "source_unregistered")  # 하위 도메인 불포함
        self.assertEqual(fetcher.fetch(f"https://{OFF}/a").code, "source_disabled")
        self.assertEqual(fetcher.fetch(f"https://{HOST}/a", use="full_text").code, "use_not_permitted")
        self.assertEqual(fetcher.fetch(f"https://{HOST}/a", use="video").code, "use_not_permitted")
        self.assertEqual((self.resolver.calls, self.transport.requests), ([], []))

    def test_registry_failures_block(self):
        for text, code in (("{", "registry_corrupt"), ("", "registry_corrupt"),
                           (json.dumps({"schema_version": 2, "sources": []}), "registry_schema")):
            with self.subTest(code=code):
                p = self.dir / "bad.json"
                p.write_text(text, encoding="utf-8")
                with mock.patch.object(source_registry, "REGISTRY_PATH", str(p)):
                    fetcher = self.make(registry=False)
                    self.assertEqual(fetcher.fetch(f"https://{HOST}/a").code, code)
        with mock.patch.object(source_registry, "REGISTRY_PATH", str(self.dir / "missing.json")):
            fetcher = self.make(registry=False)
            self.assertEqual(fetcher.fetch(f"https://{HOST}/a").code, "registry_missing")
        self.assertEqual((self.resolver.calls, self.transport.requests), ([], []))

    def test_only_get_and_head_are_allowed(self):
        fetcher = self.make({(HOST, "/a"): html()})
        for method in ("POST", "PUT", "DELETE", "OPTIONS", "CONNECT", "TRACE", "get", "head", "", None, 5):
            with self.subTest(method=method):
                self.assertEqual(fetcher.fetch(f"https://{HOST}/a", method=method).code, "method_not_allowed")
        self.assertEqual(self.transport.requests, [])

    def test_fetch_never_raises(self):
        fetcher = self.make({(HOST, "/a"): html()})
        with mock.patch.object(fetcher, "_fetch", side_effect=RuntimeError("secret-" + "x" * 30)):
            result = fetcher.fetch(f"https://{HOST}/a")
        self.assertEqual((result.ok, result.code), (False, "internal_error"))
        self.assertNotIn("secret", repr(result))
        self.assertEqual(sf.FetchBlocked("anything-else").code, "internal_error")

    def test_successful_fetch_returns_the_body_and_final_url(self):
        fetcher = self.make({(HOST, "/a/b"): html(b"<p>hello</p>")})
        result = fetcher.fetch(f"https://{HOST}/a/b")
        self.assertEqual((result.ok, result.code, result.status, result.content_type, result.body),
                         (True, "ok", 200, "text/html", b"<p>hello</p>"))
        self.assertEqual(result.final_url, f"https://{HOST}/a/b")
        self.assertEqual(result.redirects, ())
        self.assertEqual(result.requests_made, 2)  # robots.txt + 페이지
        head = self.make({(HOST, "/a/b"): html(b"<p>hello</p>")}).fetch(f"https://{HOST}/a/b", method="HEAD")
        self.assertEqual((head.ok, head.status, head.body), (True, 200, b""))


# ---------------------------------------------------------------------------
# DNS 검증과 IP 고정
# ---------------------------------------------------------------------------


class TestDnsAndPinning(FetchCase):
    def test_connection_is_pinned_to_the_validated_ip_with_the_original_host(self):
        fetcher = self.make({(HOST, "/a"): html()}, dns={HOST: [PUBLIC_V4, PUBLIC_V4_B]})
        self.assertTrue(fetcher.fetch(f"https://{HOST}/a").ok)
        self.assertEqual(self.resolver.calls, [(HOST, 443), (HOST, 443)])  # 요청마다 한 번(robots, 페이지)
        for req in self.transport.requests:
            self.assertEqual((req.ip, req.port, req.host), (PUBLIC_V4, 443, HOST))

    def test_each_request_uses_only_the_ip_of_its_own_resolution(self):
        fetcher = self.make({(HOST, "/a"): html()}, dns={HOST: Seq([PUBLIC_V4], [PUBLIC_V4_B])})
        self.assertTrue(fetcher.fetch(f"https://{HOST}/a").ok)
        self.assertEqual([r.ip for r in self.transport.requests], [PUBLIC_V4, PUBLIC_V4_B])

    def test_dns_rebinding_to_a_private_address_is_blocked_on_the_next_request(self):
        for private in ("127.0.0.1", "10.0.0.5", "169.254.169.254", "192.168.1.1", "::1", "fd00::1", "fe80::1"):
            with self.subTest(private=private):
                fetcher = self.make({(HOST, "/a"): html()}, dns={HOST: Seq([PUBLIC_V4], [private])})
                result = fetcher.fetch(f"https://{HOST}/a")
                self.assertEqual((result.ok, result.code), (False, "ip_not_public"))
                self.assertEqual([r.path for r in self.transport.requests], ["/robots.txt"])
                self.assertNotIn(private, [r.ip for r in self.transport.requests])

    def test_private_answer_on_the_first_resolution_never_reaches_the_transport(self):
        fetcher = self.make({(HOST, "/a"): html()}, dns={HOST: ["127.0.0.1"]})
        result = fetcher.fetch(f"https://{HOST}/a")
        self.assertEqual(result.code, "robots_unavailable")  # robots 조회 단계에서 이미 차단
        self.assertEqual(self.transport.requests, [])

    def test_mixed_answers_with_any_private_address_are_rejected(self):
        for answers in ([PUBLIC_V4, "10.0.0.1"], ["10.0.0.1", PUBLIC_V4], [PUBLIC_V4, "::1"], [PUBLIC_V6, "fe80::1"],
                        [PUBLIC_V4, "0.0.0.0"], [PUBLIC_V4, "::ffff:127.0.0.1"]):
            with self.subTest(answers=answers):
                fetcher = self.make({(HOST, "/a"): html()}, dns={HOST: answers})
                self.assertFalse(fetcher.fetch(f"https://{HOST}/a").ok)
                self.assertEqual(self.transport.requests, [])

    def test_ipv6_public_answers_are_allowed_and_pinned(self):
        fetcher = self.make({(HOST, "/a"): html()}, dns={HOST: [PUBLIC_V6]})
        self.assertTrue(fetcher.fetch(f"https://{HOST}/a").ok)
        self.assertEqual({r.ip for r in self.transport.requests}, {PUBLIC_V6})

    def test_resolver_failures_and_garbage_answers_are_blocked(self):
        bad = {"empty": [], "none": None, "string": PUBLIC_V4, "dict": {"ip": PUBLIC_V4}, "int": 5,
               "exception": OSError("boom secret-" + "x" * 30), "timeout": TimeoutError(), "too many": [f"8.8.{i}.1" for i in range(17)]}
        for label, answer in bad.items():
            with self.subTest(label):
                fetcher = self.make({(HOST, "/a"): html()}, dns={HOST: answer})
                result = fetcher.fetch(f"https://{HOST}/a")
                self.assertEqual((result.ok, result.code), (False, "robots_unavailable"))
                self.assertEqual(self.transport.requests, [])
                self.assertNotIn("secret", repr(result))

    def test_non_canonical_and_non_string_addresses_are_blocked(self):
        for answer in (["127.1"], ["0x7f000001"], ["2130706433"], [b"8.8.8.8"], [None], [134744072],
                       ["8.8.8.8 "], ["fe80::1%eth0"], ["::FFFF:8.8.8.8"]):
            with self.subTest(answer=answer):
                fetcher = self.make({(HOST, "/a"): html()}, dns={HOST: answer})
                self.assertFalse(fetcher.fetch(f"https://{HOST}/a").ok)
                self.assertEqual(self.transport.requests, [])

    def test_the_first_public_answer_is_used(self):
        fetcher = self.make({(HOST, "/a"): html()}, dns={HOST: [PUBLIC_V4_B, PUBLIC_V4]})
        fetcher.fetch(f"https://{HOST}/a")
        self.assertEqual({r.ip for r in self.transport.requests}, {PUBLIC_V4_B})

    def test_the_transport_only_ever_sees_registered_hosts_on_port_443(self):
        fetcher = self.make({(HOST, "/a"): redirect(f"https://{OTHER}/x"), (OTHER, "/x"): html()})
        self.assertTrue(fetcher.fetch(f"https://{HOST}/a").ok)
        for req in self.transport.requests:
            self.assertIn(req.host, (HOST, OTHER))
            self.assertEqual(req.port, 443)
            self.assertEqual(req.method, "GET")


# ---------------------------------------------------------------------------
# 리다이렉트
# ---------------------------------------------------------------------------


class TestRedirects(FetchCase):
    def test_redirects_are_followed_manually_with_full_revalidation(self):
        fetcher = self.make({(HOST, "/a"): redirect(f"https://{OTHER}/b", 301), (OTHER, "/b"): html(b"final")})
        result = fetcher.fetch(f"https://{HOST}/a")
        self.assertEqual((result.ok, result.status, result.body), (True, 200, b"final"))
        self.assertEqual(result.final_url, f"https://{OTHER}/b")
        self.assertEqual(result.redirects, (f"https://{OTHER}/b",))
        # 새 호스트도 robots.txt 조회, DNS 해석, 고정 연결을 처음부터 거친다.
        self.assertEqual([(r.host, r.path, r.ip) for r in self.transport.requests],
                         [(HOST, "/robots.txt", PUBLIC_V4), (HOST, "/a", PUBLIC_V4),
                          (OTHER, "/robots.txt", PUBLIC_V4_B), (OTHER, "/b", PUBLIC_V4_B)])
        self.assertEqual(self.resolver.calls, [(HOST, 443), (HOST, 443), (OTHER, 443), (OTHER, 443)])

    def test_all_redirect_statuses_are_handled_and_others_are_not(self):
        for status in (301, 302, 303, 307, 308):
            with self.subTest(status=status):
                fetcher = self.make({(HOST, "/a"): redirect(f"https://{OTHER}/b", status), (OTHER, "/b"): html()})
                self.assertEqual(fetcher.fetch(f"https://{HOST}/a").final_url, f"https://{OTHER}/b")
        for status in (300, 304, 305, 306):
            with self.subTest(status=status):
                fetcher = self.make({(HOST, "/a"): redirect(f"https://{OTHER}/b", status)})
                result = fetcher.fetch(f"https://{HOST}/a")
                self.assertEqual((result.ok, result.status, result.final_url), (True, status, f"https://{HOST}/a"))
                self.assertEqual(result.redirects, ())

    def test_redirect_targets_must_be_registered_enabled_and_https(self):
        cases = {
            "unregistered host": ("https://evil.example.org/x", "source_unregistered"),
            "disabled source": (f"https://{OFF}/x", "source_disabled"),
            "subdomain": (f"https://www.{OTHER}/x", "source_unregistered"),
            "plain http": (f"http://{OTHER}/x", "redirect_invalid"),
            "other scheme": (f"ftp://{OTHER}/x", "redirect_invalid"),
            "javascript": ("javascript:alert(1)", "redirect_invalid"),
            "query": (f"https://{OTHER}/x?y=1", "redirect_invalid"),
            "fragment": (f"https://{OTHER}/x#f", "redirect_invalid"),
            "userinfo": (f"https://u:p@{OTHER}/x", "redirect_invalid"),
            "other port": (f"https://{OTHER}:8443/x", "redirect_invalid"),
            "ip literal": ("https://127.0.0.1/x", "redirect_invalid"),
            "metadata ip": ("https://169.254.169.254/latest", "redirect_invalid"),
            "localhost": ("https://localhost/x", "redirect_invalid"),
        }
        for label, (location, code) in cases.items():
            with self.subTest(label):
                fetcher = self.make({(HOST, "/a"): redirect(location), (OTHER, "/x"): html()})
                result = fetcher.fetch(f"https://{HOST}/a")
                self.assertEqual((result.ok, result.code), (False, code), label)
                self.assertEqual([r.host for r in self.transport.requests if r.host != HOST], [])

    def test_redirect_to_a_registered_host_that_resolves_to_a_private_ip_is_blocked(self):
        fetcher = self.make({(HOST, "/a"): redirect(f"https://{OTHER}/x"), (OTHER, "/x"): html()},
                            dns={OTHER: ["10.1.2.3"]})
        result = fetcher.fetch(f"https://{HOST}/a")
        self.assertEqual(result.code, "robots_unavailable")
        self.assertEqual([r.host for r in self.transport.requests if r.host == OTHER], [])

    def test_location_parsing_is_strict(self):
        for location in ("", " ", "https://other.example.com/x ", " https://other.example.com/x",
                         "https://other.example.com/x\r\nX: y", "https://other.example.com/한글", "https:\\\\other.example.com\\x",
                         "https://other.example.com/\x00", "a" * 3000, "https://other.example.com/x\ty"):
            with self.subTest(location=repr(location)[:40]):
                fetcher = self.make({(HOST, "/a"): redirect(location), (OTHER, "/x"): html()})
                result = fetcher.fetch(f"https://{HOST}/a")
                self.assertEqual((result.ok, result.code), (False, "redirect_invalid"))
        fetcher = self.make({(HOST, "/a"): sf.RawResponse(302, (), b"")})
        self.assertEqual(fetcher.fetch(f"https://{HOST}/a").code, "redirect_invalid")
        two = sf.RawResponse(302, (("Location", f"https://{OTHER}/x"), ("Location", "https://evil.example.org/")), b"")
        fetcher = self.make({(HOST, "/a"): two, (OTHER, "/x"): html()})
        self.assertEqual(fetcher.fetch(f"https://{HOST}/a").code, "redirect_invalid")

    def test_relative_and_protocol_relative_locations_are_resolved_then_validated(self):
        fetcher = self.make({(HOST, "/a/b"): redirect("../c"), (HOST, "/c"): html(b"c")})
        self.assertEqual(fetcher.fetch(f"https://{HOST}/a/b").final_url, f"https://{HOST}/c")
        fetcher = self.make({(HOST, "/a"): redirect("/x/y"), (HOST, "/x/y"): html(b"y")})
        self.assertEqual(fetcher.fetch(f"https://{HOST}/a").final_url, f"https://{HOST}/x/y")
        fetcher = self.make({(HOST, "/a"): redirect(f"//{OTHER}/x"), (OTHER, "/x"): html(b"x")})
        self.assertEqual(fetcher.fetch(f"https://{HOST}/a").final_url, f"https://{OTHER}/x")
        fetcher = self.make({(HOST, "/a"): redirect("//evil.example.org/x")})
        self.assertEqual(fetcher.fetch(f"https://{HOST}/a").code, "source_unregistered")
        fetcher = self.make({(HOST, "/a"): redirect("?q=1")})
        self.assertEqual(fetcher.fetch(f"https://{HOST}/a").code, "redirect_invalid")

    def test_loops_and_limits(self):
        fetcher = self.make({(HOST, "/a"): redirect(f"https://{OTHER}/b"), (OTHER, "/b"): redirect(f"https://{HOST}/a")})
        self.assertEqual(fetcher.fetch(f"https://{HOST}/a").code, "redirect_loop")
        fetcher = self.make({(HOST, "/a"): redirect("/a")})
        self.assertEqual(fetcher.fetch(f"https://{HOST}/a").code, "redirect_loop")
        chain = {(HOST, f"/p{i}"): redirect(f"/p{i + 1}") for i in range(10)}
        fetcher = self.make(chain, policy=sf.FetchPolicy(min_interval=0.0, max_redirects=3, max_requests=20))
        self.assertEqual(fetcher.fetch(f"https://{HOST}/p0").code, "redirect_limit")
        self.assertEqual(len(self.page_requests()), 4)  # 첫 요청 + 리다이렉트 3번
        fetcher = self.make({(HOST, "/a"): redirect("/b"), (HOST, "/b"): html()},
                            policy=sf.FetchPolicy(min_interval=0.0, max_redirects=0))
        self.assertEqual(fetcher.fetch(f"https://{HOST}/a").code, "redirect_limit")
        self.assertEqual(len(self.page_requests()), 1)

    def test_request_budget_limits_total_requests_including_robots(self):
        chain = {(HOST, f"/p{i}"): redirect(f"/p{i + 1}") for i in range(10)}
        fetcher = self.make(chain, policy=sf.FetchPolicy(min_interval=0.0, max_redirects=5, max_requests=3))
        result = fetcher.fetch(f"https://{HOST}/p0")
        self.assertEqual((result.ok, result.code), (False, "request_budget"))
        self.assertEqual(len(self.transport.requests), 3)

    def test_redirect_responses_are_not_read_and_chain_is_recorded(self):
        big = sf.RawResponse(301, (("Location", "/b"), ("Content-Type", "text/html")), b"x" * 5000)
        fetcher = self.make({(HOST, "/a"): big, (HOST, "/b"): html()})
        result = fetcher.fetch(f"https://{HOST}/a")
        self.assertEqual(result.redirects, (f"https://{HOST}/b",))

    def test_redirect_target_disallowed_by_its_robots_is_blocked(self):
        fetcher = self.make({(HOST, "/a"): redirect(f"https://{OTHER}/private/x"),
                             (OTHER, "/robots.txt"): robots("User-agent: *\nDisallow: /private\n"),
                             (OTHER, "/private/x"): html()})
        self.assertEqual(fetcher.fetch(f"https://{HOST}/a").code, "robots_disallowed")
        self.assertEqual(self.page_requests()[-1].host, HOST)

    def test_head_requests_follow_redirects_too(self):
        fetcher = self.make({(HOST, "/a"): redirect(f"https://{OTHER}/b"), (OTHER, "/b"): html()})
        result = fetcher.fetch(f"https://{HOST}/a", method="HEAD")
        self.assertEqual((result.ok, result.status, result.final_url), (True, 200, f"https://{OTHER}/b"))
        self.assertEqual({r.method for r in self.page_requests()}, {"HEAD"})


# ---------------------------------------------------------------------------
# robots.txt
# ---------------------------------------------------------------------------


class TestRobots(FetchCase):
    def test_disallow_blocks_without_requesting_the_page(self):
        fetcher = self.make({(HOST, "/robots.txt"): robots("User-agent: *\nDisallow: /private\n"),
                             (HOST, "/private/x"): html(), (HOST, "/public"): html()})
        self.assertEqual(fetcher.fetch(f"https://{HOST}/private/x").code, "robots_disallowed")
        self.assertEqual(self.page_requests(), [])
        self.assertTrue(fetcher.fetch(f"https://{HOST}/public").ok)

    def test_specific_group_and_allow_rules(self):
        text = ("User-agent: *\nDisallow: /\n\nUser-agent: MUWA-source-fetch\nDisallow: /secret\nAllow: /secret/ok\n")
        fetcher = self.make({(HOST, "/robots.txt"): robots(text), (HOST, "/a"): html(), (HOST, "/secret/x"): html(),
                             (HOST, "/secret/ok/y"): html()})
        self.assertTrue(fetcher.fetch(f"https://{HOST}/a").ok)
        self.assertEqual(fetcher.fetch(f"https://{HOST}/secret/x").code, "robots_disallowed")
        self.assertTrue(fetcher.fetch(f"https://{HOST}/secret/ok/y").ok)

    def test_disallow_all_blocks_everything(self):
        fetcher = self.make({(HOST, "/robots.txt"): robots("User-agent: *\nDisallow: /\n")})
        self.assertEqual(fetcher.fetch(f"https://{HOST}/a").code, "robots_disallowed")

    def test_missing_robots_means_allowed_but_other_failures_block(self):
        for status in (404, 410):
            with self.subTest(status=status):
                fetcher = self.make({(HOST, "/robots.txt"): sf.RawResponse(status, (), b""), (HOST, "/a"): html()})
                self.assertTrue(fetcher.fetch(f"https://{HOST}/a").ok)
        for status in (401, 403, 429, 500, 502, 503, 400, 418, 451, 204, 304):
            with self.subTest(status=status):
                fetcher = self.make({(HOST, "/robots.txt"): sf.RawResponse(status, (), b""), (HOST, "/a"): html()})
                result = fetcher.fetch(f"https://{HOST}/a")
                self.assertEqual((result.ok, result.code), (False, "robots_unavailable"))
                self.assertEqual(self.page_requests(), [])

    def test_robots_fetch_failures_block(self):
        failures = {"timeout": sf.TransportError("timeout"), "tls": sf.TransportError("tls_error"),
                    "transport": sf.TransportError("transport_error"), "crash": RuntimeError("x"),
                    "too large": sf.TransportError("response_too_large")}
        for label, error in failures.items():
            with self.subTest(label):
                fetcher = self.make({(HOST, "/robots.txt"): error, (HOST, "/a"): html()})
                self.assertEqual(fetcher.fetch(f"https://{HOST}/a").code, "robots_unavailable")
                self.assertEqual(self.page_requests(), [])

    def test_unusable_robots_content_blocks(self):
        for body, ctype in ((b"<html><body>Not found</body></html>", "text/plain"), (b"\x00\x01\x02binary", "text/plain"),
                            (b"\xff\xfe\xfa", "text/plain"), (b"nonsense without directives\n", "text/plain")):
            with self.subTest(body=body[:20]):
                fetcher = self.make({(HOST, "/robots.txt"): robots(body, ctype=ctype), (HOST, "/a"): html()})
                result = fetcher.fetch(f"https://{HOST}/a")
                self.assertEqual((result.ok, result.code), (False, "robots_unusable"))
        for ctype in ("text/html", "application/octet-stream", None, "application/json"):
            with self.subTest(ctype=ctype):
                fetcher = self.make({(HOST, "/robots.txt"): robots("User-agent: *\nAllow: /\n", ctype=ctype), (HOST, "/a"): html()})
                self.assertEqual(fetcher.fetch(f"https://{HOST}/a").code, "robots_unavailable")

    def test_oversized_robots_blocks(self):
        big = "User-agent: *\n" + "# " + "x" * (robots_limit() + 10) + "\n"
        fetcher = self.make({(HOST, "/robots.txt"): robots(big), (HOST, "/a"): html()})
        self.assertEqual(fetcher.fetch(f"https://{HOST}/a").code, "robots_unavailable")
        claim = html(b"User-agent: *\n", ctype="text/plain", headers=(("Content-Length", str(robots_limit() + 1)),))
        fetcher = self.make({(HOST, "/robots.txt"): claim, (HOST, "/a"): html()})
        self.assertEqual(fetcher.fetch(f"https://{HOST}/a").code, "robots_unavailable")

    def test_empty_robots_allows(self):
        fetcher = self.make({(HOST, "/robots.txt"): robots(""), (HOST, "/a"): html()})
        self.assertTrue(fetcher.fetch(f"https://{HOST}/a").ok)

    def test_robots_redirects_are_revalidated_like_any_request(self):
        fetcher = self.make({(HOST, "/robots.txt"): redirect("/real-robots"), (HOST, "/real-robots"): robots("User-agent: *\nDisallow: /x\n"),
                             (HOST, "/x"): html(), (HOST, "/y"): html()})
        self.assertEqual(fetcher.fetch(f"https://{HOST}/x").code, "robots_disallowed")
        self.assertTrue(fetcher.fetch(f"https://{HOST}/y").ok)
        for target, code in (("https://evil.example.org/robots.txt", "robots_unavailable"),
                             (f"http://{HOST}/robots.txt", "robots_unavailable"),
                             (f"https://{OFF}/robots.txt", "robots_unavailable")):
            with self.subTest(target=target):
                fetcher = self.make({(HOST, "/robots.txt"): redirect(target), (HOST, "/a"): html()})
                self.assertEqual(fetcher.fetch(f"https://{HOST}/a").code, code)
                self.assertEqual(self.page_requests(), [])

    def test_robots_cache_hit_expiry_and_failures_are_not_cached(self):
        fetcher = self.make({(HOST, "/robots.txt"): robots("User-agent: *\nAllow: /\n"), (HOST, "/a"): html(), (HOST, "/b"): html()})
        fetcher.fetch(f"https://{HOST}/a")
        fetcher.fetch(f"https://{HOST}/b")
        self.assertEqual(sum(1 for r in self.transport.requests if r.path == "/robots.txt"), 1)
        self.clock.now += 86400 - 1
        fetcher.fetch(f"https://{HOST}/a")
        self.assertEqual(sum(1 for r in self.transport.requests if r.path == "/robots.txt"), 1)
        self.clock.now += 2
        fetcher.fetch(f"https://{HOST}/a")
        self.assertEqual(sum(1 for r in self.transport.requests if r.path == "/robots.txt"), 2)
        flaky = self.make({(HOST, "/robots.txt"): [sf.TransportError("timeout"), robots("User-agent: *\nAllow: /\n")],
                           (HOST, "/a"): html()})
        self.assertEqual(flaky.fetch(f"https://{HOST}/a").code, "robots_unavailable")  # 실패는 캐시하지 않는다
        self.assertTrue(flaky.fetch(f"https://{HOST}/a").ok)

    def test_a_cached_disallow_is_enforced_without_refetching(self):
        fetcher = self.make({(HOST, "/robots.txt"): robots("User-agent: *\nDisallow: /p\n"), (HOST, "/p/x"): html()})
        self.assertEqual(fetcher.fetch(f"https://{HOST}/p/x").code, "robots_disallowed")
        self.assertEqual(fetcher.fetch(f"https://{HOST}/p/y").code, "robots_disallowed")
        self.assertEqual(sum(1 for r in self.transport.requests if r.path == "/robots.txt"), 1)

    def test_robots_cache_is_per_host(self):
        fetcher = self.make({(HOST, "/robots.txt"): robots("User-agent: *\nDisallow: /\n"), (OTHER, "/a"): html()})
        self.assertEqual(fetcher.fetch(f"https://{HOST}/a").code, "robots_disallowed")
        self.assertTrue(fetcher.fetch(f"https://{OTHER}/a").ok)

    def test_robots_requests_use_the_same_pinned_dns_checks(self):
        fetcher = self.make({(HOST, "/a"): html()}, dns={HOST: Seq(["10.0.0.9"])})
        self.assertEqual(fetcher.fetch(f"https://{HOST}/a").code, "robots_unavailable")
        self.assertEqual(self.transport.requests, [])
        fetcher = self.make({(HOST, "/a"): html()})
        fetcher.fetch(f"https://{HOST}/a")
        robots_req = self.transport.requests[0]
        self.assertEqual((robots_req.path, robots_req.ip, robots_req.host, robots_req.accept), ("/robots.txt", PUBLIC_V4, HOST, "text/plain"))

    def test_crawl_delay_and_min_interval_are_honored(self):
        text = "User-agent: *\nCrawl-delay: 5\n"
        fetcher = self.make({(HOST, "/robots.txt"): robots(text), (HOST, "/a"): html()},
                            policy=sf.FetchPolicy(min_interval=2.0))
        self.assertTrue(fetcher.fetch(f"https://{HOST}/a").ok)
        self.assertTrue(any(s >= 4.999 for s in self.clock.sleeps), self.clock.sleeps)
        self.assertGreaterEqual(sum(self.clock.sleeps), 5.0 - 0.001)
        fetcher = self.make({(HOST, "/robots.txt"): robots("User-agent: *\nAllow: /\n"), (HOST, "/a"): html()},
                            policy=sf.FetchPolicy(min_interval=3.0))
        fetcher.fetch(f"https://{HOST}/a")
        self.assertGreaterEqual(sum(self.clock.sleeps), 3.0 - 0.001)

    def test_excessive_crawl_delay_blocks(self):
        fetcher = self.make({(HOST, "/robots.txt"): robots("User-agent: *\nCrawl-delay: 3600\n"), (HOST, "/a"): html()})
        self.assertEqual(fetcher.fetch(f"https://{HOST}/a").code, "crawl_delay_too_long")
        self.assertEqual(self.page_requests(), [])

    def test_requests_made_counts_robots(self):
        fetcher = self.make({(HOST, "/robots.txt"): robots("User-agent: *\nAllow: /\n"), (HOST, "/a"): redirect("/b"),
                             (HOST, "/b"): html()})
        self.assertEqual(fetcher.fetch(f"https://{HOST}/a").requests_made, 3)


def robots_limit():
    import robots_matcher
    return robots_matcher.MAX_BYTES


# ---------------------------------------------------------------------------
# 크기·시간·콘텐츠 제한
# ---------------------------------------------------------------------------


class TestLimits(FetchCase):
    def test_policy_validation(self):
        sf.FetchPolicy()
        for kwargs in ({"connect_timeout": 0}, {"connect_timeout": 31}, {"read_timeout": -1}, {"total_timeout": 121},
                       {"overall_timeout": 301}, {"max_header_bytes": 10}, {"max_header_bytes": 10 ** 6},
                       {"max_body_bytes": 0}, {"max_body_bytes": 9 * 1024 * 1024}, {"max_redirects": 6},
                       {"max_redirects": -1}, {"max_requests": 0}, {"max_requests": 21}, {"min_interval": -1},
                       {"min_interval": 61}, {"max_crawl_wait": 0}, {"robots_ttl": 0}, {"robots_ttl": 86401},
                       {"content_types": ()}, {"content_types": ["text/html"]}, {"content_types": ("TEXT/HTML",)},
                       {"content_types": ("text/html; charset=utf-8",)}, {"content_types": ("html",)}):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError):
                    sf.FetchPolicy(**kwargs)
        with self.assertRaises(Exception):
            sf.FetchPolicy().connect_timeout = 1  # frozen

    def test_policy_values_reach_the_transport_request(self):
        policy = sf.FetchPolicy(connect_timeout=2.0, read_timeout=3.0, total_timeout=7.0, max_header_bytes=4096,
                                max_body_bytes=2048, min_interval=0.0)
        fetcher = self.make({(HOST, "/a"): html()}, policy=policy)
        fetcher.fetch(f"https://{HOST}/a")
        page = self.page_requests()[0]
        self.assertEqual((page.connect_timeout, page.read_timeout, page.total_timeout, page.max_header_bytes, page.max_body_bytes),
                         (2.0, 3.0, 7.0, 4096, 2048))
        self.assertEqual(self.transport.requests[0].max_body_bytes, robots_limit())  # robots는 자체 상한

    def test_content_length_over_the_limit_is_rejected_before_reading(self):
        policy = sf.FetchPolicy(min_interval=0.0, max_body_bytes=1000)
        big = html(b"x" * 10, headers=(("Content-Length", "1001"),))
        fetcher = self.make({(HOST, "/a"): big}, policy=policy)
        self.assertEqual(fetcher.fetch(f"https://{HOST}/a").code, "response_too_large")
        ok = html(b"x" * 10, headers=(("Content-Length", "1000"),))
        self.assertTrue(self.make({(HOST, "/a"): ok}, policy=policy).fetch(f"https://{HOST}/a").ok)

    def test_streamed_bodies_over_the_limit_are_rejected(self):
        policy = sf.FetchPolicy(min_interval=0.0, max_body_bytes=1000)
        fetcher = self.make({(HOST, "/a"): html(b"x" * 1001)}, policy=policy)
        self.assertEqual(fetcher.fetch(f"https://{HOST}/a").code, "response_too_large")
        self.assertTrue(self.make({(HOST, "/a"): html(b"x" * 1000)}, policy=policy).fetch(f"https://{HOST}/a").ok)

    def test_invalid_or_conflicting_content_length_is_rejected(self):
        for headers in ((("Content-Length", "abc"),), (("Content-Length", "-1"),), (("Content-Length", "1e3"),),
                        (("Content-Length", "１２"),), (("Content-Length", "10"), ("Content-Length", "11")),
                        (("Content-Length", ""),)):
            with self.subTest(headers=headers):
                fetcher = self.make({(HOST, "/a"): html(b"x", headers=headers)})
                self.assertEqual(fetcher.fetch(f"https://{HOST}/a").code, "transport_error")

    def test_content_types_are_restricted(self):
        allowed = ("text/html", "TEXT/HTML", "text/html; charset=utf-8", "application/xhtml+xml", "text/plain",
                   "application/json", "application/xml", "text/xml", "application/rss+xml", "application/atom+xml")
        for ctype in allowed:
            with self.subTest(ctype=ctype):
                self.assertTrue(self.make({(HOST, "/a"): html(ctype=ctype)}).fetch(f"https://{HOST}/a").ok)
        for ctype in (None, "", "image/png", "application/octet-stream", "application/pdf", "video/mp4", "text/css",
                      "application/javascript", "multipart/form-data", "text/htmlx", "application/zip", "html"):
            with self.subTest(ctype=ctype):
                result = self.make({(HOST, "/a"): html(ctype=ctype)}).fetch(f"https://{HOST}/a")
                self.assertEqual((result.ok, result.code), (False, "content_type_not_allowed"))
        dup = sf.RawResponse(200, (("Content-Type", "text/html"), ("Content-Type", "text/html")), b"x")
        self.assertEqual(self.make({(HOST, "/a"): dup}).fetch(f"https://{HOST}/a").code, "content_type_not_allowed")
        custom = sf.FetchPolicy(min_interval=0.0, content_types=("application/pdf",))
        self.assertTrue(self.make({(HOST, "/a"): html(ctype="application/pdf")}, policy=custom).fetch(f"https://{HOST}/a").ok)
        self.assertEqual(self.make({(HOST, "/a"): html()}, policy=custom).fetch(f"https://{HOST}/a").code,
                         "content_type_not_allowed")

    def test_content_encoding_must_be_identity(self):
        for enc in ("gzip", "br", "deflate", "compress", "GZIP", "identity, gzip"):
            with self.subTest(enc=enc):
                result = self.make({(HOST, "/a"): html(headers=(("Content-Encoding", enc),))}).fetch(f"https://{HOST}/a")
                self.assertEqual((result.ok, result.code), (False, "content_encoding_not_allowed"))
        for enc in ("identity", "Identity", ""):
            with self.subTest(enc=enc):
                self.assertTrue(self.make({(HOST, "/a"): html(headers=(("Content-Encoding", enc),))}).fetch(f"https://{HOST}/a").ok)

    def test_error_statuses_are_reported_without_reading_a_body(self):
        for status in (400, 401, 403, 404, 410, 429, 500, 503):
            with self.subTest(status=status):
                resp = sf.RawResponse(status, (("Content-Type", "application/octet-stream"),), b"error page " * 100)
                result = self.make({(HOST, "/a"): resp}).fetch(f"https://{HOST}/a")
                self.assertEqual((result.ok, result.status, result.body), (True, status, b""))
        for status in (204, 304):
            result = self.make({(HOST, "/a"): sf.RawResponse(status, (), b"ignored")}).fetch(f"https://{HOST}/a")
            self.assertEqual((result.ok, result.status, result.body), (True, status, b""))

    def test_head_requests_never_return_a_body_or_check_the_content_type(self):
        fetcher = self.make({(HOST, "/a"): html(b"body", ctype="image/png")})
        result = fetcher.fetch(f"https://{HOST}/a", method="HEAD")
        self.assertEqual((result.ok, result.status, result.body), (True, 200, b""))

    def test_the_fetcher_rechecks_responses_even_if_the_transport_ignores_the_rules(self):
        bad = {
            "content type": (html(ctype="image/png"), "content_type_not_allowed"),
            "missing content type": (html(ctype=None), "content_type_not_allowed"),
            "encoding": (html(headers=(("Content-Encoding", "gzip"),)), "content_encoding_not_allowed"),
            "length header": (html(b"x", headers=(("Content-Length", "99999999"),)), "response_too_large"),
        }
        for label, (resp, code) in bad.items():
            with self.subTest(label):
                fetcher = self.make({(HOST, "/a"): resp}, enforce_limits=False)
                self.assertEqual(fetcher.fetch(f"https://{HOST}/a").code, code)
        policy = sf.FetchPolicy(min_interval=0.0, max_body_bytes=100)
        fetcher = self.make({(HOST, "/a"): html(b"x" * 101)}, policy=policy, enforce_limits=False)
        self.assertEqual(fetcher.fetch(f"https://{HOST}/a").code, "response_too_large")
        fetcher = self.make({(HOST, "/a"): sf.RawResponse(404, (), b"x" * 50)}, enforce_limits=False)
        self.assertEqual(fetcher.fetch(f"https://{HOST}/a").body, b"")  # 오류 응답 본문은 버린다

    def test_transport_errors_map_to_fixed_codes_and_unknown_errors_are_transport_errors(self):
        for code in ("timeout", "tls_error", "transport_error", "response_too_large", "header_too_large",
                     "content_type_not_allowed", "content_encoding_not_allowed"):
            with self.subTest(code=code):
                fetcher = self.make({(HOST, "/a"): sf.TransportError(code)})
                self.assertEqual(fetcher.fetch(f"https://{HOST}/a").code, code)
        for error in (RuntimeError("secret-" + "x" * 30), OSError("boom"), ValueError(), KeyError("k"), sf.TransportError("weird")):
            with self.subTest(error=type(error).__name__):
                result = self.make({(HOST, "/a"): error}).fetch(f"https://{HOST}/a")
                self.assertFalse(result.ok)
                self.assertIn(result.code, sf.BLOCK_CODES)
                self.assertNotIn("secret", repr(result))
        for junk in (None, "html", 5, (200, (), b""), object()):
            with self.subTest(junk=type(junk).__name__):
                fetcher = self.make({(HOST, "/a"): lambda req, junk=junk: junk}, enforce_limits=False)
                self.assertEqual(fetcher.fetch(f"https://{HOST}/a").code, "transport_error")
        bad_types = (sf.RawResponse("200", (), b""), sf.RawResponse(200, [], b""), sf.RawResponse(200, (), "text"))
        for resp in bad_types:
            with self.subTest(resp=repr(resp)[:40]):
                fetcher = self.make({(HOST, "/a"): resp}, enforce_limits=False)
                self.assertEqual(fetcher.fetch(f"https://{HOST}/a").code, "transport_error")

    def test_overall_timeout_stops_long_chains(self):
        policy = sf.FetchPolicy(min_interval=0.0, overall_timeout=10.0, max_requests=20)

        def slow(req):
            self.clock.now += 11.0
            return redirect("/b") if req.path == "/a" else html()

        fetcher = self.make({(HOST, "/a"): slow, (HOST, "/b"): slow}, policy=policy)
        result = fetcher.fetch(f"https://{HOST}/a")
        self.assertEqual((result.ok, result.code), (False, "timeout"))


# ---------------------------------------------------------------------------
# 실제 transport (가짜 소켓)
# ---------------------------------------------------------------------------


class FakeSocket:
    def __init__(self, chunks=(), recv_error=None, clock=None, tick=0.0):
        self.chunks = collections.deque(chunks)
        self.sent = b""
        self.closed = False
        self.timeouts = []
        self.recv_calls = 0
        self.recv_error = recv_error
        self.clock = clock
        self.tick = tick

    def settimeout(self, value):
        self.timeouts.append(value)

    def sendall(self, data):
        self.sent += data

    def recv(self, n):
        self.recv_calls += 1
        if self.clock is not None:
            self.clock.now += self.tick
        if self.recv_error is not None:
            raise self.recv_error
        if not self.chunks:
            return b""
        chunk = self.chunks.popleft()
        if isinstance(chunk, Exception):
            raise chunk
        if len(chunk) > n:
            self.chunks.appendleft(chunk[n:])
            chunk = chunk[:n]
        return chunk

    def close(self):
        self.closed = True


def http_bytes(status="200 OK", headers=("Content-Type: text/html",), body=b"hello"):
    head = f"HTTP/1.1 {status}\r\n" + "".join(h + "\r\n" for h in headers) + "\r\n"
    return head.encode("ascii") + body


def req(**over):
    base = dict(ip=PUBLIC_V4, port=443, host=HOST, method="GET", path="/a", connect_timeout=2.0, read_timeout=3.0,
                total_timeout=10.0, max_header_bytes=4096, max_body_bytes=1000, accept="*/*")
    base.update(over)
    return sf.FetchRequest(**base)


def accept_all(status, headers):
    return None, True


class TestPinnedHttpsTransport(unittest.TestCase):
    def setUp(self):
        self.trips = []

        def trip(*a, **k):
            self.trips.append(a[:1])
            raise AssertionError("real network call attempted")

        for target in ("socket.socket.connect", "socket.create_connection", "socket.getaddrinfo", "ssl.SSLContext.wrap_socket"):
            p = mock.patch(target, side_effect=trip)
            p.start()
            self.addCleanup(p.stop)
        self.connects = []
        self.wraps = []
        self.sock = FakeSocket([http_bytes()])
        self.clock = FakeClock()

    def tearDown(self):
        self.assertEqual(self.trips, [])

    def transport(self, sock=None, **kwargs):
        sock = sock or self.sock

        def connect(address, timeout):
            self.connects.append((address, timeout))
            if isinstance(sock, Exception):
                raise sock
            return sock

        def wrap(raw, server_hostname):
            self.wraps.append(server_hostname)
            return raw

        kwargs.setdefault("connect", connect)
        kwargs.setdefault("tls_wrap", wrap)
        kwargs.setdefault("clock", self.clock)
        return sf.PinnedHttpsTransport(**kwargs)

    def test_connects_to_the_pinned_ip_and_uses_the_hostname_for_tls_and_host_header(self):
        resp = self.transport().request(req(), accept_all)
        self.assertEqual(self.connects, [((PUBLIC_V4, 443), 2.0)])  # 재해석 없이 검증한 IP로
        self.assertEqual(self.wraps, [HOST])  # SNI·인증서 검증 대상은 원래 호스트
        self.assertEqual(self.sock.timeouts, [3.0])
        expected = ("GET /a HTTP/1.1\r\nHost: news.example.com\r\nUser-Agent: " + sf.USER_AGENT + "\r\nAccept: */*\r\n"
                    "Accept-Encoding: identity\r\nConnection: close\r\n\r\n").encode("ascii")
        self.assertEqual(self.sock.sent, expected)
        self.assertEqual((resp.status, resp.body), (200, b"hello"))
        self.assertTrue(self.sock.closed)

    def test_request_headers_never_include_credentials_cookies_or_proxy_headers(self):
        self.transport().request(req(), accept_all)
        text = self.sock.sent.decode("ascii").lower()
        for forbidden in ("cookie", "authorization", "proxy", "referer", "x-forwarded"):
            self.assertNotIn(forbidden, text)

    def test_proxy_environment_variables_are_ignored(self):
        with mock.patch.dict("os.environ", {"HTTPS_PROXY": "http://10.0.0.1:3128", "ALL_PROXY": "socks5://10.0.0.1",
                                            "https_proxy": "http://10.0.0.1:3128"}):
            self.transport().request(req(), accept_all)
        self.assertEqual(self.connects[0][0], (PUBLIC_V4, 443))

    def test_head_request_reads_no_body(self):
        sock = FakeSocket([http_bytes(headers=("Content-Type: text/html", "Content-Length: 5"), body=b"hello")])
        resp = self.transport(sock).request(req(method="HEAD"), accept_all)
        self.assertEqual((resp.status, resp.body), (200, b""))
        self.assertTrue(sock.sent.startswith(b"HEAD /a HTTP/1.1\r\n"))

    def test_body_framing_variants(self):
        cases = {
            "content-length": http_bytes(headers=("Content-Type: text/html", "Content-Length: 5"), body=b"hello"),
            "chunked": http_bytes(headers=("Content-Type: text/html", "Transfer-Encoding: chunked"),
                                  body=b"3\r\nabc\r\n2\r\nde\r\n0\r\n\r\n"),
            "until close": http_bytes(headers=("Content-Type: text/html",), body=b"abcde"),
        }
        for label, raw in cases.items():
            with self.subTest(label):
                resp = self.transport(FakeSocket([raw])).request(req(), accept_all)
                self.assertEqual(resp.body, b"hello" if label == "content-length" else b"abcde")

    def test_accept_rejection_stops_before_the_body_is_read(self):
        sock = FakeSocket([http_bytes(headers=("Content-Type: image/png", "Content-Length: 900"), body=b"")]
                          + [b"x" * 100] * 20)
        with self.assertRaises(sf.TransportError) as cm:
            self.transport(sock).request(req(), lambda s, h: ("content_type_not_allowed", False))
        self.assertEqual(cm.exception.code, "content_type_not_allowed")
        self.assertGreater(len(sock.chunks), 15)  # 본문 청크를 거의 읽지 않았다
        self.assertTrue(sock.closed)

    def test_accept_can_skip_the_body(self):
        sock = FakeSocket([http_bytes(status="404 Not Found", body=b"x" * 500)])
        resp = self.transport(sock).request(req(), lambda s, h: (None, False))
        self.assertEqual((resp.status, resp.body), (404, b""))

    def test_redirects_are_returned_as_is_without_another_connection(self):
        sock = FakeSocket([http_bytes(status="302 Found", headers=("Location: https://other.example.com/x",), body=b"")])
        resp = self.transport(sock).request(req(), lambda s, h: (None, False))
        self.assertEqual(resp.status, 302)
        self.assertEqual(dict(resp.headers)["Location"], "https://other.example.com/x")
        self.assertEqual(len(self.connects), 1)

    def test_body_limits(self):
        big = http_bytes(headers=("Content-Type: text/html", "Transfer-Encoding: chunked"),
                         body=b"".join(b"3e8\r\n" + b"x" * 1000 + b"\r\n" for _ in range(3)) + b"0\r\n\r\n")
        with self.assertRaises(sf.TransportError) as cm:
            self.transport(FakeSocket([big])).request(req(max_body_bytes=1000), accept_all)
        self.assertEqual(cm.exception.code, "response_too_large")
        until_close = FakeSocket([http_bytes(body=b"x" * 600), b"y" * 600])
        with self.assertRaises(sf.TransportError) as cm:
            self.transport(until_close).request(req(max_body_bytes=1000), accept_all)
        self.assertEqual(cm.exception.code, "response_too_large")
        exact = FakeSocket([http_bytes(body=b"x" * 1000)])
        self.assertEqual(len(self.transport(exact).request(req(max_body_bytes=1000), accept_all).body), 1000)

    def test_bodies_larger_than_the_header_budget_are_accepted_up_to_the_body_limit(self):
        # 헤더 바이트 예산(max_header_bytes + 버퍼 여유)은 본문 단계에서 해제돼야 한다: 본문은 max_body_bytes로만 제한한다.
        header_budget = 4096 + 4096
        size = header_budget * 3  # 헤더 예산보다 크고 본문 제한(100000) 이내
        payload = b"x" * size
        chunked = b"".join(b"%x\r\n" % len(payload[i:i + 5000]) + payload[i:i + 5000] + b"\r\n"
                           for i in range(0, size, 5000)) + b"0\r\n\r\n"
        cases = {
            "content-length": http_bytes(headers=("Content-Type: text/html", f"Content-Length: {size}"), body=payload),
            "chunked": http_bytes(headers=("Content-Type: text/html", "Transfer-Encoding: chunked"), body=chunked),
            "until close": http_bytes(headers=("Content-Type: text/html",), body=payload),
        }
        for label, raw in cases.items():
            for chunk_size in (len(raw), 1500):  # 한 번에 오는 경우와 여러 조각으로 오는 경우
                with self.subTest(label=label, chunk_size=chunk_size):
                    pieces = [raw[i:i + chunk_size] for i in range(0, len(raw), chunk_size)]
                    resp = self.transport(FakeSocket(pieces)).request(
                        req(max_header_bytes=4096, max_body_bytes=100000), accept_all)
                    self.assertEqual((resp.status, len(resp.body)), (200, size))
                    self.assertEqual(resp.body, payload)

    def test_the_body_limit_still_applies_after_the_header_budget_is_released(self):
        over = 100001
        cases = {
            "content-length": (http_bytes(headers=("Content-Type: text/html", f"Content-Length: {over}"), body=b"x" * over),
                               accept_all),
            "until close": (http_bytes(headers=("Content-Type: text/html",), body=b"x" * over), accept_all),
            "chunked": (http_bytes(headers=("Content-Type: text/html", "Transfer-Encoding: chunked"),
                                   body=b"".join(b"3e8\r\n" + b"x" * 1000 + b"\r\n" for _ in range(101)) + b"0\r\n\r\n"),
                        accept_all),
        }
        for label, (raw, accept) in cases.items():
            with self.subTest(label):
                with self.assertRaises(sf.TransportError) as cm:
                    self.transport(FakeSocket([raw[i:i + 4000] for i in range(0, len(raw), 4000)])).request(
                        req(max_header_bytes=4096, max_body_bytes=100000), accept)
                self.assertEqual(cm.exception.code, "response_too_large")
        exact = http_bytes(headers=("Content-Type: text/html",), body=b"x" * 100000)
        resp = self.transport(FakeSocket([exact[i:i + 4000] for i in range(0, len(exact), 4000)])).request(
            req(max_header_bytes=4096, max_body_bytes=100000), accept_all)
        self.assertEqual(len(resp.body), 100000)

    def test_the_header_budget_still_applies_to_headers_before_the_body(self):
        huge_headers = http_bytes(headers=("Content-Type: text/html", "X-Pad: " + "a" * 9000), body=b"ok")
        with self.assertRaises(sf.TransportError) as cm:
            self.transport(FakeSocket([huge_headers[i:i + 1000] for i in range(0, len(huge_headers), 1000)])).request(
                req(max_header_bytes=4096, max_body_bytes=100000), accept_all)
        self.assertEqual(cm.exception.code, "header_too_large")

    def test_header_size_limit(self):
        huge = http_bytes(headers=("Content-Type: text/html", "X-Pad: " + "a" * 30000), body=b"x")
        with self.assertRaises(sf.TransportError) as cm:
            self.transport(FakeSocket([huge])).request(req(max_header_bytes=4096), accept_all)
        self.assertEqual(cm.exception.code, "header_too_large")

    def test_too_many_headers_and_garbage_status_lines_are_rejected(self):
        many = http_bytes(headers=tuple(f"X-{i}: v" for i in range(150)), body=b"")
        for raw in (many, b"garbage\r\n\r\n", b"HTTP/9.9 200 OK\r\n\r\n", b"", b"HTTP/1.1 abc\r\n\r\n"):
            with self.subTest(raw=raw[:20]):
                with self.assertRaises(sf.TransportError) as cm:
                    self.transport(FakeSocket([raw])).request(req(max_header_bytes=64 * 1024), accept_all)
                self.assertIn(cm.exception.code, ("transport_error", "header_too_large"))

    def test_incomplete_bodies_are_errors(self):
        short = http_bytes(headers=("Content-Type: text/html", "Content-Length: 50"), body=b"short")
        with self.assertRaises(sf.TransportError) as cm:
            self.transport(FakeSocket([short])).request(req(), accept_all)
        self.assertEqual(cm.exception.code, "transport_error")

    def test_total_deadline_is_enforced_against_slow_servers(self):
        sock = FakeSocket([http_bytes(headers=("Content-Type: text/html",), body=b"")] + [b"x"] * 50,
                          clock=self.clock, tick=2.0)
        with self.assertRaises(sf.TransportError) as cm:
            self.transport(sock).request(req(total_timeout=5.0, max_body_bytes=10 ** 6), accept_all)
        self.assertEqual(cm.exception.code, "timeout")

    def test_exceptions_map_to_fixed_codes_and_the_socket_is_always_closed(self):
        cases = (
            ("recv timeout", FakeSocket(recv_error=TimeoutError()), "timeout"),
            ("socket.timeout", FakeSocket(recv_error=socket.timeout()), "timeout"),
            ("tls error", FakeSocket(recv_error=ssl.SSLError("bad record")), "tls_error"),
            ("cert error", FakeSocket(recv_error=ssl.SSLCertVerificationError()), "tls_error"),
            ("reset", FakeSocket(recv_error=ConnectionResetError()), "transport_error"),
            ("os error", FakeSocket(recv_error=OSError("secret-" + "x" * 30)), "transport_error"),
            ("http exception", FakeSocket([b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\nzz\r\nxx"]),
             "transport_error"),
        )
        for label, sock, code in cases:
            with self.subTest(label):
                with self.assertRaises(sf.TransportError) as cm:
                    self.transport(sock).request(req(), accept_all)
                self.assertEqual(cm.exception.code, code)
                self.assertNotIn("secret", repr(cm.exception))
                self.assertTrue(sock.closed)

    def test_connect_failures(self):
        for error, code in ((TimeoutError(), "timeout"), (ConnectionRefusedError(), "transport_error"),
                            (OSError("no route"), "transport_error"), (ssl.SSLError("handshake"), "tls_error")):
            with self.subTest(error=type(error).__name__):
                with self.assertRaises(sf.TransportError) as cm:
                    self.transport(error).request(req(), accept_all)
                self.assertEqual(cm.exception.code, code)

    def test_tls_wrap_failures_close_the_raw_socket_and_map_to_tls_error(self):
        sock = FakeSocket([http_bytes()])

        def bad_wrap(raw, server_hostname):
            raise ssl.SSLCertVerificationError("hostname mismatch")

        transport = sf.PinnedHttpsTransport(connect=lambda a, t: sock, tls_wrap=bad_wrap, clock=self.clock)
        with self.assertRaises(sf.TransportError) as cm:
            transport.request(req(), accept_all)
        self.assertEqual(cm.exception.code, "tls_error")
        self.assertTrue(sock.closed)

    def test_malformed_requests_are_rejected_before_any_connection(self):
        bad = (dict(method="POST"), dict(method="get"), dict(method="CONNECT"), dict(path="a"), dict(path="/a b"),
               dict(path="/a\r\nX: y"), dict(path="/한글"), dict(path="/a?x=1"), dict(path="/a#f"), dict(path="//evil/x"[0:0] + "x"),
               dict(host="NEWS.example.com"), dict(host="news.example.com:443"), dict(host=""), dict(host="a b.com"),
               dict(host="news.example.com\r\nX: y"), dict(port=80), dict(port=8443))
        for over in bad:
            with self.subTest(over=over):
                with self.assertRaises(sf.TransportError) as cm:
                    self.transport().request(req(**over), accept_all)
                self.assertEqual(cm.exception.code, "transport_error")
        self.assertEqual(self.connects, [])

    def test_default_tls_context_verifies_certificates_and_hostnames(self):
        transport = sf.PinnedHttpsTransport()
        ctx = transport.ssl_context
        self.assertTrue(ctx.check_hostname)
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertGreaterEqual(ctx.minimum_version, ssl.TLSVersion.TLSv1_2)

    def test_a_custom_context_is_still_forced_to_tls_1_2_or_newer(self):
        ctx = ssl.create_default_context()
        ctx.minimum_version = ssl.TLSVersion.MINIMUM_SUPPORTED
        transport = sf.PinnedHttpsTransport(ssl_context=ctx)
        self.assertGreaterEqual(transport.ssl_context.minimum_version, ssl.TLSVersion.TLSv1_2)


class TestSystemResolver(unittest.TestCase):
    def test_parses_ipv4_and_ipv6_results_and_removes_duplicates(self):
        calls = []

        def fake(host, port, **kwargs):
            calls.append((host, port, kwargs))
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port)),
                    (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2606:2800:220:1::1", port, 0, 0)),
                    (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

        out = sf.SystemResolver(getaddrinfo=fake).resolve(HOST, 443)
        self.assertEqual(out, ["93.184.216.34", "2606:2800:220:1::1"])
        self.assertEqual(calls, [(HOST, 443, {"type": socket.SOCK_STREAM})])

    def test_scope_ids_survive_so_the_ip_check_rejects_them(self):
        fake = lambda host, port, **k: [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("fe80::1%2", port, 0, 2))]
        out = sf.SystemResolver(getaddrinfo=fake).resolve(HOST, 443)
        self.assertEqual(out, ["fe80::1%2"])
        self.assertEqual(sf.ip_block_reason(out[0]), "invalid_ip")

    def test_errors_propagate_to_the_caller(self):
        def boom(host, port, **kwargs):
            raise socket.gaierror("nope")

        with self.assertRaises(socket.gaierror):
            sf.SystemResolver(getaddrinfo=boom).resolve(HOST, 443)

    def test_the_default_resolver_function_is_the_system_one_but_is_not_called_here(self):
        resolver = sf.SystemResolver()
        self.assertIs(resolver._getaddrinfo, socket.getaddrinfo)


# ---------------------------------------------------------------------------
# 상태 확인기 연동 (content_quality)
# ---------------------------------------------------------------------------


class TestStatusProvider(FetchCase):
    def test_provider_returns_http_status_codes(self):
        fetcher = self.make({(HOST, "/a"): html(), (HOST, "/gone"): sf.RawResponse(404, (), b""),
                             (HOST, "/err"): sf.RawResponse(503, (), b"")})
        provider = fetcher.status_provider()
        self.assertIsInstance(provider, cq.StatusProvider)
        self.assertEqual(provider(f"https://{HOST}/a"), 200)
        self.assertEqual(provider(f"https://{HOST}/gone"), 404)
        self.assertEqual(provider(f"https://{HOST}/err"), 503)
        self.assertEqual({r.method for r in self.page_requests()}, {"HEAD"})

    def test_provider_falls_back_to_get_for_head_unfriendly_servers(self):
        for head_status in (400, 403, 405, 501):
            with self.subTest(status=head_status):
                def route(req, head_status=head_status):
                    return sf.RawResponse(head_status, (), b"") if req.method == "HEAD" else html()

                fetcher = self.make({(HOST, "/a"): route})
                self.assertEqual(fetcher.status_provider()(f"https://{HOST}/a"), 200)
                self.assertEqual([r.method for r in self.page_requests()], ["HEAD", "GET"])

    def test_provider_raises_fetch_blocked_with_a_fixed_code(self):
        fetcher = self.make()
        provider = fetcher.status_provider()
        for url, code in (("https://unknown.example.org/a", "source_unregistered"), ("http://news.example.com/a", "url_invalid"),
                          (f"https://{OFF}/a", "source_disabled")):
            with self.subTest(url=url):
                with self.assertRaises(sf.FetchBlocked) as cm:
                    provider(url)
                self.assertEqual(cm.exception.code, code)
        self.assertEqual(self.transport.requests, [])

    def test_check_url_with_a_safe_provider(self):
        fetcher = self.make({(HOST, "/a"): html(), (HOST, "/gone"): sf.RawResponse(410, (), b"")})
        provider = fetcher.status_provider()
        self.assertEqual(cq.check_url(f"https://{HOST}/a", provider), ("ok", "http_200"))
        self.assertEqual(cq.check_url(f"https://{HOST}/gone", provider), ("invalid", "http_410"))
        self.assertEqual(cq.check_url("https://unknown.example.org/a", provider), ("unverified", "FetchBlocked"))
        self.assertEqual(cq.check_url("not a url", provider), ("invalid", "format"))

    def test_filter_items_with_a_safe_provider_keeps_blocked_links_unverified(self):
        fetcher = self.make({(HOST, "/a"): html()})
        provider = fetcher.status_provider()
        items = [{"title": "가나다 라마바 사아자", "summary": "s", "source": "m", "source_url": f"https://{HOST}/a", "date": "2026-09-23"},
                 {"title": "전혀 다른 제목의 기사 입니다", "summary": "s", "source": "m",
                  "source_url": "https://unregistered.example.org/z", "date": "2026-09-23"}]
        log = []
        kept = cq.filter_items(items, PERIOD, [], "k", "domestic", log, fetch=provider)
        self.assertEqual([k["source_url"] for k in kept], [f"https://{HOST}/a", "https://unregistered.example.org/z"])
        checks = [r for r in log if r.get("action") == "url_check"]
        self.assertEqual([(r["url_status"], r["detail"]) for r in checks], [("unverified", "FetchBlocked")])

    def test_arbitrary_callables_and_default_remain_disabled(self):
        self.make({(HOST, "/a"): html()})
        calls = []
        for fn in (lambda u: calls.append(u) or 200, print, calls.append):
            self.assertEqual(cq.check_url(f"https://{HOST}/a", fn), ("unverified", "UrlCheckDisabled"))
        self.assertEqual(cq.check_url(f"https://{HOST}/a"), ("unverified", "UrlCheckDisabled"))
        self.assertEqual((calls, self.transport.requests, self.resolver.calls), ([], [], []))

    def test_a_provider_with_a_system_fetcher_is_blocked_by_the_empty_registry(self):
        provider = sf.SafeFetcher.system().status_provider()
        self.assertEqual(cq.check_url(f"https://{HOST}/a", provider), ("unverified", "FetchBlocked"))


# ---------------------------------------------------------------------------
# 정적·무결성
# ---------------------------------------------------------------------------


class TestModuleIntegrity(unittest.TestCase):
    def tree(self):
        return ast.parse((ROOT / "safe_fetch.py").read_text(encoding="utf-8"))

    def test_module_does_not_read_the_environment_write_files_or_import_ai_modules(self):
        tree = self.tree()
        attrs = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
        for forbidden in ("environ", "getenv", "putenv", "write_text", "write_bytes", "unlink", "remove", "mkdir", "system", "popen", "Popen"):
            self.assertNotIn(forbidden, attrs)
        for forbidden in ("open", "eval", "exec", "__import__", "getattr", "setattr", "compile"):
            self.assertNotIn(forbidden, names)
        mods = set()
        for n in ast.walk(tree):
            if isinstance(n, ast.Import):
                mods |= {a.name.split(".")[0] for a in n.names}
            elif isinstance(n, ast.ImportFrom):
                mods.add((n.module or "").split(".")[0])
        self.assertEqual(mods, {"__future__", "http", "io", "ipaddress", "socket", "ssl", "time", "dataclasses", "urllib",
                                "robots_matcher", "content_quality", "source_registry"})

    def test_every_block_code_used_in_the_source_is_declared(self):
        used = set()
        for n in ast.walk(self.tree()):
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in ("_Blocked", "FetchBlocked", "TransportError") \
                    and n.args and isinstance(n.args[0], ast.Constant) and isinstance(n.args[0].value, str):
                used.add(n.args[0].value)
        self.assertTrue(used)
        self.assertLessEqual(used, set(sf.BLOCK_CODES))

    def test_registry_gate_is_called_before_dns_and_transport_in_the_source(self):
        fetch = next(n for n in ast.walk(self.tree()) if isinstance(n, ast.FunctionDef) and n.name == "_fetch")
        order = [name for _, name in sorted((c.lineno, c.func.attr) for c in ast.walk(fetch)
                                            if isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute)
                                            and c.func.attr in ("_validate", "_check_robots", "_request"))]
        self.assertEqual(order, ["_validate", "_check_robots", "_request"])
        request = next(n for n in ast.walk(self.tree()) if isinstance(n, ast.FunctionDef) and n.name == "_request")
        calls = [name for _, name in sorted((c.lineno, c.func.attr) for c in ast.walk(request)
                                            if isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute)
                                            and c.func.attr in ("take", "_resolve", "_wait", "request"))]
        self.assertEqual(calls[:4], ["take", "_resolve", "_wait", "request"])

    def test_dns_is_resolved_exactly_once_per_request_in_the_source(self):
        resolves = [n for n in ast.walk(self.tree()) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                    and n.func.attr == "resolve"]
        self.assertEqual(len(resolves), 1)  # `_resolve` 안의 한 곳뿐: 검증한 IP 외의 재해석 경로가 없다

    def test_shipped_registry_stays_empty_and_data_is_untouched(self):
        self.assertEqual(source_registry.load_registry().sources, ())
        self.assertEqual(json.loads((ROOT / "ops" / "source_registry.json").read_text(encoding="utf-8")),
                         {"schema_version": 1, "sources": []})

    def test_default_check_url_path_is_still_disabled(self):
        self.assertEqual(cq.check_url("https://a.com/x"), ("unverified", "UrlCheckDisabled"))
        import inspect
        self.assertIs(inspect.signature(cq.filter_items).parameters["fetch"].default, cq._http_status)


if __name__ == "__main__":
    unittest.main()
