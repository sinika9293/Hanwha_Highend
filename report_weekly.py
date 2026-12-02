"""P7-4: 주간 보고서 데이터 생성 (주거/라이프스타일 독립 + 공통 태그 교차). 순수 함수 — 파일을 쓰지 않는다(저장·렌더링은 P7-6).

P7-1~P7-3의 모듈을 그대로 쓴다: `report_items`(Item·주차 귀속), `report_aggregate`(고유 기사·집계), `report_scoring`(키워드 증감·이슈·점수).
이 모듈은 규칙을 바꾸지 않고 **조립**만 한다.

기간 규칙
- 대상 주 = 라벨이 가리키는 주의 실제 날짜 범위. `as_of` = 그 주의 일요일(범위 안의 일요일)로 고정한다.
- 비교 대상 = **직전 달력 주**(시작일이 대상 주 시작일보다 정확히 7일 앞선 주)만. 없으면 다른 주로 대신하지 않고 `insufficient`다.
- `basis="label"`(실제 날짜를 읽지 못해 라벨로 귀속)인 기사는 주간 건수에는 들어가지만 `period_reliable=False`라서 증감·이슈 분석에서 빠지고 따로 표시한다.

숫자의 의미: 모든 건수·비중·점수는 관측된 보도량에서 파생한 규칙 기반 지표이며 시장 수요나 사업성의 근거가 아니다.
"""

from __future__ import annotations

import hashlib
import re
from datetime import date, timedelta
from pathlib import Path

import report_aggregate as ra
import report_items
import report_scoring as rs
import report_store
import view_registry

SCHEMA_VERSION = 1
RULES_VERSION = "p7-4.1"
TOP_ARTICLES = 10
TOP_KEYWORDS = 10
VIEW_KEYWORDS = 3
REP_PER_VIEW = 3
DOMAINS = report_items.DOMAINS
_LABEL_RE = re.compile(r"^\d{4}-\d{2}-W\d+$")
_NOTES = ("건수·비중·점수는 관측된 보도량에서 파생한 규칙 기반 지표이며 시장 수요나 사업 성공 가능성을 의미하지 않는다.",
          "표본이 작으면 증감·교차 해석을 하지 않고 insufficient로 표시한다.",
          "basis=label 기사는 주간 건수에는 포함하되 증감·최신성·이슈 분석에서 제외한다.",
          "점수는 같은 도메인 안에서만 비교한다.")


def weekly_report_path(base_dir, week_label, domain) -> Path:
    """저장 경로 규칙(파일은 만들지 않는다): `<base>/analytics/weekly/<주차 라벨>.<insight|lifestyle|cross>.json`.
    규칙의 원천은 `report_store.weekly_paths`이며 이 함수는 그대로 따른다(실제 저장 위치와 항상 같다). 라벨·종류를 검증한다."""
    if domain not in (*DOMAINS, "cross"):
        raise ValueError("invalid week label or domain")
    try:
        return report_store.weekly_paths(base_dir, week_label)[domain]
    except report_store.StoreError:
        raise ValueError("invalid week label or domain") from None


def _iso(d):
    return d.isoformat() if isinstance(d, date) else None


def _select_week(items, week_label):
    """라벨에 해당하는 주간 시계열 Item. 같은 라벨에 날짜 범위가 둘 이상이면 가장 많은 쪽(동수면 빠른 시작일)만 쓰고 기록한다."""
    cand = [i for i in items if i.series_eligible and not i.schema_kind.startswith("legacy_monthly_") and i.week.label == week_label]
    if not cand:
        return (), None, []
    counts: dict = {}
    for i in cand:
        counts[(i.week.start, i.week.end)] = counts.get((i.week.start, i.week.end), 0) + 1
    chosen = sorted(counts, key=lambda k: (-counts[k], k))[0]
    kept = tuple(i for i in cand if (i.week.start, i.week.end) == chosen)
    notes = []
    if len(counts) > 1:
        notes.append({"code": "multiple_ranges_in_label", "excluded_items": len(cand) - len(kept)})
    return kept, min(kept, key=lambda i: i.ref).week, notes


def _previous_week_items(items, start):
    prev_start = start - timedelta(days=7)
    return tuple(i for i in items if i.series_eligible and not i.schema_kind.startswith("legacy_monthly_") and i.week.start == prev_start), prev_start


