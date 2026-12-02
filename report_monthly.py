"""P7-5: 월간 보고서 데이터 생성 (주거 / 라이프스타일 / 교차 3종). 순수 함수 — 파일을 쓰지 않는다(저장·렌더링은 P7-6).

월간 보고서는 **원본 Item을 직접 집계**한다(주간 보고서 결과를 합산하지 않는다). 같은 기사가 여러 주에 나와도 고유 기사 하나로 센다.
P7-1~P7-4의 모듈(`report_items`, `report_aggregate`, `report_scoring`)과 `report_weekly`의 순수 보조 함수만 재사용하고, 규칙은 바꾸지 않는다.

기간 규칙
- 대상 월 = 일요일이 그 달에 속하는 주들(`attribution_month`). `as_of`는 대상 월의 마지막 날로 고정한다.
- 비교 대상 = **직전 달력 월**만(연말·연초 포함). 데이터가 없으면 다른 월로 대신하지 않고 `insufficient`다.
- `basis="label"` 기사는 월간 건수에는 들어가지만 증감·최신성·이슈 분석에서 빠지고 따로 표시한다(`period_reliable`).
- 구형 월간 파일의 항목은 `include_legacy_monthly=True`일 때만 들어오며, 이미 읽은 주간 데이터에서 파생된 것은 버린다(중복 집계 방지).
- 완결성: 그 달의 일요일마다 한 주가 있어야 `complete`이다. 없는 주는 `missing_weeks`에 일요일 날짜로 기록한다.

해석 규칙: 건수·비중·점수는 관측된 보도량에서 파생한 규칙 기반 지표다. 시장 수요나 사업성의 근거가 아니다. 표본이 부족하면 건수만 보여 주고
해석(교차 문장 포함)은 `insufficient`다.
"""

from __future__ import annotations

import calendar
import hashlib
import re
from datetime import date, timedelta
from pathlib import Path

import report_aggregate as ra
import report_items
import report_scoring as rs
import report_store
import report_weekly as rw
import view_registry

SCHEMA_VERSION = 1
RULES_VERSION = "p7-5.1"
DOMAINS = report_items.DOMAINS
KINDS = ("insight", "lifestyle", "cross")
TOP_ARTICLES = rw.TOP_ARTICLES
TOP_KEYWORDS = rw.TOP_KEYWORDS
VIEW_KEYWORDS = rw.VIEW_KEYWORDS
REP_PER_VIEW = rw.REP_PER_VIEW
MIN_TAG_EVIDENCE = rs.MIN_TERM_ARTICLES  # 교차 문장은 양쪽 모두 이 건수 이상일 때만
_MONTH_RE = re.compile(r"^(\d{4})-(0[1-9]|1[0-2])$")
_NOTES = ("건수·비중·점수는 관측된 보도량에서 파생한 규칙 기반 지표이며 시장 수요나 사업 성공 가능성을 의미하지 않는다.",
          "월간 건수는 원본 Item을 직접 집계한 고유 기사 기준이며 주간 보고서 결과의 합이 아니다. 뷰별 건수는 복수 분류로 중복될 수 있다.",
          "표본이 작으면 증감·교차 해석을 하지 않고 insufficient로 표시한다.",
          "basis=label 기사는 월간 건수에는 포함하되 증감·최신성·이슈 분석에서 제외한다.",
          "점수는 같은 도메인 안에서만 비교한다.")


def _check_month(month):
    m = _MONTH_RE.match(month) if type(month) is str else None
    if not m:
        raise ValueError("invalid month")
    return int(m.group(1)), int(m.group(2))


def month_bounds(month):
    """(첫날, 마지막 날). `as_of`는 마지막 날이다."""
    y, m = _check_month(month)
    return date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])


def previous_month(month) -> str:
    """직전 달력 월(연초면 전년 12월)."""
    y, m = _check_month(month)
    return f"{y - 1:04d}-12" if m == 1 else f"{y:04d}-{m - 1:02d}"


def monthly_report_path(base_dir, month, kind) -> Path:
    """저장 경로 규칙(파일은 만들지 않는다): `<base>/analytics/monthly/<YYYY-MM>_report_<insight|lifestyle|cross>.json`.
    규칙의 원천은 `report_store.monthly_paths`이며 이 함수는 그대로 따른다(실제 저장 위치와 항상 같다).
    (P7-5의 초기 규칙 `<base>/<YYYY-MM>_report_<kind>.json`은 폐기했다. 이 함수의 결과로 저장한 파일은 아직 없다.)"""
    _check_month(month)
    if kind not in KINDS:
        raise ValueError("invalid kind")
    try:
        return report_store.monthly_paths(base_dir, month)[kind]
    except report_store.StoreError:
        raise ValueError("invalid month") from None


