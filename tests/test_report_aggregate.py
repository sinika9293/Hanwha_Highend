"""P7-2 report_aggregate 테스트: 고유 기사 통합, 뷰·지역·태그 집계, 범위 선택. Fixture는 임시 디렉터리에만 쓴다(FetchCase가 원본 불변·네트워크 차단 확인)."""

import ast
import random
import unittest
from pathlib import Path

import report_aggregate as ra
import report_items as ri
import view_registry as vr
from lifestyle_schema import LIFESTYLE_KEYS
from tests.test_report_items import Case, art, weekly

ROOT = Path(__file__).resolve().parent.parent
L3 = "2026-09-W3"
R3 = "2026년 9월 21일 ~ 9월 27일"
U = "https://news.example.com/"


def amen(title, url, source="S", **kw):
    row = {"title": title, "summary": f"{title} 요약", "facility_type": "서비스", "source": source, "source_url": url}
    row.update(kw)
    return row


def gcase(project, url=None, **kw):
    row = {"project": project, "location": "서울", "developer": "시행사", "summary": f"{project} 요약", "highlight": "핵심"}
    if url:
        row["source_url"] = url
    row.update(kw)
    return row


class AggCase(Case):
    def agg(self, **kw):
        res = self.load(include_legacy_monthly=kw.pop("legacy_files", False))
        self.items = res.items
        return ra.aggregate(res.items, **kw)

    def domain(self, ag, d="insight"):
        return ag.summary["domains"][d]


class TestDedup(AggCase):
    def test_same_url_across_categories_is_one_article_with_all_extractions(self):
        self.put(f"{L3}_trend.json", weekly(L3, "trend", [art("트렌드 기사 제목입니다", U + "1")], [], R3))
        self.put(f"{L3}_amenity.json", weekly(L3, "amenity", [amen("어메니티 하나 이름", U + "1")], [amen("어메니티 둘 이름", U + "1")], R3))
        ag = self.agg()
        (a,) = ag.articles
        self.assertEqual((a.domain, a.key_kind, a.merged_items), ("insight", "url", 2))
        self.assertEqual(a.primary_views, ("trend", "amenity"))  # 레지스트리 순서
        self.assertEqual(len(a.extractions), 3)
        self.assertEqual(set(a.titles), {"트렌드 기사 제목입니다", "어메니티 하나 이름", "어메니티 둘 이름"})
        self.assertEqual(len(a.item_refs), 3)
        d = self.domain(ag)["dedup"]
        self.assertEqual((d["items_in"], d["unique_articles"], d["merged_items"], d["cross_file_merges"], d["shared_url_extractions"]), (3, 1, 2, 1, 1))
        self.assertEqual(d["title_variants"], 1)

    def test_extraction_details_are_preserved(self):
        self.put(f"{L3}_global_case.json", weekly(L3, "global_case", [gcase("프로젝트 에이", U + "g", location="청담", developer="디벨")], [], R3))
        self.put(f"{L3}_amenity.json", weekly(L3, "amenity", [amen("서비스 에이", U + "g", facility_type="컨시어지")], [], R3))
        (a,) = self.agg().articles
        by = {e.category: e for e in a.extractions}
        self.assertEqual((by["global_case"].location, by["global_case"].developer), ("청담", "디벨"))
        self.assertEqual(by["amenity"].facility_type, "컨시어지")

    def test_within_file_duplicates_are_counted(self):
        row = art("같은 기사 제목입니다", U + "d")
        self.put(f"{L3}_trend.json", weekly(L3, "trend", [row, dict(row)], [], R3))
        ag = self.agg()
        d = self.domain(ag)["dedup"]
        self.assertEqual((d["unique_articles"], d["within_file_duplicates"], d["merged_items"]), (1, 1, 1))

    def test_fallback_key_merges_same_title_source_date_only(self):
        t = "URL 없는 사례의 긴 제목"
        a = art(t, url=None, dt="2026-09-23", source="매체A")
        self.put(f"{L3}_trend.json", weekly(L3, "trend", [a], [dict(a), art(t, url=None, dt="2026-09-23", source="매체B"), art(t, url=None, dt="2026-09-24", source="매체A")], R3))
        ag = self.agg()
        self.assertEqual(len(ag.articles), 3)
        self.assertEqual({x.key_kind for x in ag.articles}, {"fallback"})
        self.assertEqual(sum(x.merged_items for x in ag.articles), 1)

    def test_short_titles_without_url_are_never_merged(self):
        self.put(f"{L3}_trend.json", weekly(L3, "trend", [art("짧은제목", url=None, source=None, dt=None)], [art("짧은제목", url=None, source=None, dt=None)], R3))
        ag = self.agg()
        self.assertEqual((len(ag.articles), {a.key_kind for a in ag.articles}), (2, {"item"}))

    def test_domains_are_independent_but_overall_count_is_shared(self):
        self.put(f"{L3}_trend.json", weekly(L3, "trend", [art("주거 쪽 기사 제목입니다", U + "x")], [], R3))
        self.put(f"{L3}_wellness.json", weekly(L3, "wellness", [art("건강 쪽 기사 제목입니다", U + "x")], [art("라이프만 기사 제목입니다", U + "y")], R3))
        ag = self.agg()
        o = ag.summary["overall"]
        self.assertEqual((len(ag.articles), o["unique_articles_all_domains"], o["cross_domain_articles"], o["sum_of_domain_unique_articles"]), (3, 2, 1, 3))
        self.assertEqual(self.domain(ag)["dedup"]["unique_articles"], 1)
        self.assertEqual(self.domain(ag, "lifestyle")["dedup"]["unique_articles"], 2)

    def test_url_without_scheme_variants_still_merge_by_key(self):
        self.put(f"{L3}_trend.json", weekly(L3, "trend", [art("같은 기사의 첫 제목", U + "z?a=1")], [art("같은 기사의 둘째 제목", U + "z?a=1")], R3))
        self.assertEqual(len(self.agg().articles), 1)


