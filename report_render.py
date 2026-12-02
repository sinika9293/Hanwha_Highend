"""P7-6: 보고서 문서(dict)를 Markdown으로 렌더링한다 (순수 함수, 파일·네트워크·AI·환경변수 없음).

입력은 `report_store`가 검증한 문서(주간/월간 도메인 보고서, 교차 보고서)다. 문서 안의 모든 동적 문자열(제목, 출처, 키워드, URL 등)은
`view_output.to_markdown`으로 이스케이프한다 — 기사 제목이 Markdown·HTML·링크로 해석되지 않는다. URL은 클릭되는 링크가 아니라 이스케이프된
텍스트로만 보여 준다. 표 셀과 목록 항목은 한 줄이다.

숫자의 의미: 건수·비중·점수는 관측된 보도량에서 파생한 규칙 기반 지표이며 시장 수요나 사업 성공 가능성의 근거가 아니다(문서의 안내문을 그대로 싣는다).
"""

from __future__ import annotations

import view_output

DOMAIN_TITLE = {"insight": "주거", "lifestyle": "라이프스타일"}
KIND_TITLE = {"weekly": "주간", "monthly": "월간"}
STATUS_TEXT = {"ok": "정상", "empty": "해당 기간 기사 없음", "no_data": "데이터 없음", "insufficient": "표본 부족(해석 보류)"}
MAX_TOP_REASONS = 5
MAX_KEYWORD_ROWS = 15
MAX_CLUSTERS = 20


def md(value) -> str:
    """동적 값을 Markdown 한 줄 텍스트로. None은 '-'."""
    if value is None or value == "":
        return "-"
    return view_output.to_markdown(str(value))


def pct(value) -> str:
    return "-" if value is None else f"{float(value) * 100:.1f}%"


def _h(level: int, text: str) -> str:
    return "#" * max(1, min(level, 6)) + " " + text


def _table(headers, rows) -> list:
    out = ["| " + " | ".join(headers) + " |", "|" + "|".join(["---"] * len(headers)) + "|"]
    for r in rows:
        out.append("| " + " | ".join(md(c) for c in r) + " |")
    return out


def _g(d, *path, default=None):
    for p in path:
        if not isinstance(d, dict) or p not in d:
            return default
        d = d[p]
    return d


def _period(doc):
    if "week" in doc:
        w = doc["week"]
        return w.get("label"), w.get("start"), w.get("end")
    m = doc.get("month", {})
    return m.get("label"), m.get("start"), m.get("end")


_NOTE_TEXT = {"multiple_ranges_in_label": "같은 주차 라벨에 날짜 범위가 둘 이상이라 가장 많은 쪽만 사용했다(제외 {excluded_items}건)."}


def _note_text(note):
    """안내문 한 건을 사람이 읽는 텍스트로. 문자열은 그대로, `{"code": ...}` 형태(JSON에 구조로 남는 노트)는 알려진 코드는 문장으로,
    그 밖의 코드는 `코드 (키=값, ...)`로 보여 준다. 해석할 수 없으면 None."""
    if isinstance(note, str):
        return note
    if isinstance(note, dict) and isinstance(note.get("code"), str):
        simple = {k: v for k, v in note.items() if k != "code" and isinstance(v, (str, int, float, bool))}
        tmpl = _NOTE_TEXT.get(note["code"])
        if tmpl:
            try:
                return tmpl.format(**{**{"excluded_items": "-"}, **simple})
            except (KeyError, IndexError, ValueError):
                pass
        return note["code"] + (" (" + ", ".join(f"{k}={simple[k]}" for k in sorted(simple)) + ")" if simple else "")
    return None


def _notes(doc) -> list:
    texts = [t for t in (_note_text(n) for n in doc.get("notes", [])) if t is not None]
    return [f"> {md(t)}" for t in texts] + ([f"> {md(doc['score_note'])}"] if doc.get("score_note") else [])


