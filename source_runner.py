"""출처 수집 실행기(P5-5): 출처 Registry와 SafeFetcher를 하나의 신규 수집 경로로 연결한다 (기본 비활성화).

`COLLECTION_ENABLED`는 **코드 상수**이며 `False`가 기본이다. 환경변수·인자·설정 파일·Registry 내용으로 켜지지 않고, 승인된 PR이
이 상수를 바꿀 때만 켜진다. 꺼져 있으면 `run_collection`은 Registry를 읽지도, fetcher를 건드리지도 않고 즉시 돌려준다.

켜져 있어도 대상마다 아래를 모두 통과해야 요청이 나간다(어느 하나라도 실패하면 그 대상만 차단하고 나머지는 계속한다).
1. 출처 ID 판정: 등록·활성화·라이선스 승인·이용 범위(`use`) — 아니면 `source_*`/`license_unverified`/`use_not_permitted`.
2. URL 판정: `validate_url` 규칙과, URL의 호스트가 **같은 출처**의 도메인인지(다른 출처의 URL이면 `source_mismatch`).
3. `SafeFetcher.fetch`: Registry 재확인, robots.txt, DNS 공인 IP 검증과 IP 고정, 수동 리다이렉트 재검증, 크기·시간·유형 제한.

fetcher는 `SafeFetcher` 인스턴스여야 한다(그 외 객체는 `fetcher_invalid`). 이 모듈은 파일을 쓰지 않고 환경변수를 읽지 않으며 대상을 스스로 찾아내지도
않는다(대상 발견·본문 파싱·저장은 이후 단계의 범위다). 예외를 던지지 않고 `RunReport`로 답한다.
"""

from __future__ import annotations

from dataclasses import dataclass

from safe_fetch import SafeFetcher
from source_registry import USES, decide_source, decide_url

COLLECTION_ENABLED = False  # 기본 비활성화. 승인된 PR로만 바꾼다.

MAX_TARGETS = 50
METHODS = ("GET", "HEAD")


@dataclass(frozen=True)
class Target:
    source_id: str
    url: str


@dataclass(frozen=True)
class TargetResult:
    source_id: str
    url: str
    ok: bool
    code: str  # "ok" 또는 차단 사유(Registry·SafeFetcher의 고정 코드, source_mismatch, internal_error 등)
    status: int = 0
    content_type: str = ""
    body_bytes: int = 0
    requests_made: int = 0


@dataclass(frozen=True)
class RunReport:
    enabled: bool
    code: str  # collection_disabled | fetcher_invalid | invalid_input | too_many_targets | ok | blocked
    results: tuple = ()


def _blocked(target, code):
    source_id = target.source_id if isinstance(target, Target) and isinstance(target.source_id, str) else ""
    url = target.url if isinstance(target, Target) and isinstance(target.url, str) else ""
    return TargetResult(source_id[:80], url[:300], False, code)


def _run_one(target, fetcher, method, use) -> TargetResult:
    if not isinstance(target, Target):
        return _blocked(target, "invalid_input")
    by_id = decide_source(target.source_id, use)
    if not by_id.allowed:
        return _blocked(target, by_id.code)
    by_url = decide_url(target.url, use)
    if not by_url.allowed:
        return _blocked(target, by_url.code)
    if by_url.source_id != target.source_id:
        return _blocked(target, "source_mismatch")  # URL이 다른 출처의 도메인이다
    fetched = fetcher.fetch(target.url, method=method, use=use)
    if not fetched.ok:
        return _blocked(target, fetched.code)
    return TargetResult(target.source_id, target.url, True, "ok", fetched.status, fetched.content_type,
                        len(fetched.body), fetched.requests_made)


def run_collection(targets, *, fetcher, method: str = "HEAD", use: str = "link") -> RunReport:
    """Registry 승인 출처의 대상 URL만 SafeFetcher로 조회한다. 꺼져 있으면 아무것도 하지 않는다."""
    if COLLECTION_ENABLED is not True:
        return RunReport(False, "collection_disabled")
    if not isinstance(fetcher, SafeFetcher):
        return RunReport(True, "fetcher_invalid")
    if method not in METHODS or type(use) is not str or use not in USES:
        return RunReport(True, "invalid_input")
    if not isinstance(targets, (list, tuple)):
        return RunReport(True, "invalid_input")
    if len(targets) > MAX_TARGETS:
        return RunReport(True, "too_many_targets")
    results = []
    for target in targets:
        try:
            results.append(_run_one(target, fetcher, method, use))
        except Exception:
            results.append(_blocked(target, "internal_error"))
    code = "ok" if results and all(r.ok for r in results) else ("blocked" if results else "ok")
    return RunReport(True, code, tuple(results))
