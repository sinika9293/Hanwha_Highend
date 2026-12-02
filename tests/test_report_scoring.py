"""P7-3 report_scoring 테스트: 공통 키워드, 키워드 증감 임계값, 이슈 클러스터, 점수. 합성 Article로 경계를 정확히 검사한다(네트워크·AI 없음)."""

import ast
import copy
import json
import random
import unittest
from datetime import date, timedelta
from pathlib import Path

import report_aggregate as ra
import report_items as ri
import report_scoring as rs
import view_registry as vr
from tests.test_safe_fetch import FetchCase

ROOT = Path(__file__).resolve().parent.parent
RAW = json.loads((ROOT / "ops" / "common_keywords.json").read_text(encoding="utf-8"))
D = date


def E(**kw):
    base = dict(ref="f#0", category="trend", title="t", schema_kind="article", bucket="domestic", group=None, summary=None, source=None,
                facility_type=None, trend_label=None, location=None, developer=None, highlight=None, declared_region="domestic",
                published=None, date_status="missing", basis="range", issues=())
    base.update(kw)
    return ra.Extraction(**base)


def A(key, text=None, **kw):
    base = dict(article_key=key, domain="insight", key_kind="url", url=f"https://x.example.com/{key}", primary_views=("trend",),
                text_matches=("trend",), secondary_views=(), cross_domain_views=(), tags=(), region="domestic", region_basis="declared",
                outlets=("S1",), titles=(text or key,), extractions=(E(title=text or key),), item_refs=(f"{key}#0",), weeks=("2026-09-W3",),
                months=("2026-09",), published=None, period_reliable=True, date_issues=(), merged_items=0, within_file_duplicates=0,
                files=("f",), text=text or key)
    base.update(kw)
    return ra.Article(**base)


CUSTOM = (rs.CommonTerm("zz_alpha", "알파", "common", ("알파키워드", "alphaword"), ()), rs.CommonTerm("zz_beta", "베타", "insight", ("베타키워드",), ()),
          rs.CommonTerm("zz_life", "라이프", "lifestyle", ("라이프키워드",), ()))


def voc(domain="insight", common=CUSTOM):
    return rs.build_vocabulary(domain, common)


def with_term(prefix, n_with, n_total, term="알파키워드", **kw):
    return [A(f"{prefix}{i}", f"{term} 기사 {prefix}{i}" if i < n_with else f"무관한 기사 {prefix}{i}", **kw) for i in range(n_total)]


