"""출처 수집 수동 진입점 (기본 비활성화).

`source_runner.COLLECTION_ENABLED`가 False(기본)이면 Registry·네트워크·환경변수·파일에 아무것도 하지 않고 `STATUS=SKIPPED`,
종료 코드 0으로 끝난다. 환경변수·인자로는 켜지지 않는다. 이 단계에는 수집 대상을 찾아내는 기능이 없어(`discover_targets`는 비어 있음)
켜져 있어도 요청할 대상이 없다. 어떤 경우에도 데이터를 쓰지 않는다(`DATA_CHANGED=false`).
"""

from __future__ import annotations

import sys

import source_runner


def discover_targets():
    """수집 대상 발견은 이후 단계(P6)의 범위다. 지금은 대상이 없다."""
    return ()


def _report(status: str, code: int, reason: str) -> None:
    print(f"STATUS={status}")
    print("DATA_CHANGED=false")
    print(f"EXIT_CODE={code}")
    print(f"REASON={reason}")


def main() -> int:
    if source_runner.COLLECTION_ENABLED is not True:
        _report("SKIPPED", 0, "source collection is disabled (default); nothing was requested or modified")
        return 0
    targets = discover_targets()
    if not targets:
        _report("SKIPPED", 0, "no collection targets; nothing was requested or modified")
        return 0
    from safe_fetch import SafeFetcher  # 켜져 있고 대상이 있을 때만 실제 구성요소를 만든다

    report = source_runner.run_collection(targets, fetcher=SafeFetcher.system())
    if report.code == "ok":
        _report("OK", 0, f"checked {len(report.results)} targets")
        return 0
    _report("BLOCKED", 1, f"collection result: {report.code}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