def render_domain_markdown(doc, *, level=1) -> str:
    """주거 또는 라이프스타일 보고서 한 건(주간/월간)."""
    kind = KIND_TITLE.get(doc.get("report_type"), "")
    label, start, end = _period(doc)
    lines = [_h(level, f"{DOMAIN_TITLE.get(doc.get('domain'), md(doc.get('domain')))} {kind} 보고서 — {md(label)} ({md(start)} ~ {md(end)})"), ""]
    status = doc.get("status")
    if status in ("no_data",):
        return "\n".join(lines + [f"- 상태: {STATUS_TEXT['no_data']}", ""] + _notes(doc) + [""])
    lines += _notes(doc) + ["", _h(level + 1, "요약"), ""]
    c = doc.get("counts", {})
    comp = doc.get("completeness", {})
    cmp_ = doc.get("comparison", {})
    prev = doc.get("previous_week") or doc.get("previous_month") or {}
    rows = [("상태", STATUS_TEXT.get(status, status)), ("기준일(as_of)", doc.get("as_of")), ("항목 수", c.get("items_in")),
            ("고유 기사 수", c.get("unique_articles")), ("병합된 항목", c.get("merged_items")), ("날짜 기준 분석 가능 기사", c.get("period_reliable_articles")),
            ("라벨 귀속 기사(분석 제외)", c.get("label_basis_articles")), ("복수 분류 기사", c.get("multi_classified_articles")),
            ("완결성", comp.get("status")), ("누락 분류", ", ".join(comp.get("missing_views", [])) or None)]
    if "missing_weeks" in comp:
        rows.append(("누락 주(일요일)", ", ".join(comp.get("missing_weeks", [])) or None))
    rows += [("비교 대상", f"{md(prev.get('start'))} ~ {md(prev.get('end'))}" if prev else None),
             ("비교 결과", STATUS_TEXT.get(cmp_.get("status"), cmp_.get("status"))), ("비교 사유", cmp_.get("reason"))]
    lines += _table(["항목", "값"], rows) + ["", _h(level + 1, "분류별 기사 수와 비중"), ""]
    lines += _table(["분류", "ID", "기사", "비중", "국내", "해외", "미확인", "표본"],
                    [(v.get("label"), v.get("view_id"), v.get("primary_articles"), pct(v.get("share")), _g(v, "regions", "domestic"), _g(v, "regions", "overseas"),
                      _g(v, "regions", "unknown"), "부족" if v.get("thin") else "") for v in doc.get("views", [])])
    lines += ["", "뷰별 건수는 복수 분류로 중복될 수 있으며 고유 기사 수와 다르다.", "", _h(level + 1, "전기간 대비 변화"), ""]
    kc = _g(doc, "keywords", "changes", default={})
    if kc.get("status") == "ok":
        shown = [t for t in kc.get("terms", []) if t.get("status") != "insufficient"][:MAX_KEYWORD_ROWS]
        lines += _table(["키워드", "이전", "현재", "이전 비중", "현재 비중", "변화", "판정"],
                        [(t.get("label"), t.get("previous_articles"), t.get("current_articles"), pct(t.get("previous_share")), pct(t.get("current_share")),
                          f"{float(t.get('delta', 0)) * 100:+.1f}%p", t.get("status")) for t in shown]) if shown else ["- 판정 가능한 키워드 변화 없음"]
    else:
        lines.append(f"- 비교 불가(insufficient): {md(kc.get('reason') or cmp_.get('reason') or 'sample_below_min')}")
    vch = [v for v in doc.get("view_changes", []) if v.get("status") != "insufficient"]
    if vch:
        label_of = {v.get("view_id"): v.get("label") for v in doc.get("views", [])}
        lines += ["", *_table(["분류", "이전", "현재", "변화", "판정"],
                              [(label_of.get(v["view_id"], v["view_id"]), v.get("previous_articles"), v.get("current_articles"), f"{float(v.get('delta', 0)) * 100:+.1f}%p", v.get("status")) for v in vch])]
    lines += ["", _h(level + 1, "주요 키워드와 태그"), ""]
    top = _g(doc, "keywords", "top", default=[])
    lines += _table(["키워드", "기사", "비중"], [(t.get("label"), t.get("articles"), pct(t.get("share"))) for t in top]) if top else ["- 키워드 없음"]
    tags = [t for t in _g(doc, "tags", "counts", default=[]) if t.get("articles")][:8]
    lines += [""] + (_table(["공통 태그", "기사", "비중"], [(t.get("tag"), t.get("articles"), pct(t.get("share"))) for t in tags]) if tags else ["- 태그 없음"])
    cands = _g(doc, "keywords", "review_candidates", default=[])[:10]
    if cands:
        lines += ["", "검토 후보(사전에 없는 반복 표현, 확정 아님): " + ", ".join(md(f"{c.get('term')}({c.get('articles')})") for c in cands)]
    lines += ["", _h(level + 1, "이슈 클러스터"), ""]
    clusters = _g(doc, "issues", "clusters", default=[])[:MAX_CLUSTERS]
    if clusters:
        for cl in clusters:
            lines.append(f"- {md(cl.get('cluster_id'))}: {md(cl.get('size'))}건, 출처 {md(cl.get('outlet_count'))}곳, 상태 {md(cl.get('status'))}"
                         + (f", 주 {md(', '.join(cl['weeks']))}" if cl.get("weeks") else "") + " — " + md(" / ".join(cl.get("titles", [])[:3])))
    else:
        lines.append("- 해당 없음")
    ex = _g(doc, "issues", "excluded_label_basis_articles", default=0)
    if ex:
        lines.append(f"- 라벨 귀속으로 이슈 분석에서 제외된 기사: {md(ex)}건")
    lines += ["", _h(level + 1, "중요도 상위 기사"), ""]
    arts = doc.get("top_articles", [])
    if arts:
        lines += _table(["순위", "점수", "제목", "분류", "출처", "발행일", "URL"],
                        [(i + 1, a.get("score"), (a.get("titles") or [None])[0], ", ".join(a.get("primary_views", [])), ", ".join(a.get("outlets", [])), a.get("published"), a.get("url"))
                         for i, a in enumerate(arts)])
        lines.append("")
        for i, a in enumerate(arts[:MAX_TOP_REASONS]):
            lines.append(f"- {i + 1}위 근거: " + md("; ".join(a.get("reasons", []))))
    else:
        lines.append("- 기사 없음")
    reg = doc.get("regions", {})
    lines += ["", _h(level + 1, "지역별 집계"), ""]
    counts = reg.get("counts", {})
    lines += _table(["국내", "해외", "미확인"], [(counts.get("domestic"), counts.get("overseas"), counts.get("unknown"))])
    q = doc.get("quality", {})
    lines += ["", _h(level + 1, "데이터 품질"), ""]
    lines += _table(["항목", "값"], [("표본 부족", "예" if q.get("insufficient_sample") else "아니오"), ("날짜 미확인 기사", q.get("undated_articles")), ("날짜 형식 불확실", q.get("date_uncertain_articles")),
                                     ("URL 없는 기사", q.get("missing_url_articles")), ("분류 후보(텍스트 미적중)", q.get("unclassified_candidates")), ("원본 분류 미확인", q.get("primary_unconfirmed")),
                                     ("경고", ", ".join(q.get("warnings", [])) or None)])
    return "\n".join(lines) + "\n"