class TestCommonKeywords(unittest.TestCase):
    def bad(self, mutator):
        data = copy.deepcopy(RAW)
        mutator(data)
        with self.assertRaises(rs.KeywordConfigError):
            rs.parse_common_keywords(data)

    def test_shipped_file_is_valid_and_separate_from_common_tags(self):
        terms = rs.load_common_keywords()
        self.assertGreaterEqual(len(terms), 15)
        self.assertEqual({t.scope for t in terms}, {"common", "insight", "lifestyle"})
        raw = (ROOT / "ops" / "view_registry.json").read_text(encoding="utf-8")
        self.assertNotIn('"terms"', raw)  # 공통 태그(P6)와 공통 키워드는 별도 파일
        forms = [f.casefold() for t in terms for f in t.forms]
        self.assertEqual(len(forms), len(set(forms)))
        self.assertNotIn("qwen", json.dumps(RAW).lower())

    def test_validation(self):
        self.bad(lambda d: d.update(extra=1))
        self.bad(lambda d: d.update(schema_version=2))
        self.bad(lambda d: d["terms"][0].update(scope="both"))
        self.bad(lambda d: d["terms"][1].update(id=d["terms"][0]["id"]))
        self.bad(lambda d: d["terms"][0].update(id="Bad-Id"))
        self.bad(lambda d: d["terms"][1]["forms"].append(d["terms"][0]["forms"][0]))  # 같은 표현이 두 용어에 속함
        self.bad(lambda d: d["terms"][1]["forms"].append(d["terms"][0]["forms"][0].upper() + " "))
        self.bad(lambda d: d["terms"][0].update(forms=[]))
        self.bad(lambda d: d["terms"][0].update(forms=["a"]))
        self.bad(lambda d: d["terms"][0].update(tags=["nope"]))
        self.bad(lambda d: d["terms"][0].pop("tags"))
        self.bad(lambda d: d.update(terms=[]))
        for x in (None, [], "x"):
            with self.assertRaises(rs.KeywordConfigError):
                rs.parse_common_keywords(x)

    def test_load_failure_is_a_config_error(self):
        with self.assertRaises(rs.KeywordConfigError):
            rs.load_common_keywords(ROOT / "ops" / "missing.json")

    def test_vocabulary_scopes_and_priority(self):
        ins, life = voc("insight"), voc("lifestyle")
        ids_ins = {t[0] for t in ins.terms}
        ids_life = {t[0] for t in life.terms}
        self.assertIn("zz_alpha", ids_ins | ids_life)
        self.assertIn("zz_beta", ids_ins)
        self.assertNotIn("zz_beta", ids_life)
        self.assertIn("zz_life", ids_life)
        self.assertNotIn("zz_life", ids_ins)
        self.assertFalse(any(t.startswith("kw:") and t[3:] in ("커뮤니티 시설",) for t in ids_life))
        real = rs.build_vocabulary("insight")
        self.assertIn("wellness", {t[0] for t in real.terms})  # 공통 용어가 같은 표현의 뷰 키워드보다 우선
        self.assertNotIn("kw:wellness", {t[0] for t in real.terms})
        self.assertIn("kw:커뮤니티 시설", {t[0] for t in real.terms})
        self.assertNotIn("kw:웰니스", {t[0] for t in rs.build_vocabulary("lifestyle").terms})

    def test_matching_rules(self):
        v = rs.build_vocabulary("insight")
        self.assertEqual(rs.terms_in_text("", v), frozenset())
        self.assertEqual(rs.terms_in_text(None, v), frozenset())
        self.assertIn("hotel_style", rs.terms_in_text("호텔식 서비스 도입", v))
        self.assertIn("hotel_style", rs.terms_in_text("Hotel-Style concierge", v))
        self.assertNotIn("private_bespoke", rs.terms_in_text("privately owned", v))  # 영문 단어 경계
        lv = rs.build_vocabulary("lifestyle")
        self.assertNotIn("kw:시계", rs.terms_in_text("시계열 분석", lv))  # 제외 어구
        self.assertIn("kw:시계", rs.terms_in_text("명품 시계 경매", lv))

    def test_review_candidates_are_not_confirmed_terms(self):
        arts = [A(f"c{i}", f"도입 신조어프로젝트 확산 알파키워드 {i}번") for i in range(4)]
        cands = rs.review_candidates(arts, voc())
        terms = {c["term"] for c in cands}
        self.assertIn("신조어프로젝트", terms)
        self.assertNotIn("알파키워드", terms)  # 사전에 있는 표현은 후보가 아니다
        self.assertTrue(all(c["status"] == "review_candidate" for c in cands))
        self.assertEqual(rs.review_candidates(arts[:2], voc()), [])  # 3건 미만은 후보도 아니다
        prev, cur = with_term("p", 0, 5), [A(f"q{i}", f"신조어프로젝트 알파키워드 {i}") for i in range(5)]
        kc = rs.keyword_changes(prev, cur, voc())
        self.assertNotIn("신조어프로젝트", {r["term"] for r in kc["terms"]})  # 후보는 증감 판정에 들어가지 않는다


def status(prev, cur, term="zz_alpha"):
    kc = rs.keyword_changes(prev, cur, voc())
    return next((r for r in kc["terms"] if r["term"] == term), None), kc