def _sundays(month):
    first, last = month_bounds(month)
    d = first + timedelta(days=(7 - first.isoweekday()) % 7)
    out = []
    while d <= last:
        out.append(d)
        d += timedelta(days=7)
    return out


def _weeks_info(kept, month):
    weeks = {}
    for i in kept:
        w = i.week
        if w.label is None:
            continue
        weeks.setdefault((w.label, w.start, w.end), w)
    rows = [{"label": w.label, "start": rw._iso(w.start), "end": rw._iso(w.end), "sunday": rw._iso(w.sunday), "basis": w.basis,
             "issues": list(w.issues), "approved_exception": w.approved_exception, "legacy_reason": w.legacy_reason}
            for (_, _, _), w in sorted(weeks.items(), key=lambda kv: (kv[0][1] or date.min, kv[0][0]))]
    present = {w.sunday for w in weeks.values() if w.sunday}
    expected = _sundays(month)
    missing = [d for d in expected if d not in present]
    return rows, {"status": "complete" if not missing else "incomplete", "expected_weeks": len(expected), "weeks_present": len(rows),
                  "missing_weeks": [rw._iso(d) for d in missing]}


def _tag_changes(tag_ids, prev_rel, cur_rel):
    out = []
    for t in tag_ids:
        cp = sum(1 for a in prev_rel if t in a.tags)
        cc = sum(1 for a in cur_rel if t in a.tags)
        status, reasons, delta = rw._change_status(cp, cc, len(prev_rel), len(cur_rel))
        out.append({"tag": t, "previous_articles": cp, "current_articles": cc,
                    "previous_share": round(cp / len(prev_rel), 4) if prev_rel else 0.0,
                    "current_share": round(cc / len(cur_rel), 4) if cur_rel else 0.0, "delta": delta, "status": status, "reasons": reasons})
    return out


def _domain_report(domain, month, bounds, agg, arts, prev_arts, prev_info, vocab, top_n, generated_on, weeks_rows, completeness, notes):
    summary = agg.summary["domains"][domain]
    as_of = bounds[1]
    rel = [a for a in arts if a.period_reliable]
    prev_rel = [a for a in prev_arts if a.period_reliable]
    total = len(arts)
    if prev_info["found"]:
        kc = rs.keyword_changes(prev_arts, arts, vocab)
        kc["status"] = "ok" if kc["samples"]["sample_ok"] else "insufficient"
        vchanges = rw._view_changes([v["view_id"] for v in summary["views"]], prev_rel, rel)
        cmp_status, reason = kc["status"], (None if kc["status"] == "ok" else "sample_below_min")
    else:
        kc = {"status": "insufficient", "reason": "previous_calendar_month_missing",
              "samples": {"previous": 0, "current": len(rel), "sample_ok": False, "excluded_unreliable_previous": 0,
                          "excluded_unreliable_current": len(arts) - len(rel)}, "rules": {}, "terms": []}
        vchanges, cmp_status, reason = [], "insufficient", "previous_calendar_month_missing"
    cl = rs.cluster_issues(rel, prev_rel if prev_info["found"] else ())
    scored = rs.score_articles(arts, cl, as_of)
    score_of = {r["article_key"]: r for r in scored}
    by_key = {a.article_key: a for a in arts}
    reps = rs.representatives(arts, scored, REP_PER_VIEW)

    def row(k):
        r = rw._article_row(by_key[k], score_of[k])
        r["weeks"] = list(by_key[k].weeks)
        return r

    views = []
    for v in summary["views"]:
        in_view = [a for a in arts if v["view_id"] in a.primary_views]
        views.append({**v, "top_keywords": rw._top_terms(rw._term_counts(in_view, vocab), vocab, len(in_view), VIEW_KEYWORDS),
                      "representatives": [row(k) for k in reps.get(v["view_id"], [])]})
    clusters = []
    for c in rw._cluster_rows(cl, by_key):
        wk = sorted({w for k in c["article_keys"] if k in by_key for w in by_key[k].weeks})
        clusters.append({**c, "weeks": wk, "week_count": len(wk)})
    tags_sorted = sorted(summary["tags"].items(), key=lambda kv: (-kv[1]["articles"], kv[0]))
    missing_views = [v["view_id"] for v in summary["views"] if v["primary_articles"] == 0]
    q = summary["quality"]
    warnings = []
    for flag, code in ((q["insufficient_sample"], "insufficient_sample"), (not prev_info["found"], "no_previous_month"),
                       (q["label_basis_articles"], "label_basis_present"), (q["undated_articles"], "undated_articles"),
                       (q["missing_url_articles"], "missing_url_articles"), (q["thin_views"], "thin_views"), (missing_views, "missing_views"),
                       (completeness["status"] == "incomplete", "missing_weeks")):
        if flag:
            warnings.append(code)
    by_week = {}
    for a in arts:
        for w in a.weeks:
            by_week[w] = by_week.get(w, 0) + 1
    counts = rw._term_counts(arts, vocab)
    return {
        "schema_version": SCHEMA_VERSION, "report_type": "monthly", "rules_version": RULES_VERSION, "domain": domain,
        "status": "ok" if total else "empty", "generated_on": generated_on,
        "month": {"label": month, "start": rw._iso(bounds[0]), "end": rw._iso(bounds[1]), "weeks": weeks_rows},
        "as_of": rw._iso(as_of), "previous_month": prev_info, "comparison": {"status": cmp_status, "reason": reason},
        "counts": {**summary["dedup"], "label_basis_articles": q["label_basis_articles"], "period_reliable_articles": len(rel),
                   "multi_classified_articles": summary["multi_classified_articles"], "multi_primary_articles": summary["multi_primary_articles"],
                   "repeated_across_weeks": sum(1 for a in arts if len(a.weeks) > 1), "by_week": dict(sorted(by_week.items()))},
        "completeness": {**completeness, "missing_views": missing_views},
        "views": views, "view_changes": vchanges,
        "keywords": {"top": rw._top_terms(counts, vocab, total, TOP_KEYWORDS), "changes": kc, "review_candidates": rs.review_candidates(arts, vocab)},
        "tags": {"counts": [{"tag": t, **v} for t, v in tags_sorted], "top": [t for t, v in tags_sorted if v["articles"]][:5]},
        "regions": summary["regions"],
        "issues": {"rules": cl["rules"], "clusters": clusters, "excluded_label_basis_articles": len(arts) - len(rel)},
        "top_articles": [row(r["article_key"]) for r in scored[:top_n]],
        "quality": {**q, "warnings": warnings},
        "label_basis": {"articles": q["label_basis_articles"], "excluded_from": ["keyword_changes", "view_changes", "issue_clusters", "recency_score"]},
        "notes": list(_NOTES) + notes, "score_note": rs.SCORE_NOTE,
    }


