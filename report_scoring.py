"""P7-3: 규칙 기반 분석 — 공통 키워드, 키워드 증감, 이슈 클러스터, 기사 중요도 점수 (순수 함수, AI·형태소 분석기 없음).

읽는 법(중요)
- 여기서 나오는 모든 숫자는 **관찰된 보도 건수에서 파생한 규칙 기반 지표**다. 시장 수요, 사업 성공 가능성, 실제 영향력을 뜻하지 않는다.
  출처 구성과 수집 방식(카테고리당 건수가 정해져 있음)에 크게 좌우되며, 표본이 작으면 `insufficient`로 두고 해석하지 않는다.
- 점수는 같은 도메인 안에서 대표 기사를 고르는 정렬 기준일 뿐이다. 주거와 라이프스타일 점수를 서로 비교하지 않는다.
- 사전(View Registry 키워드 + `ops/common_keywords.json`)에 없는 표현은 확정하지 않고 `review_candidates`로만 기록한다.
"""

from __future__ import annotations

import functools
import hashlib
import re
from dataclasses import dataclass
from datetime import date
from fractions import Fraction
from pathlib import Path

import article_keys
import strict_json
import view_registry

ROOT = Path(__file__).resolve().parent
COMMON_KEYWORDS_PATH = ROOT / "ops" / "common_keywords.json"
SCHEMA_VERSION = 1

MIN_SAMPLE = 5  # 비교하는 각 기간의 표본(신뢰 가능한 기사 수) 최소값
MIN_TERM_ARTICLES = 3  # 두 기간 중 한 쪽이라도 이 수 이상 기사에 나와야 판정
CHANGE_MIN_DELTA = Fraction(1, 10)  # 비중 차이가 이 이상이면 up/down (10%p)
CLUSTER_DAYS = 14
CLUSTER_JACCARD = Fraction(1, 2)
CLUSTER_MIN_SHARED_TOKENS = 2
CANDIDATE_MIN_ARTICLES = 3
CANDIDATE_LIMIT = 30

SCOPES = ("insight", "lifestyle", "common")
_ID_RE = re.compile(r"^[a-z][a-z0-9_]{1,39}$")
_TOP = frozenset({"schema_version", "terms"})
_TERM = frozenset({"id", "label", "scope", "forms", "tags"})

# 점수 구성요소 상한(합계 100). 구성요소·가중치·감점·상한은 결과의 `components`/`penalties`/`cap`에 그대로 나온다.
WEIGHTS = {"source_diversity": 20, "recency": 15, "evidence": 15, "breadth": 10, "cluster": 15, "specificity": 25}
PENALTIES = {"date_uncertain": 5, "url_not_http": 5, "unclassified_candidate": 3, "region_conflict": 3}
NO_URL_CAP = 60
SCORE_NOTE = ("점수는 규칙 기반 대표 기사 정렬 지표이며 보도량·시장 수요·사업 성공 가능성을 의미하지 않는다. "
              "같은 도메인 안에서만 비교한다. 신뢰할 수 있는 날짜가 없으면 최신성 점수는 0이다(상한 85).")


class KeywordConfigError(ValueError):
    pass


# ---------------------------------------------------------------------------
# A. 공통 키워드 사전
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CommonTerm:
    id: str
    label: str
    scope: str
    forms: tuple
    tags: tuple


def _norm(text: str) -> str:
    return view_registry._norm(text)


def parse_common_keywords(data, registry=None) -> tuple:
    """`ops/common_keywords.json` 검증: 정확한 키, 유일한 id, 어떤 형태(form)도 두 용어에 중복 소속되지 않음, 태그는 P6 공통 태그."""
    reg = registry or view_registry.get_registry()
    if type(data) is not dict or set(data) != _TOP or data["schema_version"] != SCHEMA_VERSION or type(data["schema_version"]) is not int:
        raise KeywordConfigError("schema_invalid")
    rows = data["terms"]
    if type(rows) is not list or not 1 <= len(rows) <= 300:
        raise KeywordConfigError("schema_invalid")
    seen_ids, seen_forms, out = set(), {}, []
    tag_ids = set(reg.tag_ids())
    for r in rows:
        if type(r) is not dict or set(r) != _TERM:
            raise KeywordConfigError("schema_invalid")
        tid, label, scope, forms, tags = r["id"], r["label"], r["scope"], r["forms"], r["tags"]
        if type(tid) is not str or not _ID_RE.match(tid) or tid in seen_ids:
            raise KeywordConfigError("term_id_invalid")
        if type(label) is not str or not label.strip() or len(label) > 40 or scope not in SCOPES:
            raise KeywordConfigError("schema_invalid")
        if type(forms) is not list or not 1 <= len(forms) <= 20:
            raise KeywordConfigError("forms_invalid")
        for f in forms:
            if type(f) is not str or not 2 <= len(f) <= 40 or f != f.strip():
                raise KeywordConfigError("forms_invalid")
            if _norm(f) in seen_forms:
                raise KeywordConfigError("form_duplicate")  # 같은 표현이 두 용어에 속하면 동의어 관리가 모호해진다
            seen_forms[_norm(f)] = tid
        if type(tags) is not list or len(set(tags)) != len(tags) or any(type(t) is not str or t not in tag_ids for t in tags):
            raise KeywordConfigError("tag_unknown")
        seen_ids.add(tid)
        out.append(CommonTerm(tid, label, scope, tuple(forms), tuple(tags)))
    return tuple(out)