class TestSummary(AggCase):
    def setUp(self):
        super().setUp()
        self.put(f"{L3}_trend.json", weekly(L3, "trend", [art("청약 분양가 시장 기사", U + "t1"), art("강남 분양 시장 기사 둘", U + "t2"), art("추가 국내 기사 제목입니다", U + "t4")], [art("뉴욕 하우징 시장 기사", U + "t3")], R3))
        self.put(f"{L3}_facility.json", {"week": L3, "category": "facility", "range_label": R3,
                                         "domestic": {"popular": [{"name": "커뮤니티 시설 피트니스", "summary": "스파", "source_url": U + "t1"}], "emerging": []},
                                         "global": {"popular": [], "emerging": [{"name": "해외 시설 이름", "summary": "요약", "source_url": U + "f2"}]}})
        self.put(f"{L3}_wellness.json", weekly(L3, "wellness", [art("웰니스 안티에이징 기사", U + "w1")], [art("두바이 웰니스 리조트 기사", U + "w2")], R3))
        self.ag = self.agg()
        self.ins = self.domain(self.ag)
        self.lif = self.domain(self.ag, "lifestyle")

    def test_view_counts_shares_and_registry_order(self):
        self.assertEqual([v["view_id"] for v in self.ins["views"]], ["trend", "amenity", "facility", "global_case"])
        self.assertEqual([v["view_id"] for v in self.lif["views"]], list(LIFESTYLE_KEYS))
        self.assertEqual([v["label"] for v in self.lif["views"]][:2], ["Lifestyle 분석", "주거와 건축"])
        self.assertEqual(self.ins["dedup"]["unique_articles"], 5)  # t1은 trend와 facility에 모두 나온다
        by = {v["view_id"]: v for v in self.ins["views"]}
        self.assertEqual((by["trend"]["primary_articles"], by["trend"]["share"]), (4, 0.8))
        self.assertEqual((by["facility"]["primary_articles"], by["facility"]["share"]), (2, 0.4))
        self.assertEqual(by["amenity"]["primary_articles"], 0)
        self.assertTrue(by["amenity"]["thin"])
        self.assertGreater(sum(v["primary_articles"] for v in self.ins["views"]), self.ins["dedup"]["unique_articles"])  # 복수 분류로 합이 커진다
        self.assertEqual(self.ins["multi_primary_articles"], 1)

    def test_secondary_views_come_from_text_but_primary_stays(self):
        a = next(x for x in self.ag.articles if x.url == U + "w1")
        self.assertEqual(a.primary_views, ("wellness",))
        self.assertIn("wellness", a.text_matches)
        t1 = next(x for x in self.ag.articles if x.url == U + "t1")  # 제목의 청약·분양가가 trend에 걸린다(1차 뷰이기도 하다)
        self.assertIn("trend", t1.text_matches)
        self.assertNotIn("trend", t1.secondary_views)
        self.assertTrue(set(t1.secondary_views).isdisjoint(t1.primary_views))

    def test_regions_use_declared_bucket(self):
        self.assertEqual(self.ins["regions"]["counts"], {"domestic": 3, "overseas": 2, "unknown": 0})
        self.assertEqual(self.ins["regions"]["by_basis"]["declared"], 5)
        self.assertEqual(self.lif["regions"]["counts"], {"domestic": 1, "overseas": 1, "unknown": 0})
        self.assertEqual(sum(self.ins["regions"]["counts"].values()), self.ins["dedup"]["unique_articles"])

    def test_tag_counts_shares_are_per_article_once(self):
        for d in (self.ins, self.lif):
            total = d["dedup"]["unique_articles"]
            for t, v in d["tags"].items():
                self.assertLessEqual(v["articles"], total)
                self.assertEqual(v["share"], round(v["articles"] / total, 4))
        self.assertEqual(self.ins["tags"]["wellness_health"]["articles"], sum(1 for a in self.ag.articles if a.domain == "insight" and "wellness_health" in a.tags))

    def test_cross_tags_shared_and_exclusive(self):
        c = self.ag.summary["cross"]
        self.assertIn("wellness_health", c["shared"])
        rows = {r["tag"]: r for r in c["tags"]}
        self.assertEqual(rows["wellness_health"]["class"], "shared")
        self.assertEqual(rows["wellness_health"]["share_diff"], round(rows["wellness_health"]["insight"]["share"] - rows["wellness_health"]["lifestyle"]["share"], 4))
        self.assertIn("luxury_premium", c["insight_only"])  # 주거 뷰에서만 나온 태그
        self.assertIn("technology_smart", c["lifestyle_only"])  # 라이프스타일(웰니스)에서만 나온 태그
        self.assertEqual(rows["luxury_premium"]["class"], "insight_only")
        every = c["shared"] + c["insight_only"] + c["lifestyle_only"] + c["unused"]
        self.assertEqual(sorted(every), sorted(vr.get_registry().tag_ids()))
        for t in c["insight_only"]:
            self.assertEqual(rows[t]["lifestyle"]["articles"], 0)
        for t in c["lifestyle_only"]:
            self.assertEqual(rows[t]["insight"]["articles"], 0)

    def test_insight_tags_do_not_leak_into_lifestyle(self):
        only_ins = self.agg_for_domain_only("insight")
        self.assertEqual(only_ins.summary["domains"]["lifestyle"]["dedup"]["unique_articles"], 0)
        self.assertEqual(self.lif["dedup"]["unique_articles"], 2)

    def agg_for_domain_only(self, domain):
        return ra.aggregate(tuple(i for i in self.items if i.domain == domain))

    def test_unclassified_candidates_and_unconfirmed(self):
        q = self.ins["quality"]
        self.assertEqual(q["unclassified_candidates"], len(q["unclassified_candidate_keys"]))
        for k in q["unclassified_candidate_keys"]:
            self.assertEqual(next(a for a in self.ag.articles if a.article_key == k).text_matches, ())
        self.assertGreaterEqual(q["primary_unconfirmed"], q["unclassified_candidates"])

    def test_quality_flags(self):
        self.assertFalse(self.ins["quality"]["insufficient_sample"])  # 5건
        self.assertTrue(self.lif["quality"]["insufficient_sample"])  # 2건
        self.assertEqual(self.ins["quality"]["undated_articles"], 1)  # facility에만 있는 기사(날짜 필드 없음)
        self.assertEqual(self.ins["quality"]["missing_url_articles"], 0)

    def test_empty_input_is_handled(self):
        ag = ra.aggregate(())
        self.assertEqual(ag.articles, ())
        for d in ("insight", "lifestyle"):
            s = ag.summary["domains"][d]
            self.assertEqual((s["dedup"]["unique_articles"], s["quality"]["insufficient_sample"]), (0, True))
            self.assertTrue(all(v["share"] == 0.0 for v in s["views"]))
            self.assertTrue(all(v["share"] == 0.0 for v in s["tags"].values()))
        self.assertEqual(ag.summary["cross"]["shared"], [])
        self.assertEqual(ag.summary["overall"]["unique_articles_all_domains"], 0)