class TestKeywordChanges(unittest.TestCase):
    def test_sample_thresholds(self):
        r, kc = status(with_term("p", 3, 5), with_term("c", 3, 5))
        self.assertEqual((kc["samples"]["sample_ok"], r["status"]), (True, "continuing"))
        r, kc = status(with_term("p", 3, 4), with_term("c", 3, 5))
        self.assertEqual((kc["samples"]["sample_ok"], r["status"], r["reasons"]), (False, "insufficient", ["sample_below_min"]))
        r, kc = status(with_term("p", 3, 5), with_term("c", 3, 4))
        self.assertEqual(r["status"], "insufficient")
        r, kc = status([], with_term("c", 3, 6))
        self.assertEqual((r["status"], r["reasons"]), ("insufficient", ["no_comparable_period"]))

    def test_term_article_threshold(self):
        self.assertEqual(status(with_term("p", 0, 5), with_term("c", 3, 5))[0]["status"], "new")
        self.assertEqual(status(with_term("p", 0, 5), with_term("c", 2, 5))[0]["status"], "insufficient")
        self.assertEqual(status(with_term("p", 3, 5), with_term("c", 0, 5))[0]["status"], "disappeared")
        self.assertEqual(status(with_term("p", 2, 5), with_term("c", 0, 5))[0]["status"], "insufficient")
        self.assertEqual(status(with_term("p", 2, 5), with_term("c", 2, 5))[0]["status"], "insufficient")  # 한 쪽도 3건 미만
        self.assertEqual(status(with_term("p", 2, 5), with_term("c", 3, 5))[0]["reasons"], ["share_delta_at_least_min"])  # 한 쪽이 3건이면 판정

    def test_share_delta_boundary_is_exact(self):
        up = status(with_term("p", 3, 10), with_term("c", 4, 10))[0]  # 0.3 → 0.4 : 정확히 +0.10
        self.assertEqual((up["status"], up["delta"]), ("up", 0.1))
        self.assertEqual(status(with_term("p", 4, 10), with_term("c", 3, 10))[0]["status"], "down")  # 정확히 -0.10
        self.assertEqual(status(with_term("p", 4, 10), with_term("c", 4, 10))[0]["status"], "continuing")
        self.assertEqual(status(with_term("p", 4, 11), with_term("c", 5, 11))[0]["status"], "continuing")  # +0.0909 < 0.10
        self.assertEqual(status(with_term("p", 3, 5), with_term("c", 5, 10))[0]["status"], "down")  # 0.6 → 0.5 : 표본 크기가 달라도 비중으로 비교
        self.assertEqual(status(with_term("p", 3, 5), with_term("c", 6, 10))[0]["status"], "continuing")

    def test_share_not_count_drives_the_result(self):
        r = status(with_term("p", 4, 10), with_term("c", 8, 20))[0]  # 건수는 2배지만 비중은 같다
        self.assertEqual((r["previous_share"], r["current_share"], r["status"]), (0.4, 0.4, "continuing"))

    def test_unreliable_period_articles_are_excluded(self):
        prev = with_term("p", 3, 5) + with_term("pl", 5, 5, period_reliable=False)
        cur = with_term("c", 3, 5) + with_term("cl", 0, 5, period_reliable=False)
        r, kc = status(prev, cur)
        self.assertEqual((kc["samples"]["previous"], kc["samples"]["current"]), (5, 5))
        self.assertEqual((kc["samples"]["excluded_unreliable_previous"], kc["samples"]["excluded_unreliable_current"]), (5, 5))
        self.assertEqual((r["previous_articles"], r["current_articles"], r["status"]), (3, 3, "continuing"))
        r, kc = status(with_term("pl", 5, 5, period_reliable=False), with_term("c", 3, 5))
        self.assertEqual((kc["samples"]["sample_ok"], r["status"]), (False, "insufficient"))

    def test_result_records_evidence_and_is_deterministic(self):
        prev, cur = with_term("p", 3, 6), with_term("c", 5, 6)
        r, kc = status(prev, cur)
        self.assertEqual((r["previous_articles"], r["current_articles"], kc["samples"]["previous"], kc["samples"]["current"]), (3, 5, 6, 6))
        self.assertEqual(kc["rules"], {"min_sample": 5, "min_term_articles": 3, "min_share_delta": 0.1})
        self.assertEqual(kc, rs.keyword_changes(list(reversed(prev)), list(reversed(cur)), voc()))
        self.assertEqual([x["term"] for x in kc["terms"]], sorted([x["term"] for x in kc["terms"]], key=lambda t: (-abs(next(y["delta"] for y in kc["terms"] if y["term"] == t)), t)))

    def test_domain_vocabulary_limits_terms(self):
        arts = [A(f"x{i}", "알파키워드 라이프키워드 베타키워드") for i in range(6)]
        kc = rs.keyword_changes(arts, arts, voc("insight"))
        self.assertEqual({r["term"] for r in kc["terms"]}, {"zz_alpha", "zz_beta"})