def render_cross_markdown(doc, *, level=1) -> str:
    """교차 트렌드 보고서(주간 또는 월간). 표본이 부족하면 건수만 보여 주고 해석은 없다."""
    kind = KIND_TITLE.get(str(doc.get("report_type", "")).split("_")[0], "")
    label, start, end = _period(doc)
    lines = [_h(level, f"주거·라이프스타일 교차 트렌드 {kind} 보고서 — {md(label)} ({md(start)} ~ {md(end)})"), ""]
    status = doc.get("status")
    if status == "no_data":
        return "\n".join(lines + [f"- 상태: {STATUS_TEXT['no_data']}", ""] + _notes(doc) + [""])
    lines += _notes(doc) + ["", _h(level + 1, "개요"), ""]
    lines += _table(["항목", "값"], [("상태", STATUS_TEXT.get(status, status)), ("사유", doc.get("reason")), ("주거 고유 기사", _g(doc, "unique_articles", "insight")),
                                     ("라이프스타일 고유 기사", _g(doc, "unique_articles", "lifestyle")), ("최소 표본", doc.get("min_sample"))])
    if status != "ok":
        lines += ["", "표본이 부족해 건수만 표시하며 공통·독립 해석은 하지 않는다(insufficient)."]
    lines += ["", _h(level + 1, "공통 태그"), ""]
    lines += _table(["태그", "주거 기사", "주거 비중", "라이프스타일 기사", "라이프스타일 비중", "구분", "비중 차이"],
                    [(r.get("tag"), _g(r, "insight", "articles"), pct(_g(r, "insight", "share")), _g(r, "lifestyle", "articles"), pct(_g(r, "lifestyle", "share")),
                      r.get("class"), None if "share_diff" not in r else f"{float(r['share_diff']) * 100:+.1f}%p") for r in doc.get("tags", [])])
    lines += ["", _h(level + 1, "공통 키워드 분포"), ""]
    ck = doc.get("common_keywords", [])
    lines += _table(["키워드", "주거 기사", "라이프스타일 기사", "구분"], [(r.get("label"), r.get("insight_articles"), r.get("lifestyle_articles"), r.get("class")) for r in ck]) if ck else ["- 해당 없음"]
    if status == "ok":
        lines += ["", "공통: " + md(", ".join(doc.get("shared", [])) or "-"), "주거 독립: " + md(", ".join(doc.get("insight_only", [])) or "-"),
                  "라이프스타일 독립: " + md(", ".join(doc.get("lifestyle_only", [])) or "-")]
    interp = doc.get("interpretation")
    if interp is not None:
        lines += ["", _h(level + 1, "교차 해석(규칙 기반, 근거 포함)"), ""]
        if interp.get("status") != "ok":
            lines.append(f"- insufficient: {md(interp.get('reason'))}")
        else:
            for s in interp.get("statements", []):
                ev = s.get("evidence", {})
                lines.append(f"- [{md(s.get('code'))}] {md(s.get('text'))} (근거: 주거 {md(ev.get('insight_articles'))}건, 라이프스타일 {md(ev.get('lifestyle_articles'))}건)")
    tc = doc.get("tag_changes")
    if tc:
        lines += ["", _h(level + 1, "전월 대비 태그 변화"), ""]
        for dom in ("insight", "lifestyle"):
            t = tc.get(dom, {})
            rows = [r for r in t.get("tags", []) if r.get("status") not in ("insufficient",)]
            lines.append(f"- {DOMAIN_TITLE[dom]}: {STATUS_TEXT.get(t.get('status'), md(t.get('status')))}" + (f" ({md(t.get('reason'))})" if t.get("reason") else ""))
            for r in rows[:10]:
                lines.append(f"  - {md(r.get('tag'))}: {md(r.get('previous_articles'))} → {md(r.get('current_articles'))} ({md(r.get('status'))})")
    return "\n".join(lines) + "\n"


def _integrated(kind, docs, label, start, end) -> str:
    head = [_h(1, f"MUWA 하이엔드 {KIND_TITLE[kind]} 트렌드 보고서 — {md(label)} ({md(start)} ~ {md(end)})"), "",
            "주거·라이프스타일은 독립적으로 집계하고, 공통 태그로만 교차한다. 모든 숫자는 관측된 보도량에서 파생한 규칙 기반 지표이며 시장 수요가 아니다.", ""]
    parts = [render_domain_markdown(docs["insight"], level=2), render_domain_markdown(docs["lifestyle"], level=2), render_cross_markdown(docs["cross"], level=2)]
    return "\n".join(head) + "\n" + "\n---\n\n".join(parts)


def render_weekly_markdown(docs) -> str:
    """주간 통합 Markdown(주거 → 라이프스타일 → 교차). `docs` = {"insight", "lifestyle", "cross"} 문서."""
    label, start, end = _period(docs["insight"])
    return _integrated("weekly", docs, label, start, end)


def render_monthly_markdown(docs) -> str:
    label, start, end = _period(docs["insight"])
    return _integrated("monthly", docs, label, start, end)