def _change_status(cp, cc, n_prev, n_cur):
    """`report_scoring.keyword_changes`와 같은 판정 규칙(표본·건수·±비중 차이)을 뷰 비중에 적용한다."""
    from fractions import Fraction

    if n_prev < rs.MIN_SAMPLE or n_cur < rs.MIN_SAMPLE:
        return "insufficient", ["sample_below_min"], 0.0
    sp, sc = Fraction(cp, n_prev), Fraction(cc, n_cur)
    delta = sc - sp
    if max(cp, cc) < rs.MIN_TERM_ARTICLES:
        return "insufficient", ["term_articles_below_min"], round(float(delta), 4)
    if cp == 0:
        return "new", ["absent_in_previous"], round(float(delta), 4)
    if cc == 0:
        return "disappeared", ["absent_in_current"], round(float(delta), 4)
    if delta >= rs.CHANGE_MIN_DELTA:
        return "up", ["share_delta_at_least_min"], round(float(delta), 4)
    if delta <= -rs.CHANGE_MIN_DELTA:
        return "down", ["share_delta_at_most_minus_min"], round(float(delta), 4)
    return "continuing", ["share_delta_within_min"], round(float(delta), 4)


def _view_changes(view_ids, prev_rel, cur_rel):
    out = []
    for vid in view_ids:
        cp = sum(1 for a in prev_rel if vid in a.primary_views)
        cc = sum(1 for a in cur_rel if vid in a.primary_views)
        status, reasons, delta = _change_status(cp, cc, len(prev_rel), len(cur_rel))
        out.append({"view_id": vid, "previous_articles": cp, "current_articles": cc,
                    "previous_share": round(cp / len(prev_rel), 4) if prev_rel else 0.0,
                    "current_share": round(cc / len(cur_rel), 4) if cur_rel else 0.0, "delta": delta, "status": status, "reasons": reasons})
    return out


def _term_counts(articles, vocab):
    counts: dict = {}
    for a in articles:
        for t in rs.article_terms(a, vocab):
            counts[t] = counts.get(t, 0) + 1
    return counts


def _label_of(vocab):
    return {tid: (label, origin) for tid, label, origin, _ in vocab.terms}


def _top_terms(counts, vocab, total, limit):
    info = _label_of(vocab)
    rows = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]
    return [{"term": t, "label": info.get(t, (t, ""))[0], "origin": info.get(t, ("", ""))[1], "articles": n,
             "share": round(n / total, 4) if total else 0.0} for t, n in rows]


def _article_row(a, scored):
    return {"article_key": a.article_key, "url": a.url, "titles": list(a.titles[:3]), "primary_views": list(a.primary_views),
            "secondary_views": list(a.secondary_views), "tags": list(a.tags), "region": a.region, "outlets": list(a.outlets),
            "published": _iso(a.published), "period_reliable": a.period_reliable, "item_refs": list(a.item_refs[:10]),
            "score": scored["score"], "components": scored["components"], "penalties": scored["penalties"], "cap": scored["cap"],
            "reasons": scored["reasons"]}


def _cluster_rows(cluster_result, by_key):
    rows = []
    for c in cluster_result["clusters"]:
        rows.append({**c, "titles": [by_key[k].titles[0] for k in c["article_keys"][:5] if k in by_key]})
    return rows