class TestClusters(unittest.TestCase):
    def gc(self, key, project, **kw):
        return A(key, project, primary_views=("global_case",), text_matches=("global_case",), extractions=(E(category="global_case", title=project, schema_kind="global_case"),), **kw)

    def ta(self, key, title, day=None, view="trend", outlets=("S1",)):
        pub = D(2026, 9, 1) + timedelta(days=day) if day is not None else None
        return A(key, title, primary_views=(view,), outlets=outlets, published=pub)

    def test_project_name_clusters_without_dates_and_ignores_parentheses(self):
        r = rs.cluster_issues([self.gc("a", "아크메르 동탄 (ACMER)", outlets=("A",)), self.gc("b", "아크메르 동탄", outlets=("B",)), self.gc("c", "다른 프로젝트 이름")])
        (c,) = r["clusters"]
        self.assertEqual((c["size"], c["basis"], c["outlet_count"], c["undated_members"]), (2, ["project"], 2, 2))
        self.assertEqual(set(r["article_cluster"]), {"a", "b"})
        self.assertNotIn("c", r["article_cluster"])

    def test_title_similarity_needs_dates_within_14_days(self):
        t1, t2 = "강남 하이엔드 단지 커뮤니티 시설 공개", "강남 하이엔드 단지 커뮤니티 시설 확대"
        self.assertEqual(len(rs.cluster_issues([self.ta("a", t1, 0), self.ta("b", t2, 14)])["clusters"]), 1)
        self.assertEqual(rs.cluster_issues([self.ta("a", t1, 0), self.ta("b", t2, 15)])["clusters"], [])
        self.assertEqual(rs.cluster_issues([self.ta("a", t1, 0), self.ta("b", t2, None)])["clusters"], [])  # 날짜 불확실 → 기간 기반 제외
        self.assertEqual(rs.cluster_issues([self.ta("a", t1, None), self.ta("b", t2, None)])["clusters"], [])

    def test_similarity_thresholds_and_views(self):
        base = "강남 하이엔드 단지 커뮤니티 시설"
        self.assertEqual(len(rs.cluster_issues([self.ta("a", base, 0), self.ta("b", base + " 하나", 1)])["clusters"]), 1)  # jaccard 5/6
        self.assertEqual(rs.cluster_issues([self.ta("a", "강남 단지 시설 공개 소식 하나둘", 0), self.ta("b", "강남 단지 전혀 다른 내용 이야기", 1)])["clusters"], [])
        self.assertEqual(len(rs.cluster_issues([self.ta("a", "강남 하이엔드", 0), self.ta("b", "강남 하이엔드", 1)])["clusters"]), 1)  # 공유 토큰 2개, Jaccard 1
        self.assertEqual(rs.cluster_issues([self.ta("a", "강남 하이엔드", 0), self.ta("b", "강남 서초구", 1)])["clusters"], [])  # 공유 토큰 1개뿐
        self.assertEqual(rs.cluster_issues([self.ta("a", base, 0, view="trend"), self.ta("b", base, 1, view="wellness")])["clusters"], [])  # 뷰가 다르면 묶지 않는다

    def test_exact_jaccard_boundary(self):
        # 토큰 4개 중 2개 공유(합집합 6) = 1/3 < 1/2 → 안 묶임, 3/6 = 1/2 → 묶임
        self.assertEqual(rs.cluster_issues([self.ta("a", "가나 다라 마바 사아", 0), self.ta("b", "가나 다라 자차 카타", 1)])["clusters"], [])
        self.assertEqual(len(rs.cluster_issues([self.ta("a", "가나 다라 마바 사아", 0), self.ta("b", "가나 다라 마바 자차", 1)])["clusters"]), 1)
        self.assertEqual(len(rs.cluster_issues([self.ta("a", "가나 다라 마바", 0), self.ta("b", "가나 다라 사아", 1)])["clusters"]), 1)  # 정확히 2/4 = 1/2는 묶는다
        self.assertEqual(rs.cluster_issues([self.ta("a", "가나 다라", 0), self.ta("b", "가나", 1)])["clusters"], [])  # 비율 1/2여도 공유 토큰이 1개면 묶지 않는다

    def test_transitive_clusters_and_repeat_sources(self):
        a, b, c = (self.ta("a", "가나 다라 마바 사아", 0, outlets=("X",)), self.ta("b", "가나 다라 마바 자차", 5, outlets=("Y",)),
                   self.ta("c", "다라 마바 자차 카타", 10, outlets=("X", "Z")))
        (cl,) = rs.cluster_issues([a, b, c])["clusters"]
        self.assertEqual((cl["size"], cl["outlets"], cl["outlet_count"], cl["first_date"], cl["last_date"]), (3, ["X", "Y", "Z"], 3, "2026-09-01", "2026-09-11"))

    def test_new_vs_continuing_vs_no_previous(self):
        cur = [self.gc("a", "프로젝트 가나다라"), self.gc("b", "프로젝트 가나다라"), self.gc("n1", "완전 새 프로젝트")]
        prev = [self.gc("p", "프로젝트 가나다라")]
        r = rs.cluster_issues(cur, prev)
        self.assertEqual([c["status"] for c in r["clusters"]], ["continuing"])
        self.assertEqual(r["clusters"][0]["matched_previous"], ["p"])
        self.assertEqual(r["article_status"], {"a": "continuing", "b": "continuing", "n1": "new"})
        self.assertEqual(set(rs.cluster_issues(cur)["article_status"].values()), {"no_previous"})
        self.assertEqual(rs.cluster_issues(cur, [self.gc("q", "전혀 무관한 사업")])["clusters"][0]["status"], "new")

    def test_previous_match_does_not_need_dates(self):
        t = "강남 하이엔드 단지 커뮤니티 시설 공개"
        r = rs.cluster_issues([self.ta("a", t, 20), self.ta("b", t, 21)], [self.ta("p", t, None)])
        self.assertEqual(r["clusters"][0]["status"], "continuing")

    def test_order_independent_and_reproducible(self):
        arts = [self.gc("a", "프로젝트 가나다라", outlets=("A",)), self.gc("b", "프로젝트 가나다라", outlets=("B",)), self.ta("c", "가나 다라 마바 사아", 0), self.ta("d", "가나 다라 마바 자차", 3)]
        base = rs.cluster_issues(arts, [])
        for seed in range(5):
            shuffled = list(arts)
            random.Random(seed).shuffle(shuffled)
            self.assertEqual(rs.cluster_issues(shuffled, []), base)
        self.assertTrue(all(c["cluster_id"].startswith("cl1:") for c in base["clusters"]))
        self.assertEqual(base["rules"]["days"], 14)

    def test_empty_inputs(self):
        self.assertEqual(rs.cluster_issues([])["clusters"], [])
        self.assertEqual(rs.cluster_issues([self.gc("a", "프로젝트 하나뿐")])["article_status"], {"a": "no_previous"})


