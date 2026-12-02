"""P9-5(저장 계층): 표준 Article을 월별 JSON 문서로 계획·검증·저장한다. 쓰기는 P8 `report_store.write_files`만 쓴다.

레이아웃(`<out-dir>` 아래, `analytics/`와 마찬가지로 기존 `data/` 파일은 건드리지 않는다)
- `articles/YYYY-MM.json`: 발행일이 그 달인 기사(최신순). 날짜를 쓸 수 없는 기사는 `articles/undated.json`.
- `articles/index.json`: 월 목록과 건수(사이트가 어떤 파일을 읽을지 아는 용도).

안전 규칙은 `report_store`의 것을 그대로 쓴다: 원자적 쓰기, 덮어쓰기 거부(`overwrite=True` 없이는 하나라도 있으면 아무것도 안 씀),
롤백 실패 보고, 저장 루트 검증(`..`·루트·링크 거부), 비밀정보처럼 보이는 문자열 거부(`find_unsafe_fields`).
기존 월 문서가 있으면 그 기사를 먼저 읽어 합친다(같은 `id`는 기존 것을 유지). 읽는 쪽도 같은 검증을 거친다(손상 문서는 `store_corrupt`).
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import article_model
import report_store
from report_store import PlannedFile, StoreError

SCHEMA_VERSION = 1
DIR_NAME = "articles"
MAX_ARTICLES_PER_DOC = 5000
_MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
_DOC_KEYS = {"schema_version", "type", "month", "articles"}
_INDEX_KEYS = {"schema_version", "type", "total", "months"}


def _month_of(a) -> str:
    return a.published[:7] if a.published else "undated"


def _doc(month, articles) -> dict:
    return {"schema_version": SCHEMA_VERSION, "type": "articles", "month": month,
            "articles": [article_model.article_to_dict(a) for a in article_model.sort_articles(articles)]}


def validate_month_doc(doc, month=None):
    """월 문서를 엄격히 검증해 Article 목록으로 돌려준다. 어긋나면 StoreError('store_corrupt')."""
    def bad(d):
        raise StoreError("store_corrupt", d)
    if type(doc) is not dict or set(doc) != _DOC_KEYS or doc["schema_version"] != SCHEMA_VERSION or doc["type"] != "articles":
        bad("shape")
    m = doc["month"]
    if type(m) is not str or not (m == "undated" or _MONTH_RE.match(m)) or (month is not None and m != month):
        bad("month")
    if type(doc["articles"]) is not list or len(doc["articles"]) > MAX_ARTICLES_PER_DOC:
        bad("articles")
    out, ids = [], set()
    for raw in doc["articles"]:
        try:
            a = article_model.article_from_dict(raw)
        except article_model.ArticleError:
            bad("article")
        if a.id in ids or _month_of(a) != m:
            bad("article")
        ids.add(a.id)
        out.append(a)
    return out


def _index(counts: dict) -> dict:
    months = [{"month": m, "count": n} for m, n in sorted(counts.items(), key=lambda kv: (kv[0] == "undated", kv[0]), reverse=False)]
    # 최신 월이 먼저, undated는 마지막
    dated = sorted((x for x in months if x["month"] != "undated"), key=lambda x: x["month"], reverse=True)
    undated = [x for x in months if x["month"] == "undated"]
    return {"schema_version": SCHEMA_VERSION, "type": "articles_index", "total": sum(counts.values()), "months": dated + undated}


def validate_index(doc):
    if type(doc) is not dict or set(doc) != _INDEX_KEYS or doc["schema_version"] != SCHEMA_VERSION or doc["type"] != "articles_index":
        raise StoreError("store_corrupt", "index")
    months = doc["months"]
    if type(months) is not list or type(doc["total"]) is not int:
        raise StoreError("store_corrupt", "index")
    for x in months:
        if type(x) is not dict or set(x) != {"month", "count"} or type(x["count"]) is not int or type(x["month"]) is not str \
                or not (x["month"] == "undated" or _MONTH_RE.match(x["month"])):
            raise StoreError("store_corrupt", "index")
    if sum(x["count"] for x in months) != doc["total"]:
        raise StoreError("store_corrupt", "index")
    return doc


def _serialize(doc) -> str:
    unsafe = report_store.find_unsafe_fields(doc)
    if unsafe:
        raise StoreError("unsafe_content", "; ".join(unsafe[:report_store.MAX_UNSAFE_REPORTED]))
    return json.dumps(doc, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def _read_existing(path: Path, month):
    if not path.exists():
        return []
    try:
        return validate_month_doc(json.loads(path.read_text(encoding="utf-8")), month)
    except StoreError:
        raise
    except (OSError, ValueError):
        raise StoreError("store_corrupt", path.name) from None


def plan_articles(articles, out_dir) -> list:
    """기사 → 쓸 파일 계획(월 문서 + index). 기존 월 문서는 읽어서 합친다. 아무것도 쓰지 않는다."""
    articles = list(articles)
    if not articles:
        raise StoreError("nothing_to_write")
    root = report_store.validate_output_root(out_dir)
    base = root / DIR_NAME
    by_month: dict = {}
    for a in articles:
        by_month.setdefault(_month_of(a), []).append(a)
    planned, counts = [], {}
    # 기존 index가 알려 주는 다른 달도 건수에 포함한다
    index_path = base / "index.json"
    if index_path.exists():
        try:
            for x in validate_index(json.loads(index_path.read_text(encoding="utf-8")))["months"]:
                counts[x["month"]] = x["count"]
        except StoreError:
            raise
        except (OSError, ValueError):
            raise StoreError("store_corrupt", "index.json") from None
    for month, items in sorted(by_month.items()):
        path = base / f"{month}.json"
        existing = _read_existing(path, month)
        known = {a.id for a in existing}
        merged = existing + [a for a in items if a.id not in known]
        counts[month] = len(merged)
        planned.append(PlannedFile(path, _serialize(_doc(month, merged)), "articles"))
    planned.append(PlannedFile(index_path, _serialize(_index(counts)), "articles"))
    return planned


def save_articles(articles, out_dir, *, overwrite=False) -> list:
    return report_store.write_files(plan_articles(articles, out_dir), overwrite=overwrite)
