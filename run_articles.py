"""기사 수집 파이프라인 CLI (기본 비활성). 출력은 고정 코드와 건수만 — 기사 내용·URL·예외 메시지는 출력하지 않는다.

    py run_articles.py status        # 수집 스위치·feed 설정·Registry 상태를 읽기만 해서 보여 준다
    py run_articles.py collect       # 수집 스위치가 꺼져 있으면 STATUS=COLLECTION_DISABLED 로 끝난다(아무것도 조회·저장하지 않음)
    py run_articles.py check-store --dir <data 폴더>   # 저장된 articles/ 문서 검증(읽기만)

실제 조회기(`SafeFetcher`) 연결은 이 파일에 **없다**. 수집을 켜는 것은 별도 승인된 PR(`COLLECTION_ENABLED` 변경, 조회기 연결, P5 방어선 테스트 갱신)이며,
그때까지 `collect`는 스위치를 켜도 `FETCHER_UNAVAILABLE`로 끝난다. 환경변수와 인자로는 수집을 켤 수 없다.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import article_store
import collection_pipeline
import source_runner
from report_store import StoreError

EXIT_OK, EXIT_USAGE, EXIT_STORE, EXIT_INTERNAL = 0, 2, 3, 70


def _out(**kv):
    for k, v in kv.items():
        print(f"{k}={v}")


def cmd_status() -> int:
    try:
        feeds = collection_pipeline.load_feed_configs()
        feeds_state = len(feeds)
    except collection_pipeline.FeedConfigError as e:
        feeds_state = e.code
    _out(STATUS="OK", COLLECTION_ENABLED=source_runner.COLLECTION_ENABLED is True, FEEDS=feeds_state)
    return EXIT_OK


def cmd_collect(fetcher_factory=None) -> int:
    gate = collection_pipeline.run_pipeline((), fetcher=None)  # 스위치 확인만. 꺼져 있으면 여기서 끝나고 설정 파일도 읽지 않는다
    if gate.code == "collection_disabled":
        _out(STATUS="COLLECTION_DISABLED")
        return EXIT_OK
    fetcher = fetcher_factory() if fetcher_factory else None
    if fetcher is None:
        _out(STATUS="FETCHER_UNAVAILABLE")
        return EXIT_OK
    try:
        feeds = collection_pipeline.load_feed_configs()
    except collection_pipeline.FeedConfigError as e:
        _out(STATUS="CONFIG_ERROR", REASON=e.code)
        return EXIT_STORE
    report = collection_pipeline.run_pipeline(feeds, fetcher=fetcher)
    _out(STATUS="DRY_RUN" if report.code == "ok" else report.code.upper(), ARTICLES=len(report.articles))
    for o in report.feeds:
        _out(FEED=o.source_id, CODE=o.code, ACCEPTED=o.accepted, DROPPED=o.dropped, ENTRY_BLOCKED=o.entry_blocked)
    return EXIT_OK  # 저장은 이 명령이 하지 않는다(별도 승인 후 article_store.save_articles)


def cmd_check_store(directory: str) -> int:
    base = Path(directory) / article_store.DIR_NAME
    if not base.is_dir():
        _out(STATUS="NO_DATA")
        return EXIT_OK
    total = 0
    try:
        idx = base / "index.json"
        if idx.exists():
            article_store.validate_index(json.loads(idx.read_text(encoding="utf-8")))
        for f in sorted(base.glob("*.json")):
            if f.name != "index.json":
                total += len(article_store.validate_month_doc(json.loads(f.read_text(encoding="utf-8")), f.stem))
    except StoreError as e:
        _out(STATUS="STORE_CORRUPT", REASON=e.code)
        return EXIT_STORE
    except (OSError, ValueError):
        _out(STATUS="STORE_CORRUPT", REASON="store_corrupt")
        return EXIT_STORE
    _out(STATUS="OK", ARTICLES=total)
    return EXIT_OK


def main(argv=None, *, fetcher_factory=None) -> int:
    parser = argparse.ArgumentParser(prog="run_articles.py")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    sub.add_parser("collect")
    c = sub.add_parser("check-store")
    c.add_argument("--dir", required=True)
    try:
        args = parser.parse_args(argv)
    except SystemExit as e:
        return EXIT_USAGE if e.code else EXIT_OK
    try:
        if args.cmd == "status":
            return cmd_status()
        if args.cmd == "collect":
            return cmd_collect(fetcher_factory)
        return cmd_check_store(args.dir)
    except Exception:
        _out(STATUS="INTERNAL_ERROR")
        return EXIT_INTERNAL


if __name__ == "__main__":
    sys.exit(main())