NOW = D(2026, 9, 27)


def full_article(**kw):
    ex = (E(source="매체A", location="청담", developer="시행사", highlight="핵심", facility_type="서비스", schema_kind="global_case", summary="요" * 120,
            published=NOW),)
    base = dict(extractions=ex, outlets=("A", "B", "C", "D"), published=NOW, secondary_views=("amenity", "facility", "global_case"), url="https://x.example.com/f")
    base.update(kw)
    return A("full", "풀 기사", **base)


def full_cluster(size=4):
    return {"cluster_id": "cl1:x", "size": size, "outlets": ["A", "B", "C", "D"]}


class TestScoring(unittest.TestCase):
    def sc(self, a, cluster=None, as_of=NOW):
        return rs.score_article(a, cluster=cluster, as_of=as_of)

    def test_maximum_is_exactly_100_and_weights_sum_to_100(self):
        self.assertEqual(sum(rs.WEIGHTS.values()), 100)
        r = self.sc(full_article(), full_cluster())
        self.assertEqual((r["score"], r["components"], r["penalties"], r["cap"]), (100, {"source_diversity": 20, "recency": 15, "evidence": 15, "breadth": 10, "cluster": 15, "specificity": 25}, {}, None))
        for k, v in r["components"].items():
            self.assertLessEqual(v, rs.WEIGHTS[k])

    def test_components_are_capped(self):
        a = full_article(outlets=tuple("ABCDEFGH"))
        self.assertEqual(self.sc(a, full_cluster(9))["components"]["source_diversity"], 20)
        self.assertEqual(self.sc(a, full_cluster(9))["components"]["cluster"], 15)
        ex = (E(location="a", developer="b", highlight="c", facility_type="d", schema_kind="facility", summary="요" * 200),)
        self.assertEqual(self.sc(A("s", extractions=ex))["components"]["specificity"], 25)  # 7+7+4+3+4+4=29 → 상한 25

    def test_recency_only_with_reliable_date_and_boundaries(self):
        for days, pts in ((0, 15), (7, 15), (8, 10), (14, 10), (15, 5), (30, 5), (31, 0)):
            a = A("r", published=NOW - timedelta(days=days))
            self.assertEqual(self.sc(a)["components"]["recency"], pts, days)
        self.assertEqual(self.sc(A("r", published=NOW + timedelta(days=1)))["components"]["recency"], 0)  # 기준일 이후
        none = self.sc(A("r", published=None))
        self.assertEqual(none["components"]["recency"], 0)
        self.assertIn("recency:+0 (no reliable date)", none["reasons"])
        self.assertEqual(self.sc(A("r", published=NOW), as_of=None)["components"]["recency"], 0)

    def test_undated_article_cannot_exceed_85(self):
        self.assertEqual(self.sc(full_article(published=None, extractions=(E(source="매체A", location="청담", developer="시행사", highlight="핵심",
                                                                            facility_type="서비스", schema_kind="global_case", summary="요" * 120),)), full_cluster())["score"], 85 - 3)

    def test_label_basis_article_gets_no_recency_since_published_is_none(self):
        ag_item = A("lb", period_reliable=False, published=None)
        self.assertEqual(self.sc(ag_item)["components"]["recency"], 0)

    def test_breadth_and_cluster_steps(self):
        for views, pts in (((), 0), (("a",), 4), (("a", "b"), 7), (("a", "b", "c"), 10)):
            a = A("b", primary_views=("trend",), secondary_views=views)
            self.assertEqual(self.sc(a)["components"]["breadth"], pts)
        for size, pts in ((1, 0), (2, 6), (3, 10), (4, 15), (10, 15)):
            self.assertEqual(self.sc(A("c"), {"cluster_id": "x", "size": size, "outlets": []})["components"]["cluster"], pts)

    def test_penalties_and_clamp(self):
        a = A("p", text_matches=(), region_basis="declared_conflict", date_issues=("date_unparsed",),
              extractions=(E(issues=("source_url_not_http",)),))
        r = self.sc(a)
        self.assertEqual(r["penalties"], {"date_uncertain": 5, "region_conflict": 3, "unclassified_candidate": 3, "url_not_http": 5})
        self.assertEqual(r["score"], max(0, sum(r["components"].values()) - 16))
        zero = self.sc(A("z", url=None, outlets=(), text_matches=(), extractions=(), date_issues=("date_low_confidence",), region_basis="declared_conflict"))
        self.assertGreaterEqual(zero["score"], 0)

    def test_no_url_cap(self):
        r = self.sc(full_article(url=None), full_cluster())
        self.assertEqual((r["score"], r["cap"]), (60, 60))
        self.assertIn("cap:no_url:60", r["reasons"])
        self.assertIsNone(self.sc(full_article(), full_cluster())["cap"])

    def test_every_score_has_reasons_and_note(self):
        r = self.sc(A("n"))
        self.assertGreaterEqual(len(r["reasons"]), 6)
        for name in rs.WEIGHTS:
            self.assertTrue(any(x.startswith(name + ":") for x in r["reasons"]), name)
        self.assertIn("시장 수요", r["note"])
        self.assertIn("같은 도메인", r["note"])
        pen = self.sc(A("n", text_matches=()))
        self.assertIn("penalty:unclassified_candidate:-3", pen["reasons"])

    def test_ties_sort_by_article_key_and_order_is_irrelevant(self):
        arts = [A(k) for k in ("kz", "ka", "km")]
        out = rs.score_articles(arts, None, NOW)
        self.assertEqual([r["article_key"] for r in out], ["ka", "km", "kz"])
        better = A("kb", outlets=("A", "B", "C"))
        out = rs.score_articles(arts + [better], None, NOW)
        self.assertEqual(out[0]["article_key"], "kb")
        for seed in range(5):
            shuffled = list(arts + [better])
            random.Random(seed).shuffle(shuffled)
            self.assertEqual(rs.score_articles(shuffled, None, NOW), out)

    def test_representatives_per_view(self):
        arts = [A("a", primary_views=("trend",), outlets=("A", "B", "C")), A("b", primary_views=("trend",)), A("c", primary_views=("trend",)), A("d", primary_views=("trend", "amenity"))]
        scored = rs.score_articles(arts, None, NOW)
        rep = rs.representatives(arts, scored, per_view=2)
        self.assertEqual(rep["trend"], ["a", "d"])  # d는 1차 뷰가 둘이라 분류 폭 점수가 더 높다
        self.assertEqual(rep["amenity"], ["d"])
        self.assertEqual(rs.representatives([], []), {})

    def test_cluster_size_comes_from_cluster_result(self):
        a, b = A("a", "프로젝트 가나다라", primary_views=("global_case",), extractions=(E(category="global_case", title="프로젝트 가나다라"),)), A("b", "프로젝트 가나다라", primary_views=("global_case",), extractions=(E(category="global_case", title="프로젝트 가나다라"),), outlets=("S2",))
        cl = rs.cluster_issues([a, b])
        scored = {r["article_key"]: r for r in rs.score_articles([a, b], cl, NOW)}
        self.assertEqual(scored["a"]["components"]["cluster"], 6)
        self.assertEqual(scored["a"]["components"]["source_diversity"], 10)  # 클러스터의 출처 2곳