def load_common_keywords(path=None, registry=None) -> tuple:
    path = Path(path or COMMON_KEYWORDS_PATH)
    try:
        data = strict_json.load_path(path)
    except (strict_json.StrictJsonError, OSError):
        raise KeywordConfigError("file_invalid") from None
    return parse_common_keywords(data, registry)


@dataclass(frozen=True)
class Vocabulary:
    domain: str
    terms: tuple  # ((term_id, label, origin, forms), ...)
    entries: tuple  # ((form_norm, term_id), ...) 긴 표현 먼저
    excludes: tuple  # 모든 뷰의 제외 어구(정규화)
    known_tokens: frozenset


def build_vocabulary(domain, common=None, registry=None) -> Vocabulary:
    """도메인의 키워드 사전 = 해당 도메인 뷰의 키워드(강/약) + 공통 키워드(scope가 도메인 또는 common). 같은 표현이면 공통 키워드가 우선한다."""
    reg = registry or view_registry.get_registry()
    common = load_common_keywords(registry=reg) if common is None else common
    housing = domain == "insight"
    terms, entries, taken = [], [], {}
    for c in common:
        if c.scope in (domain, "common"):
            terms.append((c.id, c.label, "common", c.forms))
            for f in c.forms:
                taken[_norm(f)] = c.id
    for v in reg.views:
        if (v.domain == "housing") != housing or not v.active:
            continue
        for kw in v.keywords + v.weak_keywords:
            n = _norm(kw)
            if n in taken:
                continue
            taken[n] = "kw:" + kw
            terms.append(("kw:" + kw, kw, "view:" + v.id, (kw,)))
    entries = sorted(((n, tid) for n, tid in taken.items()), key=lambda e: (-len(e[0]), e[0]))
    excludes = tuple(sorted({_norm(x) for v in reg.views for x in v.exclude}, key=lambda s: (-len(s), s)))
    tokens = frozenset(t for n, _ in entries for t in re.findall(r"[가-힣]{2,}|[a-z][a-z0-9\-]{2,}", n))
    return Vocabulary(domain, tuple(sorted(terms)), tuple(entries), excludes, tokens)


@functools.lru_cache(maxsize=4096)
def _pattern(form: str):
    p = re.escape(form)
    if re.match(r"^[\x20-\x7e]+$", form):  # 영문은 단어 경계(짧은 토큰의 부분 일치 방지)
        p = r"(?<![a-z0-9])" + p + r"(?![a-z0-9])"
    return re.compile(p)


def terms_in_text(text, vocab: Vocabulary) -> frozenset:
    """텍스트에 나온 사전 용어 id 집합. 제외 어구를 먼저 지우고, 긴 표현부터 겹치지 않게 찾는다."""
    if type(text) is not str or not text:
        return frozenset()
    norm = _norm(text)
    for ex in vocab.excludes:
        norm = norm.replace(ex, " " * len(ex))
    found = set()
    for form, tid in vocab.entries:
        pat = _pattern(form)
        if pat.search(norm):
            found.add(tid)
            norm = pat.sub(lambda m: " " * len(m.group(0)), norm)
    return frozenset(found)


def article_terms(article, vocab: Vocabulary) -> frozenset:
    return terms_in_text(article.text, vocab)


_STOP = frozenset({"있다", "있는", "이번", "대한", "통해", "위해", "이후", "것으로", "한다", "했다", "따르면", "밝혔다", "등을", "등의", "또한", "이다", "있으며", "하며", "하는", "하고", "한편", "최근", "올해", "지난해", "the", "and", "for", "with", "from"})