def _interpret(cross, share_min=rs.CHANGE_MIN_DELTA):
    """교차 해석 문장(고정 템플릿). 표본이 부족하면 문장을 만들지 않는다. 모든 문장에 근거 건수·비중을 붙인다."""
    if cross["status"] != "ok":
        return {"status": "insufficient", "reason": cross["reason"], "statements": []}
    out = []
    for r in cross["tags"]:
        a, b = r["insight"], r["lifestyle"]
        ev = {"insight_articles": a["articles"], "lifestyle_articles": b["articles"], "insight_share": a["share"], "lifestyle_share": b["share"]}
        if r["class"] == "unused":
            continue
        if r["class"] == "shared":
            if min(a["articles"], b["articles"]) < MIN_TAG_EVIDENCE:
                out.append({"code": "tag_evidence_below_min", "tag": r["tag"], "status": "insufficient", "evidence": ev,
                            "text": f"공통 태그 '{r['tag']}'는 한쪽 근거가 {MIN_TAG_EVIDENCE}건 미만이라 해석하지 않는다."})
                continue
            delta = round(a["share"] - b["share"], 4)
            code = ("shared_higher_in_insight" if delta >= float(share_min) else "shared_higher_in_lifestyle" if delta <= -float(share_min) else "shared_balanced")
            out.append({"code": code, "tag": r["tag"], "status": "ok", "evidence": {**ev, "share_diff": delta},
                        "text": f"공통 태그 '{r['tag']}'는 주거 {a['articles']}건({a['share']:.0%}), 라이프스타일 {b['articles']}건({b['share']:.0%})으로 관측됨(보도량이며 수요가 아님)."})
        else:
            side, n = ("insight", a["articles"]) if r["class"] == "insight_only" else ("lifestyle", b["articles"])
            if n < MIN_TAG_EVIDENCE:
                out.append({"code": "tag_evidence_below_min", "tag": r["tag"], "status": "insufficient", "evidence": ev,
                            "text": f"독립 태그 '{r['tag']}'는 근거가 {MIN_TAG_EVIDENCE}건 미만이라 해석하지 않는다."})
            else:
                out.append({"code": f"independent_{side}", "tag": r["tag"], "status": "ok", "evidence": ev,
                            "text": f"태그 '{r['tag']}'는 {'주거' if side == 'insight' else '라이프스타일'} 쪽에서만 {n}건 관측됨(보도량이며 수요가 아님)."})
    out.sort(key=lambda s: (s["status"] != "ok", s["code"], s["tag"]))
    return {"status": "ok", "reason": None, "statements": out}