class TestRegionsAndDates(AggCase):
    def test_region_conflict_and_detection(self):
        self.put(f"{L3}_trend.json", weekly(L3, "trend", [art("양쪽 선언 기사 제목", U + "c")], [art("양쪽 선언 기사 제목 둘", U + "c")], R3))
        ag = self.agg()
        (a,) = ag.articles
        self.assertEqual((a.region, a.region_basis), ("unknown", "declared_conflict"))
        d = self.domain(ag)
        self.assertEqual((d["regions"]["counts"]["unknown"], d["regions"]["by_basis"]["declared_conflict"]), (1, 1))

    def test_label_basis_counts_but_is_not_period_reliable(self):
        self.put("2026-09-W3_trend.json", weekly("2026-09-W3", "trend", [art("날짜 범위 없는 기사 제목", U + "l", dt="2026-09-23")], [], ""))
        self.put("2026-09-W3_amenity.json", weekly("2026-09-W3", "amenity", [amen("정상 범위 시설 이름", U + "n")], [], R3))
        ag = self.agg(month="2026-09")
        by = {a.url: a for a in ag.articles}
        self.assertEqual(len(ag.articles), 2)
        self.assertFalse(by[U + "l"].period_reliable)
        self.assertIsNone(by[U + "l"].published)  # 라벨 귀속 항목의 발행일은 날짜 분석에 쓰지 않는다
        self.assertTrue(by[U + "n"].period_reliable)
        self.assertEqual(self.domain(ag)["quality"]["label_basis_articles"], 1)

    def test_published_is_the_earliest_reliable_date(self):
        self.put(f"{L3}_trend.json", weekly(L3, "trend", [art("두 날짜 기사 제목입니다", U + "e", dt="2026-09-24")], [art("두 날짜 기사 제목 둘", U + "e", dt="2026-09-22")], R3))
        self.assertEqual(str(self.agg().articles[0].published), "2026-09-22")

    def test_uncertain_dates_are_recorded(self):
        self.put(f"{L3}_trend.json", weekly(L3, "trend", [art("모호한 날짜 기사 제목", U + "u", dt="9/23/2026")], [], R3))
        ag = self.agg()
        self.assertEqual((ag.articles[0].published, ag.articles[0].date_issues), (None, ("date_unparsed",)))
        self.assertEqual(self.domain(ag)["quality"]["date_uncertain_articles"], 1)