class TestPipelineSmoke(FetchCase):
    def test_real_data_end_to_end_is_deterministic_and_read_only(self):
        res = ri.load_weekly_items()
        w2, w3 = ra.aggregate(res.items, week_label="2026-09-W2"), ra.aggregate(res.items, week_label="2026-09-W3")
        for domain in ("insight", "lifestyle"):
            v = rs.build_vocabulary(domain)
            prev = [a for a in w2.articles if a.domain == domain]
            cur = [a for a in w3.articles if a.domain == domain]
            kc = rs.keyword_changes(prev, cur, v)
            cl = rs.cluster_issues(cur, prev)
            sc = rs.score_articles(cur, cl, D(2026, 9, 27))
            self.assertEqual(len(sc), len(cur))
            self.assertTrue(all(0 <= r["score"] <= 100 for r in sc))
            self.assertEqual((kc, cl, sc), (rs.keyword_changes(prev, cur, v), rs.cluster_issues(cur, prev), rs.score_articles(cur, cl, D(2026, 9, 27))))
            if domain == "lifestyle":  # 이전 주 라이프스타일 데이터가 없다 → 판정하지 않는다
                self.assertFalse(kc["samples"]["sample_ok"])
                self.assertTrue(all(r["status"] == "insufficient" for r in kc["terms"]))

    def test_module_is_pure_and_p5_state_unchanged(self):
        tree = ast.parse((ROOT / "report_scoring.py").read_text(encoding="utf-8"))
        banned = {"socket", "ssl", "requests", "anthropic", "openai", "subprocess", "dotenv", "urllib.request", "http.client", "safe_fetch", "source_runner",
                  "tempfile", "shutil", "konlpy", "mecab", "kiwipiepy", "nltk", "sklearn", "numpy", "pandas"}
        for n in ast.walk(tree):
            mods = [a.name for a in n.names] if isinstance(n, ast.Import) else [n.module or ""] if isinstance(n, ast.ImportFrom) else []
            for m in mods:
                self.assertNotIn(m, banned)
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        self.assertFalse({"write_text", "write_bytes", "open", "environ", "getenv", "COLLECTION_ENABLED", "fetch", "SafeFetcher", "write_json_atomic"} & names)
        import source_runner
        self.assertIs(source_runner.COLLECTION_ENABLED, False)
        self.assertEqual(json.loads((ROOT / "ops" / "source_registry.json").read_text("utf-8")), {"schema_version": 1, "sources": []})
        self.assertEqual(json.loads((ROOT / "ops" / "ai_policy.json").read_text("utf-8"))["ai_calls"], "blocked")
        self.assertEqual(len(vr.get_registry().views), 14)


if __name__ == "__main__":
    unittest.main()