def build_monthly_reports(items, month, *, generated_on=None, top_articles=TOP_ARTICLES, include_legacy_monthly=False, registry=None, common=None) -> dict:
    """한 달의 주거·라이프스타일·교차 보고서 데이터. 반환: {"insight", "lifestyle", "cross", "month", "status", ...}. 같은 입력이면 항상 같은 결과다."""
    reg = registry or view_registry.get_registry()
    bounds = month_bounds(month)
    gen = generated_on.isoformat() if isinstance(generated_on, date) else generated_on
    items = tuple(items)
    kept, excluded = ra.select_items(items, month=month, include_legacy_monthly=include_legacy_monthly)
    prev_label = previous_month(month)
    prev_kept, _ = ra.select_items(items, month=prev_label, include_legacy_monthly=include_legacy_monthly)
    if not kept:
        base = {"schema_version": SCHEMA_VERSION, "report_type": "monthly", "rules_version": RULES_VERSION, "status": "no_data", "month": {"label": month},
                "generated_on": gen, "notes": list(_NOTES)}
        return {"insight": {**base, "domain": "insight"}, "lifestyle": {**base, "domain": "lifestyle"},
                "cross": {**base, "report_type": "monthly_cross", "domain": "cross", "interpretation": {"status": "insufficient", "reason": "no_data", "statements": []}},
                "month": {"label": month}, "status": "no_data"}
    agg = ra.aggregate(items, month=month, include_legacy_monthly=include_legacy_monthly, registry=reg)
    prev_agg = ra.aggregate(items, month=prev_label, include_legacy_monthly=include_legacy_monthly, registry=reg) if prev_kept else None
    common = rs.load_common_keywords(registry=reg) if common is None else common
    vocabs = {d: rs.build_vocabulary(d, common, reg) for d in DOMAINS}
    cur = {d: tuple(a for a in agg.articles if a.domain == d) for d in DOMAINS}
    prev = {d: (tuple(a for a in prev_agg.articles if a.domain == d) if prev_agg else ()) for d in DOMAINS}
    weeks_rows, completeness = _weeks_info(kept, month)
    pstart, pend = month_bounds(prev_label)
    prev_found = bool(prev_kept)
    digest = hashlib.sha256(chr(0).join(sorted(i.content_sha256 + i.ref for i in kept)).encode("utf-8")).hexdigest()
    reports = {}
    prev_infos = {}
    for d in DOMAINS:
        prev_infos[d] = {"month": prev_label, "start": rw._iso(pstart), "end": rw._iso(pend), "found": prev_found, "unique_articles": len(prev[d]),
                         "status": "ok" if prev_found else "insufficient", "reason": None if prev_found else "previous_calendar_month_missing"}
        reports[d] = _domain_report(d, month, bounds, agg, cur[d], prev[d], prev_infos[d], vocabs[d], top_articles, gen, weeks_rows, completeness, [])
        reports[d]["inputs"] = {"items": sum(1 for i in kept if i.domain == d), "files": sorted({i.source_file for i in kept if i.domain == d}),
                                "inputs_digest": digest, "include_legacy_monthly": include_legacy_monthly, "excluded": excluded}
    base = rw._cross_trends(agg, vocabs, cur)
    if prev_found:
        tag_changes = {d: {"status": "ok" if len([a for a in prev[d] if a.period_reliable]) >= rs.MIN_SAMPLE and len([a for a in cur[d] if a.period_reliable]) >= rs.MIN_SAMPLE else "insufficient",
                           "tags": _tag_changes(reg.tag_ids(), [a for a in prev[d] if a.period_reliable], [a for a in cur[d] if a.period_reliable])} for d in DOMAINS}
    else:
        tag_changes = {d: {"status": "insufficient", "reason": "previous_calendar_month_missing", "tags": []} for d in DOMAINS}
    cross = {"schema_version": SCHEMA_VERSION, "report_type": "monthly_cross", "rules_version": RULES_VERSION, "domain": "cross", "generated_on": gen,
             "status": base["status"], "reason": base["reason"], "month": {"label": month, "start": rw._iso(bounds[0]), "end": rw._iso(bounds[1])},
             "as_of": rw._iso(bounds[1]), "previous_month": {"month": prev_label, "found": prev_found},
             "unique_articles": base["unique_articles"], "min_sample": base["min_sample"], "overall": agg.summary["overall"],
             "tags": base["tags"], "shared": base["shared"], "insight_only": base["insight_only"], "lifestyle_only": base["lifestyle_only"], "unused": base["unused"],
             "common_keywords": base["common_keywords"], "tag_changes": tag_changes, "interpretation": _interpret(base),
             "label_basis": {d: reports[d]["quality"]["label_basis_articles"] for d in DOMAINS},
             "completeness": completeness, "notes": list(_NOTES), "inputs": {"inputs_digest": digest}}
    return {"insight": reports["insight"], "lifestyle": reports["lifestyle"], "cross": cross, "status": "ok", "month": reports["insight"]["month"],
            "files": {k: f"{month}_report_{k}.json" for k in KINDS}}