class TestScope(AggCase):
    def put_weeks(self):
        self.legacy({"2026-08-W4": {"reason": "legacy_aggregate", "approved": True}})
        self.put("2026-08-W4_trend.json", weekly("2026-08-W4", "trend", [art("집계 주차 기사 제목입니다", U + "a1")], [], "2026년 8월 1일 ~ 8월 31일"))
        self.put("2026-08-W5_trend.json", weekly("2026-08-W5", "trend", [art("월말 걸친 주 기사입니다", U + "a2")], [], "2026년 8월 31일 ~ 9월 6일"))
        self.put("2026-09-W2_trend.json", weekly("2026-09-W2", "trend", [art("구월 둘째 주 기사입니다", U + "a3")], [], "2026년 9월 14일 ~ 9월 20일"))

    def test_month_and_week_scopes_and_exclusions(self):
        self.put_weeks()
        allx = self.agg()
        self.assertEqual(len(allx.articles), 2)
        self.assertEqual(allx.summary["excluded"]["not_series_eligible"], 1)  # legacy_aggregate
        sep = self.agg(month="2026-09")
        self.assertEqual(len(sep.articles), 2)  # 8/31~9/6은 일요일(9/6)이 9월
        self.assertEqual(sep.summary["excluded"]["not_series_eligible"], 1)
        self.assertEqual(len(self.agg(month="2026-08").articles), 0)
        w = self.agg(week_label="2026-09-W2")
        self.assertEqual([a.url for a in w.articles], [U + "a3"])
        self.assertEqual(w.summary["excluded"]["outside_scope"], 1)

    def test_legacy_monthly_is_opt_in_and_not_double_counted(self):
        self.put("2026-08_global_case.json", {"market_overview": "x", "deals": [
            {"project": "레거시 프로젝트 이름", "region": "UAE 두바이", "news": "뉴스", "source_url": U + "lg1"},
            {"project": "주간과 겹치는 프로젝트", "region": "미국", "news": "뉴스", "source_url": U + "wk"}]})
        self.put("2026-08_monthly.json", {"status": "published", "source_weeks": ["2026-09-W3"], "amenity": {"items": [{"name": "파생된 어메니티", "description": "d", "region": "domestic"}]}, "facility": {"items": []}})
        self.put(f"{L3}_global_case.json", weekly(L3, "global_case", [], [gcase("주간과 겹치는 프로젝트", U + "wk")], R3))
        base = self.agg(legacy_files=True)
        self.assertEqual(len(base.articles), 1)
        self.assertEqual(base.summary["excluded"]["legacy_monthly_not_requested"], 3)
        withl = self.agg(include_legacy_monthly=True, legacy_files=True)
        urls = sorted(a.url or "" for a in withl.articles)
        self.assertEqual(urls, [U + "lg1", U + "wk"])  # 같은 URL은 합쳐지고, 주간에서 파생된 월간 항목은 버려진다
        self.assertEqual(withl.summary["excluded"]["legacy_dropped_derived"], 1)
        self.assertEqual(next(a for a in withl.articles if a.url == U + "wk").merged_items, 1)
        self.assertEqual(self.agg(include_legacy_monthly=True, legacy_files=True, month="2026-09").summary["excluded"]["outside_scope"], 2)
        lg = next(a for a in withl.articles if a.url == U + "lg1")
        self.assertEqual((lg.region, lg.region_basis), ("overseas", "detected"))  # 자유 서술 지역에서 감지(선언값 아님)
        self.assertFalse(lg.period_reliable)