def _domain_report(domain, week, agg, arts, prev_arts, prev_info, vocab, reg, top_n, generated_on, notes):
    summary = agg.summary["domains"][domain]
    as_of = week.sunday
    rel = [a for a in arts if a.period_reliable]
    prev_rel = [a for a in prev_arts if a.period_reliable]
    total = len(arts)
    # 비교: 직전 달력 주가 있을 때만. 없으면 다른 주로 대신하지 않는다.
    if prev_info["found"]:
        kc = rs.keyword_changes(prev_arts, arts, vocab)
        kc["status"] = "ok" if kc["samples"]["sample_ok"] else "insufficient"
        view_ids = [v["view_id"] for v in summary["views"]]
        vchanges = _view_changes(view_ids, prev_rel, rel)
        cmp_status = kc["status"]
        reason = None if cmp_status == "ok" else "sample_below_min"
    else:
        kc = {"status": "insufficient", "reason": "previous_calendar_week_missing", "samples": {"previous": 0, "current": len(rel), "sample_ok": False,
              "excluded_unreliable_previous": 0, "excluded_unreliable_current": len(arts) - len(rel)}, "rules": {}, "terms": []}
        vchanges = []
        cmp_status, reason = "insufficient", "previous_calendar_week_missing"
    cl = rs.cluster_issues(rel, prev_rel if prev_info["found"] else ())
    scored = rs.score_articles(arts, cl, as_of)
    score_of = {r["article_key"]: r for r in scored}
    by_key = {a.article_key: a for a in arts}
    reps = rs.representatives(arts, scored, REP_PER_VIEW)
    counts = _term_counts(arts, vocab)
    views = []
    for v in summary["views"]:
        in_view = [a for a in arts if v["view_id"] in a.primary_views]
        views.append({**v, "top_keywords": _top_terms(_term_counts(in_view, vocab), vocab, len(in_view), VIEW_KEYWORDS),
                      "representatives": [_article_row(by_key[k], score_of[k]) for k in reps.get(v["view_id"], [])]})
    tags_sorted = sorted(summary["tags"].items(), key=lambda kv: (-kv[1]["articles"], kv[0]))
    missing = [v["view_id"] for v in summary["views"] if v["primary_articles"] == 0]
    q = summary["quality"]
    warnings = []
    if q["insufficient_sample"]:
        warnings.append("insufficient_sample")
    if not prev_info["found"]:
        warnings.append("no_previous_week")
    if q["label_basis_articles"]:
        warnings.append("label_basis_present")
    if q["undated_articles"]:
        warnings.append("undated_articles")
    if q["missing_url_articles"]:
        warnings.append("missing_url_articles")
    if q["thin_views"]:
        warnings.append("thin_views")
    if missing:
        warnings.append("missing_views")
    warnings.extend(sorted(set(week.issues) & {"label_date_conflict", "range_not_monday_to_sunday", "attribution_from_label", "month_differs_from_label"}))
    return {
        "schema_version": SCHEMA_VERSION, "report_type": "weekly", "rules_version": RULES_VERSION, "domain": domain, "status": "ok" if total else "empty",
        "generated_on": generated_on,
        "week": {"label": week.label, "start": _iso(week.start), "end": _iso(week.end), "sunday": _iso(week.sunday), "attribution_month": week.attribution_month,
                 "basis": week.basis, "issues": list(week.issues), "approved_exception": week.approved_exception, "legacy_reason": week.legacy_reason,
                 "label_start": _iso(week.label_start), "label_end": _iso(week.label_end)},
        "as_of": _iso(as_of),
        "previous_week": prev_info,
        "comparison": {"status": cmp_status, "reason": reason},
        "counts": {**summary["dedup"], "label_basis_articles": q["label_basis_articles"], "period_reliable_articles": len(rel),
                   "multi_classified_articles": summary["multi_classified_articles"], "multi_primary_articles": summary["multi_primary_articles"]},
        "completeness": {"status": "complete" if not missing else "incomplete", "missing_views": missing},
        "views": views, "view_changes": vchanges,
        "keywords": {"top": _top_terms(counts, vocab, total, TOP_KEYWORDS), "changes": kc,
                     "review_candidates": rs.review_candidates(arts, vocab)},
        "tags": {"counts": [{"tag": t, **v} for t, v in tags_sorted], "top": [t for t, v in tags_sorted if v["articles"]][:5]},
        "regions": summary["regions"],
        "issues": {"rules": cl["rules"], "clusters": _cluster_rows(cl, by_key), "excluded_label_basis_articles": len(arts) - len(rel)},
        "top_articles": [_article_row(by_key[r["article_key"]], r) for r in scored[:top_n]],
        "quality": {**q, "warnings": warnings},
        "label_basis": {"articles": q["label_basis_articles"], "excluded_from": ["keyword_changes", "view_changes", "issue_clusters", "recency_score"]},
        "notes": list(_NOTES) + notes,
        "score_note": rs.SCORE_NOTE,
    }