def review_candidates(articles, vocab: Vocabulary, *, min_articles=CANDIDATE_MIN_ARTICLES, limit=CANDIDATE_LIMIT) -> list:
    """사전에 없는 반복 표현을 검토 후보로만 기록한다(자동 확정·증감 판정에 쓰지 않는다). 조사가 붙은 형태는 별개 토큰으로 센다."""
    df: dict = {}
    for a in articles:
        for tok in set(re.findall(r"[가-힣]{2,}|[a-z][a-z0-9\-]{2,}", _norm(a.text))):
            if tok in _STOP or tok in vocab.known_tokens or any(tok == f for f, _ in vocab.entries):
                continue
            df[tok] = df.get(tok, 0) + 1
    rows = [{"term": t, "articles": n, "status": "review_candidate"} for t, n in df.items() if n >= min_articles]
    rows.sort(key=lambda r: (-r["articles"], r["term"]))
    return rows[:limit]


# ---------------------------------------------------------------------------
# B. 키워드 증감
# ---------------------------------------------------------------------------


def keyword_changes(previous, current, vocab: Vocabulary) -> dict:
    """두 기간의 신뢰 가능한 기사(`period_reliable`)만 비교한다. 원 건수가 아니라 기사 비중 기준이다.

    판정 조건: 두 기간 표본이 각각 `MIN_SAMPLE`건 이상이고, 용어가 나온 기사 수가 한 기간이라도 `MIN_TERM_ARTICLES`건 이상.
    충족하지 못하면 `insufficient`. 충족하면 prev=0 → new, cur=0 → disappeared, 비중 차이가 ±`CHANGE_MIN_DELTA` 이상 → up/down, 그 외 continuing.
    """
    prev_ok = [a for a in previous if a.period_reliable]
    cur_ok = [a for a in current if a.period_reliable]
    n_prev, n_cur = len(prev_ok), len(cur_ok)
    sample_ok = n_prev >= MIN_SAMPLE and n_cur >= MIN_SAMPLE
    count_prev: dict = {}
    count_cur: dict = {}
    for a in prev_ok:
        for t in article_terms(a, vocab):
            count_prev[t] = count_prev.get(t, 0) + 1
    for a in cur_ok:
        for t in article_terms(a, vocab):
            count_cur[t] = count_cur.get(t, 0) + 1
    info = {tid: (label, origin) for tid, label, origin, _ in vocab.terms}
    rows = []
    for tid in sorted(set(count_prev) | set(count_cur)):
        cp, cc = count_prev.get(tid, 0), count_cur.get(tid, 0)
        sp = Fraction(cp, n_prev) if n_prev else Fraction(0)
        sc = Fraction(cc, n_cur) if n_cur else Fraction(0)
        delta = sc - sp
        reasons = []
        if not sample_ok:
            status = "insufficient"
            reasons.append("sample_below_min" if n_prev and n_cur else "no_comparable_period")
        elif max(cp, cc) < MIN_TERM_ARTICLES:
            status, reasons = "insufficient", ["term_articles_below_min"]
        elif cp == 0:
            status, reasons = "new", ["absent_in_previous"]
        elif cc == 0:
            status, reasons = "disappeared", ["absent_in_current"]
        elif delta >= CHANGE_MIN_DELTA:
            status, reasons = "up", ["share_delta_at_least_min"]
        elif delta <= -CHANGE_MIN_DELTA:
            status, reasons = "down", ["share_delta_at_most_minus_min"]
        else:
            status, reasons = "continuing", ["share_delta_within_min"]
        rows.append({"term": tid, "label": info.get(tid, (tid, ""))[0], "origin": info.get(tid, ("", ""))[1], "previous_articles": cp,
                     "current_articles": cc, "previous_share": round(float(sp), 4), "current_share": round(float(sc), 4),
                     "delta": round(float(delta), 4), "status": status, "reasons": reasons})
    rows.sort(key=lambda r: (-abs(r["delta"]), r["term"]))
    return {"samples": {"previous": n_prev, "current": n_cur, "sample_ok": sample_ok,
                        "excluded_unreliable_previous": len(previous) - n_prev, "excluded_unreliable_current": len(current) - n_cur},
            "rules": {"min_sample": MIN_SAMPLE, "min_term_articles": MIN_TERM_ARTICLES, "min_share_delta": float(CHANGE_MIN_DELTA)},
            "terms": rows}


# ---------------------------------------------------------------------------
# C. 이슈 클러스터
# ---------------------------------------------------------------------------

_TOK = re.compile(r"[가-힣]{2,}|[a-z0-9]{3,}")


def _project_keys(article) -> frozenset:
    keys = set()
    for e in article.extractions:
        if e.category == "global_case":
            name = article_keys.key_text(re.sub(r"\([^)]*\)", " ", e.title))
            if len(name) >= 4:
                keys.add(name)
    return frozenset(keys)