class TestDeterminism(AggCase):
    def test_input_order_does_not_matter(self):
        self.put(f"{L3}_trend.json", weekly(L3, "trend", [art("기사 하나 제목 입니다", U + "1"), art("기사 둘 제목 입니다", U + "2")], [art("기사 셋 제목 입니다", U + "3")], R3))
        self.put(f"{L3}_amenity.json", weekly(L3, "amenity", [amen("시설 하나 이름", U + "1")], [], R3))
        self.put(f"{L3}_wellness.json", weekly(L3, "wellness", [art("건강 기사 제목 입니다", U + "4")], [], R3))
        res = self.load()
        base = ra.aggregate(res.items)
        for seed in range(5):
            items = list(res.items)
            random.Random(seed).shuffle(items)
            again = ra.aggregate(tuple(items))
            self.assertEqual(again.articles, base.articles)
            self.assertEqual(again.summary, base.summary)
        self.assertEqual(ra.aggregate(res.items), base)

    def test_items_are_not_modified(self):
        self.put(f"{L3}_trend.json", weekly(L3, "trend", [art("기사 하나 제목 입니다", U + "1")], [], R3))
        res = self.load()
        before = tuple(res.items)
        ra.aggregate(res.items)
        self.assertEqual(res.items, before)


class TestRealDataSmoke(AggCase):
    def test_real_data_aggregates_and_invariants_hold(self):
        res = ri.load_weekly_items()
        for kw in ({}, {"month": "2026-09"}, {"week_label": "2026-09-W3"}):
            ag = ra.aggregate(res.items, **kw)
            for d in ("insight", "lifestyle"):
                s = ag.summary["domains"][d]
                self.assertEqual(s["dedup"]["items_in"] - s["dedup"]["merged_items"], s["dedup"]["unique_articles"])
                self.assertEqual(sum(s["regions"]["counts"].values()), s["dedup"]["unique_articles"])
                self.assertEqual(len([a for a in ag.articles if a.domain == d]), s["dedup"]["unique_articles"])
            self.assertEqual(len({a.article_key for a in ag.articles if a.domain == "insight"}), len([a for a in ag.articles if a.domain == "insight"]))
        w3 = ra.aggregate(res.items, week_label="2026-09-W3")
        self.assertEqual(len(w3.summary["domains"]["insight"]["views"]), 4)
        self.assertEqual(len(w3.summary["domains"]["lifestyle"]["views"]), 10)

    def test_module_is_pure(self):
        tree = ast.parse((ROOT / "report_aggregate.py").read_text(encoding="utf-8"))
        for n in ast.walk(tree):
            mods = [a.name for a in n.names] if isinstance(n, ast.Import) else [n.module or ""] if isinstance(n, ast.ImportFrom) else []
            for m in mods:
                self.assertNotIn(m, {"socket", "ssl", "requests", "anthropic", "openai", "subprocess", "dotenv", "urllib.request", "http.client", "safe_fetch", "source_runner", "tempfile", "shutil"})
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        self.assertFalse({"write_text", "write_bytes", "open", "environ", "getenv", "COLLECTION_ENABLED", "fetch", "SafeFetcher", "write_json_atomic"} & names)


if __name__ == "__main__":
    unittest.main()
