"""주간·월간 보고서 생성 진입점 (P7-6). 기본은 **쓰지 않는 미리보기(dry run)** 다.

    python run_reports.py weekly 2026-09-W3 [--data-dir DIR] [--include-legacy-monthly] [--generated-on YYYY-MM-DD]
    python run_reports.py monthly 2026-09   [--data-dir DIR] [--include-legacy-monthly] [--generated-on YYYY-MM-DD]
    ... --write --out-dir DIR [--overwrite]

- 입력(`--data-dir`, 기본은 이 저장소의 `data/`)은 **읽기만** 한다. 수집·네트워크·AI·환경변수는 쓰지 않는다.
- 파일은 `--write`와 `--out-dir`을 **둘 다** 줄 때만 쓴다(`<out-dir>/analytics/weekly|monthly/` 아래). `--out-dir`에는 기본값이 없다.
- 이미 있는 파일은 `--overwrite` 없이는 건드리지 않는다.
종료 코드(`EXIT_CODE=`): 0 = 미리보기 또는 저장 성공 / 1 = 데이터 없음(NO_DATA, 정상 상황) / 2 = 사용법·입력 오류(잘못된 기간·날짜·`--out-dir`,
`--write`만 지정, 설정 파일 오류) / 3 = 저장 계층 오류(이미 있음, 쓰기·복구 실패, 검증 실패, 비밀정보 의심 — `REASON=`과 `DETAIL=` 참조) /
70 = 예기치 않은 내부 오류(`STATUS=INTERNAL_ERROR`, 예외 종류만 출력하고 내용은 출력하지 않는다).
"""

from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path

import dates
import report_items
import report_monthly
import report_scoring
import report_store
import report_weekly

EXIT_OK, EXIT_NO_DATA, EXIT_USAGE, EXIT_STORE, EXIT_INTERNAL = 0, 1, 2, 3, 70


def _parser():
    p = argparse.ArgumentParser(prog="run_reports.py", description="주간·월간 보고서 생성(기본: 미리보기)")
    p.add_argument("kind", choices=("weekly", "monthly"))
    p.add_argument("period", help="주간: YYYY-MM-Wn, 월간: YYYY-MM")
    p.add_argument("--data-dir", type=Path, default=None, help="읽을 data 폴더(읽기 전용)")
    p.add_argument("--out-dir", type=Path, default=None, help="저장 루트(--write와 함께 필수, 기본값 없음)")
    p.add_argument("--write", action="store_true", help="실제로 파일을 쓴다")
    p.add_argument("--overwrite", action="store_true", help="이미 있는 파일을 덮어쓴다(기본은 거부)")
    p.add_argument("--include-legacy-monthly", action="store_true", help="구형 월간 파일 항목 포함(주간에서 파생된 항목은 제외)")
    p.add_argument("--generated-on", default=None, help="보고서에 기록할 생성일 YYYY-MM-DD(기본: 오늘, KST)")
    return p


def _report(status: str, code: int, **fields) -> int:
    print(f"STATUS={status}")
    for k, v in fields.items():
        print(f"{k}={v}")
    print(f"EXIT_CODE={code}")
    return code


def _check_period(kind, period):
    """기간 문자열만 검증한다(데이터는 읽지 않는다). 잘못되면 StoreError(path_invalid)."""
    (report_store.weekly_paths if kind == "weekly" else report_store.monthly_paths)(".", period)


def _store_failure(e) -> int:
    code = EXIT_USAGE if e.code == "path_invalid" else EXIT_STORE  # 경로·입력 문제는 사용법 오류, 나머지는 저장 계층 오류
    return _report("ERROR", code, REASON=e.code, DETAIL=e.detail)


def main(argv=None) -> int:
    args = _parser().parse_args(argv)
    if args.write and args.out_dir is None:
        return _report("ERROR", EXIT_USAGE, REASON="--write requires --out-dir")
    try:
        generated = date.fromisoformat(args.generated_on) if args.generated_on else dates.today_kst()
    except ValueError:
        return _report("ERROR", EXIT_USAGE, REASON="invalid --generated-on")
    try:
        _check_period(args.kind, args.period)
    except report_store.StoreError:
        return _report("ERROR", EXIT_USAGE, REASON="invalid period")
    if args.write:
        try:
            report_store.validate_output_root(args.out_dir)  # 데이터를 읽기 전에 저장 루트부터 거부한다
        except report_store.StoreError as e:
            return _report("ERROR", EXIT_USAGE, REASON="out_dir_invalid", DETAIL=e.detail)
    try:
        loaded = report_items.load_weekly_items(args.data_dir, include_legacy_monthly=args.include_legacy_monthly)
        if args.kind == "weekly":
            result = report_weekly.build_weekly_reports(loaded.items, args.period, generated_on=generated)
            plan, save = report_store.plan_weekly, report_store.save_weekly
        else:
            result = report_monthly.build_monthly_reports(loaded.items, args.period, generated_on=generated, include_legacy_monthly=args.include_legacy_monthly)
            plan, save = report_store.plan_monthly, report_store.save_monthly
        if result.get("status") != "ok":
            return _report("NO_DATA", EXIT_NO_DATA, PERIOD=args.period, REASON="no series data for this period; nothing written")
        if not args.write:
            planned = plan(result, args.out_dir if args.out_dir is not None else Path("."))
            return _report("DRY_RUN", EXIT_OK, PERIOD=args.period, FILES=len(planned), BYTES=sum(len(p.text.encode("utf-8")) for p in planned),
                           NOTE="nothing was written; pass --write --out-dir DIR to save")
        written = save(result, args.out_dir, overwrite=args.overwrite)
    except report_store.StoreError as e:
        return _store_failure(e)
    except report_scoring.KeywordConfigError as e:
        return _report("ERROR", EXIT_USAGE, REASON="config_invalid", DETAIL=str(e))
    except Exception as e:  # 예기치 않은 오류: 내용(경로·데이터 일부가 섞일 수 있음)은 출력하지 않고 종류만 알린다
        return _report("INTERNAL_ERROR", EXIT_INTERNAL, REASON=type(e).__name__)
    return _report("WRITTEN", EXIT_OK, PERIOD=args.period, FILES=len(written), OUT_DIR=args.out_dir)


if __name__ == "__main__":
    sys.exit(main())
