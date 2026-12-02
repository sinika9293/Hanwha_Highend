"""P7-2: 통합 Item(`report_items`)을 도메인별 고유 기사로 묶고 14개 뷰·지역·공통 태그로 집계한다 (순수 함수, 읽기 전용).

집계 원칙
- 주거(insight)와 라이프스타일(lifestyle)은 **독립**으로 집계하고, 공통 태그(P6 `common_tags`)로만 교차한다.
- 1차 분류는 원본 파일의 카테고리(`Item.category`)다. P6 `classify`는 같은 기사가 다른 뷰에도 걸리는지(복수 분류)와 공통 태그를
  보는 데에만 쓰며, 원본 분류를 바꾸지 않는다. 어느 뷰에도 걸리지 않으면 `unclassified_candidates`로 따로 센다.
- 기사 = 도메인 안에서 **URL 키**(`article_keys.url_key`)가 같은 항목 묶음. URL이 없으면 정규화 제목(8자 이상) + 출처 + 날짜의 대체 키,
  제목이 너무 짧으면 항목 하나가 기사 하나다(병합하지 않음). 같은 URL이면 제목이 달라도 한 기사이며, 원본 항목별 추출 정보(`extractions`)는
  모두 보존한다. 병합한 항목 수와 원본 참조(`item_refs`)를 남긴다.
- 뷰별 건수는 복수 분류 때문에 합이 도메인 고유 기사 수보다 클 수 있다. 전체 고유 기사 수와 뷰별 건수는 별개의 숫자다.
- 주간 시계열에 쓸 수 있는 Item(`series_eligible`)만 쓴다. 구형 월간 항목은 `include_legacy_monthly=True`일 때만 들어오며, 이미 같은 주간 데이터에
  파생된 것(`derived_from_weeks`가 읽은 주차와 겹침)은 버리고 기록한다.
- `basis="label"`(실제 날짜를 읽지 못해 라벨로 귀속) 항목은 기사 수에는 들어가지만 `period_reliable=False`이며, 날짜 기반 증감·최신성 분석(P7-3)에서 빠진다.
- 점수·건수는 보도량이다. 시장 수요나 사업성의 근거가 아니다.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import date
from urllib.parse import urlsplit

import article_keys
import report_items
import view_region
import view_registry

SCHEMA_VERSION = 1
MIN_SAMPLE = 5  # 이보다 적은 기사로는 비중·증감을 해석하지 않는다
MIN_VIEW_ARTICLES = 3
TEXT_LIMIT = 6000
CANDIDATE_LIST_LIMIT = 50
REGIONS = ("domestic", "overseas", "unknown")


@dataclass(frozen=True)
class Extraction:
    """원본 항목 하나의 추출 정보(같은 기사에서 여러 시설·사례를 뽑았을 때 각각 보존한다)."""

    ref: str
    category: str
    title: str
    schema_kind: str
    bucket: str | None
    group: str | None
    summary: str | None
    source: str | None
    facility_type: str | None
    trend_label: str | None
    location: str | None
    developer: str | None
    highlight: str | None
    declared_region: str | None
    published: date | None
    date_status: str
    basis: str
    issues: tuple


@dataclass(frozen=True)
class Article:
    article_key: str
    domain: str
    key_kind: str  # url | fallback | item
    url: str | None
    primary_views: tuple  # 원본 카테고리(레지스트리 순서)
    text_matches: tuple  # P6 classify가 텍스트에서 찾은 모든 뷰 id
    secondary_views: tuple  # text_matches - primary_views (같은 도메인 + 다른 도메인)
    cross_domain_views: tuple  # secondary 중 다른 도메인의 뷰
    tags: tuple  # 공통 태그(레지스트리 순서): 1차 뷰의 태그 + 텍스트가 걸린 뷰의 태그
    region: str  # domestic | overseas | unknown
    region_basis: str  # declared | detected | declared_conflict | none
    outlets: tuple  # 출처명(없으면 URL 호스트)
    titles: tuple
    extractions: tuple
    item_refs: tuple
    weeks: tuple
    months: tuple
    published: date | None  # 실제 날짜 범위(basis=range)에 속한 항목의 신뢰 가능한 발행일 중 가장 이른 것
    period_reliable: bool  # 모든 항목이 실제 날짜 기반(basis=range)으로 귀속됨
    date_issues: tuple
    merged_items: int
    within_file_duplicates: int
    files: tuple
    text: str


@dataclass(frozen=True)
class Aggregation:
    scope: dict
    articles: tuple
    summary: dict


# ---------------------------------------------------------------------------
# 키·텍스트
# ---------------------------------------------------------------------------


def key_for_item(item):
    """(기사 키, 종류). URL 키 → 대체 키(제목+출처+날짜) → 항목 키 순서."""
    uk = article_keys.url_key(item.source_url) if item.source_url else None
    if uk:
        return uk, "url"
    norm = article_keys.key_text(item.title)
    if len(norm) >= article_keys.MIN_TITLE_KEY_LEN:
        payload = chr(0).join((norm, article_keys.key_text(item.source or ""), item.published.isoformat() if item.published else ""))
        return "fb1:" + hashlib.sha256(payload.encode("utf-8")).hexdigest(), "fallback"
    return item.item_id, "item"


def _outlet(item):
    if item.source:
        return item.source.strip()
    host = urlsplit(item.source_url).hostname if item.source_url else None
    return host or None


def _extraction(it) -> Extraction:
    return Extraction(it.ref, it.category, it.title, it.schema_kind, it.bucket, it.group, it.summary, it.source, it.facility_type,
                      it.trend_label, it.location, it.developer, it.highlight, it.declared_region, it.published, it.date_status,
                      it.week.basis, it.issues)


def _text_of(items) -> str:
    parts = []
    for it in items:
        parts.append(it.title)
        if it.summary:
            parts.append(it.summary)
        if it.highlight:
            parts.append(it.highlight)
    return chr(10).join(parts)[:TEXT_LIMIT]


# ---------------------------------------------------------------------------
# 범위 선택
# ---------------------------------------------------------------------------


def select_items(items, *, month=None, week_label=None, include_legacy_monthly=False):
    """집계 대상 Item과 제외 현황. 주간 시계열 가능 항목만; 구형 월간은 옵션이 있을 때만(주간에서 파생된 것은 제외)."""
    weekly_labels = {i.week.label for i in items if i.week.label}
    kept, ex = [], {"not_series_eligible": 0, "legacy_monthly_not_requested": 0, "legacy_dropped_derived": 0, "outside_scope": 0}
    for it in items:
        legacy = it.schema_kind.startswith("legacy_monthly_")
        if legacy:
            if not include_legacy_monthly:
                ex["legacy_monthly_not_requested"] += 1
                continue
            if set(it.derived_from_weeks) & weekly_labels:
                ex["legacy_dropped_derived"] += 1
                continue
            if week_label is not None or (month is not None and it.attribution_month != month):
                ex["outside_scope"] += 1
                continue
            kept.append(it)
            continue
        if not it.series_eligible:
            ex["not_series_eligible"] += 1
            continue
        if (month is not None and it.attribution_month != month) or (week_label is not None and it.week.label != week_label):
            ex["outside_scope"] += 1
            continue
        kept.append(it)
    return tuple(sorted(kept, key=lambda i: i.ref)), ex


# ---------------------------------------------------------------------------
# 기사 구성
# ---------------------------------------------------------------------------


def _region_of(group_items, text):
    declared = {i.declared_region for i in group_items if i.declared_region}
    if len(declared) == 1:
        return declared.pop(), "declared"
    if len(declared) > 1:
        return "unknown", "declared_conflict"
    extra = " ".join(i.region_text for i in group_items if i.region_text)
    detected = view_region.detect_region((extra + chr(10) + text).strip())
    return (detected, "detected") if detected != "unknown" else ("unknown", "none")


def build_articles(items, domain, registry=None) -> tuple:
    """한 도메인의 Item을 고유 기사로 묶는다(입력 순서와 무관, 기사 키 순 정렬)."""
    reg = registry or view_registry.get_registry()
    order = {v.id: n for n, v in enumerate(reg.views)}
    groups: dict = {}
    for it in sorted((i for i in items if i.domain == domain), key=lambda i: i.ref):
        key, kind = key_for_item(it)
        groups.setdefault((key, kind), []).append(it)
    out = []
    for (key, kind), g in sorted(groups.items(), key=lambda kv: kv[0][0]):
        primary = tuple(sorted({i.category for i in g}, key=order.get))
        text = _text_of(g)
        matches = view_registry.classify(text, registry=reg)
        text_matches = tuple(sorted({m.view_id for m in matches}, key=order.get))
        secondary = tuple(v for v in text_matches if v not in primary)
        dom_of = {v.id: v.domain for v in reg.views}
        own_domain = "housing" if domain == "insight" else "lifestyle"
        cross = tuple(v for v in secondary if dom_of[v] != own_domain)
        tag_pool = set()
        for vid in set(primary) | set(text_matches):
            tag_pool.update(reg.by_id(vid).tags)
        tags = tuple(t for t in reg.tag_ids() if t in tag_pool)
        region, basis = _region_of(g, text)
        dated = [i.published for i in g if i.week.basis == "range" and i.published is not None and i.date_status == "ok"]
        urls = sorted(i.source_url for i in g if i.source_url)
        titles = tuple(dict.fromkeys(i.title for i in g))
        date_issues = tuple(sorted({c for i in g for c in i.issues if c.startswith("date_") or c == "missing_date"}))
        out.append(Article(
            article_key=key, domain=domain, key_kind=kind, url=urls[0] if urls else None, primary_views=primary, text_matches=text_matches,
            secondary_views=secondary, cross_domain_views=cross, tags=tags, region=region, region_basis=basis,
            outlets=tuple(sorted({o for o in (_outlet(i) for i in g) if o})), titles=titles,
            extractions=tuple(_extraction(i) for i in g), item_refs=tuple(i.ref for i in g),
            weeks=tuple(sorted({i.week.label for i in g if i.week.label})), months=tuple(sorted({i.attribution_month for i in g if i.attribution_month})),
            published=min(dated) if dated else None, period_reliable=all(i.week.basis == "range" for i in g), date_issues=date_issues,
            merged_items=len(g) - 1, within_file_duplicates=sum(1 for i in g if i.duplicate_of), files=tuple(sorted({i.source_file for i in g})),
            text=text,
        ))
    return tuple(out)


# ---------------------------------------------------------------------------
# 요약 집계
# ---------------------------------------------------------------------------


def _share(n, total):
    return round(n / total, 4) if total else 0.0


def _domain_summary(domain, items, articles, reg):
    total = len(articles)
    housing = domain == "insight"
    views_in_domain = [v for v in reg.views if (v.domain == "housing") == housing]
    views = []
    for v in views_in_domain:
        prim = [a for a in articles if v.id in a.primary_views]
        sec = [a for a in articles if v.id in a.secondary_views]
        regions = {r: sum(1 for a in prim if a.region == r) for r in REGIONS}
        views.append({"view_id": v.id, "label": v.label, "primary_articles": len(prim), "share": _share(len(prim), total),
                      "secondary_articles": len(sec), "regions": regions, "thin": len(prim) < MIN_VIEW_ARTICLES})
    region_counts = {r: sum(1 for a in articles if a.region == r) for r in REGIONS}
    tag_counts = {t: sum(1 for a in articles if t in a.tags) for t in reg.tag_ids()}
    unconfirmed = [a for a in articles if not set(a.primary_views) & set(a.text_matches)]
    candidates = [a for a in articles if not a.text_matches]
    return {
        "domain": domain,
        "dedup": {
            "items_in": len(items), "unique_articles": total, "merged_items": len(items) - total,
            "within_file_duplicates": sum(a.within_file_duplicates for a in articles),
            "cross_file_merges": sum(1 for a in articles if len(a.files) > 1),
            "shared_url_extractions": sum(1 for a in articles if len({(e.category, e.title) for e in a.extractions}) > 1),
            "title_variants": sum(1 for a in articles if len({article_keys.key_text(t) for t in a.titles}) > 1),
            "key_kinds": {k: sum(1 for a in articles if a.key_kind == k) for k in ("url", "fallback", "item")},
        },
        "views": views,
        "multi_primary_articles": sum(1 for a in articles if len(a.primary_views) > 1),
        "multi_classified_articles": sum(1 for a in articles if a.secondary_views),
        "regions": {"counts": region_counts, "shares": {r: _share(n, total) for r, n in region_counts.items()},
                    "by_basis": {b: sum(1 for a in articles if a.region_basis == b) for b in ("declared", "detected", "declared_conflict", "none")}},
        "tags": {t: {"articles": n, "share": _share(n, total)} for t, n in tag_counts.items()},
        "quality": {
            "insufficient_sample": total < MIN_SAMPLE, "thin_views": [v["view_id"] for v in views if v["thin"]],
            "label_basis_articles": sum(1 for a in articles if not a.period_reliable),
            "undated_articles": sum(1 for a in articles if a.published is None),
            "date_uncertain_articles": sum(1 for a in articles if a.date_issues),
            "missing_url_articles": sum(1 for a in articles if a.url is None),
            "primary_unconfirmed": len(unconfirmed),
            "unclassified_candidates": len(candidates),
            "unclassified_candidate_keys": [a.article_key for a in candidates][:CANDIDATE_LIST_LIMIT],
            "unknown_region_articles": region_counts["unknown"],
        },
    }


def _cross(summ_by_domain, reg):
    rows = []
    for t in reg.tag_ids():
        a, b = summ_by_domain["insight"]["tags"][t], summ_by_domain["lifestyle"]["tags"][t]
        kind = ("shared" if a["articles"] and b["articles"] else "insight_only" if a["articles"] else "lifestyle_only" if b["articles"] else "unused")
        rows.append({"tag": t, "insight": a, "lifestyle": b, "class": kind, "share_diff": round(a["share"] - b["share"], 4)})
    return {"tags": rows, **{k: [r["tag"] for r in rows if r["class"] == k] for k in ("shared", "insight_only", "lifestyle_only", "unused")}}


def aggregate(items, *, month=None, week_label=None, include_legacy_monthly=False, registry=None) -> Aggregation:
    """Item → 도메인별 고유 기사와 집계 요약. 입력 순서와 무관하게 같은 결과를 낸다."""
    reg = registry or view_registry.get_registry()
    chosen, excluded = select_items(items, month=month, week_label=week_label, include_legacy_monthly=include_legacy_monthly)
    articles, domains = [], {}
    for domain in report_items.DOMAINS:
        arts = build_articles(chosen, domain, reg)
        articles.extend(arts)
        domains[domain] = _domain_summary(domain, [i for i in chosen if i.domain == domain], arts, reg)
    global_keys = {key_for_item(i)[0] for i in chosen}
    keys_by_domain = {d: {a.article_key for a in articles if a.domain == d} for d in report_items.DOMAINS}
    summary = {
        "schema_version": SCHEMA_VERSION,
        "domains": domains,
        "overall": {"items_in": len(chosen), "unique_articles_all_domains": len(global_keys),
                    "sum_of_domain_unique_articles": sum(len(k) for k in keys_by_domain.values()),
                    "cross_domain_articles": len(keys_by_domain["insight"] & keys_by_domain["lifestyle"]),
                    "note": "뷰별 건수는 복수 분류로 중복될 수 있다. 전체 고유 기사 수와 구분해서 읽는다."},
        "cross": _cross(domains, reg),
        "excluded": excluded,
        "weeks": sorted({w for a in articles for w in a.weeks}),
    }
    scope = {"month": month, "week_label": week_label, "include_legacy_monthly": include_legacy_monthly}
    return Aggregation(scope, tuple(articles), summary)