def _tokens(article) -> frozenset:
    return frozenset(t for t in _TOK.findall(_norm(" ".join(article.titles))) if t not in _STOP)


def _related(a, b, *, need_dates):
    """(관련 여부, 근거). 프로젝트명이 같으면 날짜 없이도, 제목 유사도는 같은 뷰 + (옵션) 14일 이내 발행일일 때만."""
    if _project_keys(a) & _project_keys(b):
        return True, "project"
    if not set(a.primary_views) & set(b.primary_views):
        return False, ""
    if need_dates:
        if a.published is None or b.published is None or abs((a.published - b.published).days) > CLUSTER_DAYS:
            return False, ""
    ta, tb = _tokens(a), _tokens(b)
    shared = ta & tb
    if len(shared) >= CLUSTER_MIN_SHARED_TOKENS and Fraction(len(shared), len(ta | tb)) >= CLUSTER_JACCARD:
        return True, "title"
    return False, ""


def cluster_issues(articles, previous=()) -> dict:
    """같은 이슈의 반복 보도 클러스터(2건 이상)와 기사별 신규/지속 상태. 입력 순서와 무관하다.

    클러스터: 프로젝트명 동일(날짜 불필요), 또는 같은 뷰 + 제목 토큰 Jaccard ≥ 1/2 + 공유 토큰 ≥ 2 + 신뢰 가능한 발행일이 14일 이내.
    신규/지속: 같은 규칙(날짜 조건 제외)으로 직전 기간 기사와 연결되면 continuing, 아니면 new. 직전 기간 기사가 없으면 no_previous.
    """
    arts = sorted(articles, key=lambda a: a.article_key)
    parent = list(range(len(arts)))
    via: dict = {}

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i in range(len(arts)):
        for j in range(i + 1, len(arts)):
            ok, why = _related(arts[i], arts[j], need_dates=True)
            if ok:
                ri, rj = find(i), find(j)
                if ri != rj:
                    parent[max(ri, rj)] = min(ri, rj)
                via.setdefault(min(i, j), set()).add(why)
                via.setdefault(max(i, j), set()).add(why)
    members: dict = {}
    for i in range(len(arts)):
        members.setdefault(find(i), []).append(i)
    prev_sorted = sorted(previous, key=lambda a: a.article_key)

    def status_of(group):
        if not prev_sorted:
            return "no_previous", []
        hit = sorted({p.article_key for p in prev_sorted for i in group if _related(arts[i], p, need_dates=False)[0]})
        return ("continuing" if hit else "new"), hit[:5]

    clusters, article_cluster, article_status = [], {}, {}
    for root in sorted(members, key=lambda r: arts[members[r][0]].article_key):
        group = members[root]
        status, matched = status_of(group)
        for i in group:
            article_status[arts[i].article_key] = status
        if len(group) < 2:
            continue
        keys = sorted(arts[i].article_key for i in group)
        cid = "cl1:" + hashlib.sha256(chr(0).join(keys).encode("utf-8")).hexdigest()[:16]
        kinds = sorted({w for i in group for w in via.get(i, ())})
        dates = sorted(arts[i].published for i in group if arts[i].published is not None)
        outlets = sorted({o for i in group for o in arts[i].outlets})
        clusters.append({"cluster_id": cid, "size": len(group), "article_keys": keys, "basis": kinds, "outlets": outlets, "outlet_count": len(outlets),
                         "views": sorted({v for i in group for v in arts[i].primary_views}), "first_date": dates[0].isoformat() if dates else None,
                         "last_date": dates[-1].isoformat() if dates else None, "undated_members": sum(1 for i in group if arts[i].published is None),
                         "status": status, "matched_previous": matched})
        for k in keys:
            article_cluster[k] = cid
    return {"rules": {"days": CLUSTER_DAYS, "jaccard_min": float(CLUSTER_JACCARD), "min_shared_tokens": CLUSTER_MIN_SHARED_TOKENS,
                      "project_match_needs_date": False, "title_match_needs_reliable_dates": True},
            "clusters": clusters, "article_cluster": article_cluster, "article_status": article_status}


# ---------------------------------------------------------------------------
# D. 중요도·대표 기사 점수
# ---------------------------------------------------------------------------

_PROJECT_KINDS = ("global_case", "facility", "legacy_monthly_global_case", "legacy_monthly_facility")


def _step(n, table):
    for limit, pts in table:
        if n >= limit:
            return pts
    return 0