def _cross_trends(agg, vocabs, articles_by_domain):
    s = agg.summary
    n = {d: s["domains"][d]["dedup"]["unique_articles"] for d in DOMAINS}
    sufficient = all(n[d] >= rs.MIN_SAMPLE for d in DOMAINS)
    rows = [{"tag": r["tag"], "insight": r["insight"], "lifestyle": r["lifestyle"]} for r in s["cross"]["tags"]]
    # 공통 키워드(scope=common) 교차
    cc = {d: _term_counts(articles_by_domain[d], vocabs[d]) for d in DOMAINS}
    info = {d: {tid: (lab, org) for tid, lab, org, _ in vocabs[d].terms} for d in DOMAINS}
    terms = sorted({t for d in DOMAINS for t, (_, org) in info[d].items() if org == "common"})
    kw_rows = []
    for t in terms:
        a, b = (cc["insight"].get(t, 0) if t in info["insight"] else None), (cc["lifestyle"].get(t, 0) if t in info["lifestyle"] else None)
        if (a or 0) + (b or 0) == 0:
            continue
        kw_rows.append({"term": t, "label": (info["insight"].get(t) or info["lifestyle"].get(t))[0], "insight_articles": a, "lifestyle_articles": b})
    out = {"status": "ok" if sufficient else "insufficient",
           "reason": None if sufficient else "domain_sample_below_min", "unique_articles": n, "min_sample": rs.MIN_SAMPLE,
           "tags": rows, "common_keywords": kw_rows}
    if sufficient:
        for k in ("shared", "insight_only", "lifestyle_only", "unused"):
            out[k] = s["cross"][k]
        for row, src in zip(out["tags"], s["cross"]["tags"]):
            row["class"], row["share_diff"] = src["class"], src["share_diff"]
        for r in kw_rows:
            r["class"] = "shared" if (r["insight_articles"] or 0) > 0 and (r["lifestyle_articles"] or 0) > 0 else \
                "insight_only" if (r["insight_articles"] or 0) > 0 else "lifestyle_only"
    else:  # 근거가 부족하면 건수만 보여 주고 공통·독립 해석은 하지 않는다
        for k in ("shared", "insight_only", "lifestyle_only", "unused"):
            out[k] = []
    return out


def build_weekly_reports(items, week_label, *, generated_on=None, top_articles=TOP_ARTICLES, registry=None, common=None) -> dict:
    """한 주의 주거·라이프스타일 보고서 데이터를 만든다. 반환: {"insight": {...}, "lifestyle": {...}, "cross_trends": {...}, "week": {...}}.

    같은 입력이면 항상 같은 결과다(시계·무작위·파일 쓰기 없음). `generated_on`은 호출자가 넘기는 날짜 문자열(없으면 None)이다.
    """
    reg = registry or view_registry.get_registry()
    if type(week_label) is not str or not _LABEL_RE.match(week_label):
        raise ValueError("invalid week label")
    gen = generated_on.isoformat() if isinstance(generated_on, date) else generated_on
    kept, week, notes = _select_week(tuple(items), week_label)
    if week is None:
        empty = {"schema_version": SCHEMA_VERSION, "report_type": "weekly", "rules_version": RULES_VERSION, "status": "no_data", "week": {"label": week_label},
                 "generated_on": gen, "notes": list(_NOTES)}
        return {"insight": {**empty, "domain": "insight"}, "lifestyle": {**empty, "domain": "lifestyle"},
                "cross_trends": {"status": "insufficient", "reason": "no_data"}, "week": {"label": week_label}, "status": "no_data"}
    prev_items, prev_start = _previous_week_items(tuple(items), week.start)
    agg = ra.aggregate(kept, registry=reg)
    prev_agg = ra.aggregate(prev_items, registry=reg) if prev_items else None
    common = rs.load_common_keywords(registry=reg) if common is None else common
    vocabs = {d: rs.build_vocabulary(d, common, reg) for d in DOMAINS}
    cur = {d: tuple(a for a in agg.articles if a.domain == d) for d in DOMAINS}
    prev = {d: (tuple(a for a in prev_agg.articles if a.domain == d) if prev_agg else ()) for d in DOMAINS}
    reports = {}
    for d in DOMAINS:
        prev_info = {"start": _iso(prev_start), "end": _iso(prev_start + timedelta(days=6)), "found": bool(prev_items),
                     "labels": sorted({i.week.label for i in prev_items if i.week.label}), "unique_articles": len(prev[d]),
                     "status": "ok" if prev_items else "insufficient", "reason": None if prev_items else "previous_calendar_week_missing"}
        reports[d] = _domain_report(d, week, agg, cur[d], prev[d], prev_info, vocabs[d], reg, top_articles, gen, list(notes))
    cross = _cross_trends(agg, vocabs, cur)
    digest = hashlib.sha256(chr(0).join(sorted(i.content_sha256 + i.ref for i in kept)).encode("utf-8")).hexdigest()
    for d in DOMAINS:
        reports[d]["cross_trends"] = cross
        reports[d]["inputs"] = {"items": sum(1 for i in kept if i.domain == d), "files": sorted({i.source_file for i in kept if i.domain == d}),
                                "inputs_digest": digest}
    return {"insight": reports["insight"], "lifestyle": reports["lifestyle"], "cross_trends": cross, "status": "ok",
            "week": reports["insight"]["week"], "overall": agg.summary["overall"], "excluded": agg.summary["excluded"]}
