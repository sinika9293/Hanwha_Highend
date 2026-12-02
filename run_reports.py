"""주간·월간 보고서 생성 진입점 (P7-6). 기본은 **쓰지 않는 미리보기(dry run)** 다.

    python run_reports.py weekly 2026-09-W3 [--data-dir DIR] [--include-legacy-monthly] [--generated-on YYYY-MM-DD]
    python run_reports.py monthly 2026-09   [--data-dir DIR] [--include-legacy-monthly] [--generated-on YYYY-MM-DD]
    ... --write --out-dir DIR [--overwrite]

- 입력(`--data-dir`, 기본은 이 저장소의 `data/`)은 **읽기만** 한다. 수집·네트워크·AI·환경변수는 쓰지 않는다.
- 파일은 `--write`와 `--out-dir`을 **둘 다** 줄 때만 쓴다(`<out-dir>/analytics/weekly|monthly/` 아래). `--out-dir`에는 기본값이 없다.
- 이미 있는 파일은 `--overwrite` 없이는 건드리지 않는다.
종료 코드: 0 = 미리보기 또는 저장 성공 / 1 = 데이터 없음 / 2 = 오류(저장 실패 포함).
"""

from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path

import dates
import report_items
import report_monthly
import report_store
import report_weekly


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


def main(argv=None) -> int:
    args = _parser().parse_args(argv)
    if args.write and args.out_dir is None:
        return _report("ERROR", 2, REASON="--write requires --out-dir")
    try:
        generated = date.fromisoformat(args.generated_on) if args.generated_on else dates.today_kst()
    except ValueError:
        return _report("ERROR", 2, REASON="invalid --generated-on")
    try:
        loaded = report_items.load_weekly_items(args.data_dir, include_legacy_monthly=args.include_legacy_monthly)
        if args.kind == "weekly":
            result = report_weekly.build_weekly_reports(loaded.items, args.period, generated_on=generated)
            plan = report_store.plan_weekly
            save = report_store.save_weekly
        else:
            result = report_monthly.build_monthly_reports(loaded.items, args.period, generated_on=generated, include_legacy_monthly=args.include_legacy_monthly)
            plan = report_store.plan_monthly
            save = report_store.save_monthly
    except ValueError:
        return _report("ERROR", 2, REASON="invalid period")
    if result.get("status") != "ok":
        return _report("NO_DATA", 1, PERIOD=args.period, REASON="no series data for this period; nothing written")
    target = args.out_dir if args.out_dir is not None else Path(".")
    try:
        if not args.write:
            planned = plan(result, target)
            return _report("DRY_RUN", 0, PERIOD=args.period, FILES=len(planned), BYTES=sum(len(p.text.encode("utf-8")) for p in planned),
                           NOTE="nothing was written; pass --write --out-dir DIR to save")
        written = save(result, args.out_dir, overwrite=args.overwrite)
    except report_store.StoreError as e:
        return _report("ERROR", 2, REASON=e.code, DETAIL=e.detail)
    return _report("WRITTEN", 0, PERIOD=args.period, FILES=len(written), OUT_DIR=args.out_dir)


if __name__ == "__main__":
    sys.exit(main())