def score_article(article, *, cluster=None, as_of=None) -> dict:
    """0~100 규칙 점수와 구성요소·감점·상한·이유. `cluster`는 `cluster_issues` 결과의 클러스터 dict(없으면 단독 기사)."""
    comp, reasons, pen = {}, [], {}
    outlets = set(article.outlets) | set(cluster["outlets"] if cluster else ())
    comp["source_diversity"] = min(WEIGHTS["source_diversity"], 5 * len(outlets))
    reasons.append(f"source_diversity:+{comp['source_diversity']} ({len(outlets)} outlets)")
    rec = 0
    if as_of is not None and article.published is not None:
        days = (as_of - article.published).days
        if days < 0:
            reasons.append("recency:+0 (published after as_of)")
        else:
            rec = 15 if days <= 7 else 10 if days <= 14 else 5 if days <= 30 else 0
            reasons.append(f"recency:+{rec} ({days} days)")
    else:
        reasons.append("recency:+0 (no reliable date)" if article.published is None else "recency:+0 (no as_of)")
    comp["recency"] = rec
    summary_len = max((len(e.summary or "") for e in article.extractions), default=0)
    ev = (5 if article.url else 0) + (3 if any(e.source for e in article.extractions) else 0) + (3 if article.published else 0) + (4 if summary_len else 0)
    comp["evidence"] = ev
    reasons.append(f"evidence:+{ev}")
    nviews = len(set(article.primary_views) | set(article.secondary_views))
    comp["breadth"] = _step(nviews, ((4, 10), (3, 7), (2, 4)))
    reasons.append(f"breadth:+{comp['breadth']} ({nviews} views)")
    size = cluster["size"] if cluster else 1
    comp["cluster"] = _step(size, ((4, 15), (3, 10), (2, 6)))
    reasons.append(f"cluster:+{comp['cluster']} (size {size})")
    ex = article.extractions
    spec = ((7 if any(e.location for e in ex) else 0) + (7 if any(e.developer for e in ex) else 0) + (4 if any(e.highlight for e in ex) else 0)
            + (3 if any(e.facility_type or e.trend_label for e in ex) else 0) + (4 if any(e.schema_kind in _PROJECT_KINDS for e in ex) else 0)
            + (4 if summary_len >= 100 else 2 if summary_len >= 50 else 0))
    comp["specificity"] = min(WEIGHTS["specificity"], spec)
    reasons.append(f"specificity:+{comp['specificity']}")
    if any(c in ("date_unparsed", "date_low_confidence") for c in article.date_issues):
        pen["date_uncertain"] = PENALTIES["date_uncertain"]
    if any("source_url_not_http" in e.issues for e in ex):
        pen["url_not_http"] = PENALTIES["url_not_http"]
    if not article.text_matches:
        pen["unclassified_candidate"] = PENALTIES["unclassified_candidate"]
    if article.region_basis == "declared_conflict":
        pen["region_conflict"] = PENALTIES["region_conflict"]
    for k, v in sorted(pen.items()):
        reasons.append(f"penalty:{k}:-{v}")
    cap = NO_URL_CAP if article.url is None else None
    raw = sum(comp.values()) - sum(pen.values())
    score = max(0, min(raw, cap if cap is not None else 100))
    if cap is not None and raw > cap:
        reasons.append(f"cap:no_url:{cap}")
    return {"article_key": article.article_key, "domain": article.domain, "score": score, "components": comp, "penalties": pen, "cap": cap,
            "reasons": reasons, "note": SCORE_NOTE}


def score_articles(articles, cluster_result=None, as_of=None) -> list:
    """모든 기사를 점수화해 (점수 내림차순, 기사 키 오름차순)으로 돌려준다. 같은 입력이면 항상 같은 결과."""
    by_id = {c["cluster_id"]: c for c in (cluster_result or {}).get("clusters", [])}
    amap = (cluster_result or {}).get("article_cluster", {})
    rows = [score_article(a, cluster=by_id.get(amap.get(a.article_key)), as_of=as_of) for a in articles]
    rows.sort(key=lambda r: (-r["score"], r["article_key"]))
    return rows


def representatives(articles, scored, per_view=3) -> dict:
    """뷰(1차 분류)별 대표 기사 키: 점수 순(동점은 기사 키 순), 최대 `per_view`건. 복수 1차 분류 기사는 각 뷰에 나올 수 있다."""
    score_of = {r["article_key"]: r["score"] for r in scored}
    out: dict = {}
    for a in sorted(articles, key=lambda a: (-score_of.get(a.article_key, 0), a.article_key)):
        for v in a.primary_views:
            lst = out.setdefault(v, [])
            if len(lst) < per_view:
                lst.append(a.article_key)
    return out
