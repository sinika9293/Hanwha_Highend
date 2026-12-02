"""P7-4 report_weekly 테스트: 주간 보고서 데이터(주거/라이프스타일 독립 + 교차). 파일은 쓰지 않고, Fixture만 임시 디렉터리에 만든다."""

import ast
import json
import random
import unittest
from datetime import date
from fractions import Fraction
from pathlib import Path

import report_items as ri
import report_scoring as rs
import report_weekly as rw
from lifestyle_schema import LIFESTYLE_KEYS
from tests.test_report_items import Case, art, weekly
from tests.test_safe_fetch import FetchCase

ROOT = Path(__file__).resolve().parent.parent
D = date
U = "https://news.example.com/"
TERM = "커뮤니티 시설"  # insight 사전의 뷰 키워드(kw:커뮤니티 시설)


class WeekCase(Case):
    def week(self, label, rng, day, *, n=6, kw=0, life=0, url_prefix=None, life_kw=0, amenity_undated=0, no_url=0):
        """주거 trend n건(앞의 kw건은 키워드 포함), 라이프스타일 wellness life건을 쓴다. day = 기사 발행일(YYYY-MM-DD)."""
        p = url_prefix or f"{label}-"
        rows = [art(f"{TERM} 도입 소식 {p}{i}" if i < kw else f"일반 주거 소식 {p}{i}", U + f"{p}{i}", dt=day) for i in range(n)]
        for j in range(no_url):
            rows.append(art(f"주소 없는 주거 소식 {p}{j}", url=None, dt=day))
        self.put(f"{label}_trend.json", weekly(label, "trend", rows, [], rng))
        if amenity_undated:
            self.put(f"{label}_amenity.json", weekly(label, "amenity", [{"title": f"날짜 없는 시설 {p}{i}", "summary": "요약", "source": "S", "source_url": U + f"{p}a{i}"} for i in range(amenity_undated)], [], rng))
        if life:
            self.put(f"{label}_wellness.json", weekly(label, "wellness", [art(f"웰니스 소식 {p}{i}", U + f"{p}w{i}", dt=day) for i in range(life)], [], rng))

    def run_report(self, label, **kw):
        res = self.load()
        self.items = res.items
        return rw.build_weekly_reports(res.items, label, generated_on="2026-12-02", **kw)


R3, R2 = "2026년 9월 21일 ~ 9월 27일", "2026년 9월 14일 ~ 9월 20일"


class TestStructure(WeekCase):
    def setUp(self):
        super().setUp()
        self.week("2026-09-W3", R3, "2026-09-23", n=6, kw=3, life=5)
        self.out = self.run_report("2026-09-W3")

    def test_top_level_and_independent_domains(self):
        o = self.out
        self.assertEqual(o["status"], "ok")
        for d in ("insight", "lifestyle"):
            r = o[d]
            self.assertEqual((r["domain"], r["report_type"], r["status"], r["rules_version"], r["generated_on"]), (d, "weekly", "ok", rw.RULES_VERSION, "2026-12-02"))
            self.assertEqual(r["as_of"], "2026-09-27")  # 보고 대상 주의 일요일
            for key in ("week", "previous_week", "comparison", "counts", "completeness", "views", "view_changes", "keywords", "tags", "regions", "issues",
                        "top_articles", "quality", "label_basis", "notes", "score_note", "cross_trends", "inputs"):
                self.assertIn(key, r, key)
        self.assertEqual(o["insight"]["counts"]["unique_articles"], 6)
        self.assertEqual(o["lifestyle"]["counts"]["unique_articles"], 5)
        self.assertEqual(o["insight"]["cross_trends"], o["lifestyle"]["cross_trends"])
        self.assertEqual(o["cross_trends"], o["insight"]["cross_trends"])

    def test_14_views_keep_registry_names_and_order(self):
        self.assertEqual([v["view_id"] for v in self.out["insight"]["views"]], ["trend", "amenity", "facility", "global_case"])
        self.assertEqual([v["label"] for v in self.out["insight"]["views"]], ["트렌드", "어메니티", "부대시설", "개발 사례"])
        self.assertEqual([v["view_id"] for v in self.out["lifestyle"]["views"]], list(LIFESTYLE_KEYS))
        self.assertEqual([v["label"] for v in self.out["lifestyle"]["views"]][:3], ["Lifestyle 분석", "주거와 건축", "장인과 철학"])
        self.assertEqual(self.out["lifestyle"]["views"][8]["label"], "건강 관리")

    def test_counts_shares_and_representatives(self):
        v = {x["view_id"]: x for x in self.out["insight"]["views"]}
        self.assertEqual((v["trend"]["primary_articles"], v["trend"]["share"]), (6, 1.0))
        self.assertEqual(len(v["trend"]["representatives"]), 3)
        self.assertEqual(v["amenity"]["representatives"], [])
        self.assertEqual(self.out["insight"]["completeness"]["status"], "incomplete")
        self.assertEqual(self.out["insight"]["completeness"]["missing_views"], ["amenity", "facility", "global_case"])
        reps = [r["score"] for r in v["trend"]["representatives"]]
        self.assertEqual(reps, sorted(reps, reverse=True))

    def test_keywords_and_tags(self):
        top = {t["term"]: t for t in self.out["insight"]["keywords"]["top"]}
        self.assertEqual((top["kw:커뮤니티 시설"]["articles"], top["kw:커뮤니티 시설"]["share"]), (3, 0.5))
        self.assertTrue(self.out["insight"]["tags"]["top"])
        self.assertTrue(all(c["share"] <= 1 for c in self.out["insight"]["tags"]["counts"]))

    def test_top_articles_are_ranked_with_reasons(self):
        top = self.out["insight"]["top_articles"]
        self.assertEqual(len(top), 6)
        keys = [(-t["score"], t["article_key"]) for t in top]
        self.assertEqual(keys, sorted(keys))
        self.assertTrue(all(t["reasons"] and 0 <= t["score"] <= 100 for t in top))
        self.assertEqual(len(rw.build_weekly_reports(self.items, "2026-09-W3", top_articles=2)["insight"]["top_articles"]), 2)

    def test_notes_say_counts_are_not_demand(self):
        for d in ("insight", "lifestyle"):
            joined = " ".join(self.out[d]["notes"])
            self.assertIn("시장 수요", joined)
            self.assertIn("basis=label", joined)
            self.assertIn("시장 수요", self.out[d]["score_note"])

    def test_json_serialisable_and_deterministic(self):
        s = json.dumps(self.out, ensure_ascii=False, sort_keys=True)
        again = rw.build_weekly_reports(self.items, "2026-09-W3", generated_on="2026-12-02")
        self.assertEqual(s, json.dumps(again, ensure_ascii=False, sort_keys=True))
        for seed in range(4):
            shuffled = list(self.items)
            random.Random(seed).shuffle(shuffled)
            self.assertEqual(rw.build_weekly_reports(shuffled, "2026-09-W3", generated_on="2026-12-02"), self.out)
        self.assertIsNone(rw.build_weekly_reports(self.items, "2026-09-W3")["insight"]["generated_on"])
        self.assertEqual(rw.build_weekly_reports(self.items, "2026-09-W3", generated_on=D(2026, 12, 2))["insight"]["generated_on"], "2026-12-02")

    def test_domain_report_does_not_depend_on_the_other_domain(self):
        only = rw.build_weekly_reports([i for i in self.items if i.domain == "insight"], "2026-09-W3", generated_on="2026-12-02")
        for key in set(self.out["insight"]) - {"cross_trends", "inputs"}:
            self.assertEqual(only["insight"][key], self.out["insight"][key], key)
        self.assertEqual(only["lifestyle"]["status"], "empty")
        self.assertEqual(only["cross_trends"]["status"], "insufficient")

    def test_input_items_are_not_modified(self):
        before = tuple(self.items)
        rw.build_weekly_reports(self.items, "2026-09-W3")
        self.assertEqual(tuple(self.items), before)


class TestPreviousWeek(WeekCase):
    def test_previous_calendar_week_present_gives_a_real_comparison(self):
        self.week("2026-09-W2", R2, "2026-09-16", n=6, kw=1, life=5)
        self.week("2026-09-W3", R3, "2026-09-23", n=6, kw=5, life=5)
        o = self.run_report("2026-09-W3")
        r = o["insight"]
        self.assertEqual((r["previous_week"]["found"], r["previous_week"]["start"], r["previous_week"]["end"], r["previous_week"]["labels"]), (True, "2026-09-14", "2026-09-20", ["2026-09-W2"]))
        self.assertEqual((r["comparison"]["status"], r["keywords"]["changes"]["status"]), ("ok", "ok"))
        row = next(t for t in r["keywords"]["changes"]["terms"] if t["term"] == "kw:커뮤니티 시설")
        self.assertEqual((row["previous_articles"], row["current_articles"], row["status"]), (1, 5, "up"))
        self.assertEqual({v["view_id"] for v in r["view_changes"]}, {"trend", "amenity", "facility", "global_case"})
        t = next(v for v in r["view_changes"] if v["view_id"] == "trend")
        self.assertEqual((t["previous_articles"], t["current_articles"], t["status"]), (6, 6, "continuing"))
        self.assertEqual(o["lifestyle"]["comparison"]["status"], "ok")

    def test_missing_previous_week_is_insufficient_and_not_replaced(self):
        self.week("2026-09-W1", "2026년 9월 7일 ~ 9월 13일", "2026-09-09", n=6, kw=6, life=5)  # 한 주 건너뛴 이전 데이터
        self.week("2026-09-W3", R3, "2026-09-23", n=6, kw=0, life=5)
        o = self.run_report("2026-09-W3")
        r = o["insight"]
        self.assertEqual((r["previous_week"]["found"], r["previous_week"]["status"], r["previous_week"]["reason"]), (False, "insufficient", "previous_calendar_week_missing"))
        self.assertEqual((r["comparison"]["status"], r["keywords"]["changes"]["status"], r["keywords"]["changes"]["terms"], r["view_changes"]),
                         ("insufficient", "insufficient", [], []))
        self.assertIn("no_previous_week", r["quality"]["warnings"])
        self.assertEqual(r["previous_week"]["start"], "2026-09-14")  # 찾은 기간이 아니라 '직전 달력 주'를 기록한다

    def test_nonstandard_previous_range_is_not_matched(self):
        self.week("2026-09-W2", "2026년 9월 8일 ~ 9월 14일", "2026-09-10", n=6, kw=6, life=5)  # 화~월, 시작일이 직전 월요일(9/14)과 다르다
        self.week("2026-09-W3", R3, "2026-09-23", n=6, life=5)
        self.assertFalse(self.run_report("2026-09-W3")["insight"]["previous_week"]["found"])
        # 반대로 그 주 자체를 보고하면 as_of는 그 범위 안의 일요일(9/13)이다
        o = self.run_report("2026-09-W2")
        self.assertEqual((o["insight"]["as_of"], o["insight"]["week"]["sunday"]), ("2026-09-13", "2026-09-13"))
        self.assertIn("label_date_conflict", o["insight"]["quality"]["warnings"])
        self.assertIn("range_not_monday_to_sunday", o["insight"]["quality"]["warnings"])

    def test_small_previous_sample_is_insufficient_but_found(self):
        self.week("2026-09-W2", R2, "2026-09-16", n=3, kw=3)
        self.week("2026-09-W3", R3, "2026-09-23", n=6, kw=6)
        r = self.run_report("2026-09-W3")["insight"]
        self.assertEqual((r["previous_week"]["found"], r["comparison"]["status"], r["comparison"]["reason"]), (True, "insufficient", "sample_below_min"))
        self.assertTrue(all(t["status"] == "insufficient" for t in r["keywords"]["changes"]["terms"]))
        self.assertTrue(all(v["status"] == "insufficient" for v in r["view_changes"]))

    def test_view_change_rule_matches_keyword_rule(self):
        for n_prev in (4, 5, 10, 11):
            for n_cur in (4, 5, 10):
                for cp in range(0, n_prev + 1, 1):
                    for cc in range(0, n_cur + 1, 1):
                        got = rw._change_status(cp, cc, n_prev, n_cur)[0]
                        arts_p = [self._a(f"p{i}", i < cp) for i in range(n_prev)]
                        arts_c = [self._a(f"c{i}", i < cc) for i in range(n_cur)]
                        kc = rs.keyword_changes(arts_p, arts_c, rs.build_vocabulary("insight", [rs.CommonTerm("zz", "z", "common", ("제트키워드",), ())]))
                        want = next((t["status"] for t in kc["terms"] if t["term"] == "zz"), None)
                        if want is None:  # 어느 기간에도 용어가 없으면 keyword 쪽에는 행이 없다
                            self.assertEqual((cp, cc), (0, 0))
                        else:
                            self.assertEqual(got, want, (cp, cc, n_prev, n_cur))

    def _a(self, key, with_term):
        from tests.test_report_scoring import A
        return A(key, "제트키워드 기사" if with_term else "무관한 기사")


class TestMonthBoundary(WeekCase):
    def test_week_spanning_two_months_follows_the_sunday(self):
        self.week("2026-08-W4", "2026년 8월 24일 ~ 8월 30일", "2026-08-27", n=6, life=5)
        self.week("2026-08-W5", "2026년 8월 31일 ~ 9월 6일", "2026-09-02", n=6, life=5)
        o = self.run_report("2026-08-W5")
        w = o["insight"]["week"]
        self.assertEqual((w["start"], w["end"], w["sunday"], w["attribution_month"]), ("2026-08-31", "2026-09-06", "2026-09-06", "2026-09"))
        self.assertEqual(o["insight"]["as_of"], "2026-09-06")
        self.assertIn("month_differs_from_label", o["insight"]["quality"]["warnings"])
        self.assertEqual(o["insight"]["previous_week"]["labels"], ["2026-08-W4"])  # 직전 주는 다른 달에 귀속되어도 직전 달력 주다
        self.assertTrue(o["insight"]["previous_week"]["found"])
        o2 = self.run_report("2026-08-W4")
        self.assertEqual(o2["insight"]["week"]["attribution_month"], "2026-08")
        self.assertFalse(o2["insight"]["previous_week"]["found"])

    def test_week_starting_in_previous_month_belongs_to_sunday_month(self):
        self.week("2026-07-W4", "2026년 7월 27일 ~ 8월 2일", "2026-07-30", n=6)
        o = self.run_report("2026-07-W4")
        self.assertEqual(o["insight"]["week"]["attribution_month"], "2026-08")
        self.assertEqual(o["insight"]["as_of"], "2026-08-02")

    def test_year_boundary(self):
        self.week("2026-12-W4", "2026년 12월 28일 ~ 2027년 1월 3일", "2026-12-30", n=6)
        self.assertEqual(self.run_report("2026-12-W4")["insight"]["week"]["attribution_month"], "2027-01")


class TestLabelBasis(WeekCase):
    def test_label_basis_counts_but_is_excluded_from_analysis(self):
        self.week("2026-09-W2", R2, "2026-09-16", n=6, kw=0)
        self.week("2026-09-W3", R3, "2026-09-23", n=6, kw=0)
        # 같은 주의 다른 파일: range_label이 없어 라벨로 귀속(날짜는 같은 주)
        self.put("2026-09-W3_amenity.json", weekly("2026-09-W3", "amenity", [{"title": f"{TERM} 라벨 귀속 시설 {i}", "summary": f"{TERM} 요약", "source": "S", "source_url": U + f"lb{i}"} for i in range(4)], [], ""))
        o = self.run_report("2026-09-W3")
        r = o["insight"]
        self.assertEqual(r["counts"]["unique_articles"], 10)  # 주간 전체 건수에는 포함
        self.assertEqual((r["counts"]["label_basis_articles"], r["counts"]["period_reliable_articles"]), (4, 6))
        self.assertEqual(r["keywords"]["changes"]["samples"]["current"], 6)
        self.assertEqual(r["keywords"]["changes"]["samples"]["excluded_unreliable_current"], 4)
        self.assertNotIn("kw:커뮤니티 시설", {t["term"] for t in r["keywords"]["changes"]["terms"]})  # 라벨 귀속 기사에만 있는 용어는 증감에 안 나온다
        self.assertEqual(r["issues"]["excluded_label_basis_articles"], 4)
        self.assertIn("label_basis_present", r["quality"]["warnings"])
        self.assertEqual(r["label_basis"]["articles"], 4)
        self.assertIn("recency_score", r["label_basis"]["excluded_from"])
        rows = [t for t in r["top_articles"] if not t["period_reliable"]]
        self.assertEqual(len(rows), 4)
        self.assertTrue(all(t["published"] is None and t["components"]["recency"] == 0 for t in rows))
        view = {v["view_id"]: v for v in r["views"]}
        self.assertEqual(view["amenity"]["primary_articles"], 4)  # 뷰별 건수에는 포함

    def test_label_basis_articles_are_excluded_from_view_changes_and_clusters(self):
        self.week("2026-09-W2", R2, "2026-09-16", n=6)
        self.week("2026-09-W3", R3, "2026-09-23", n=5)
        gc = [{"project": "프로젝트 가나다라", "location": "서울", "developer": "시행", "summary": "s", "highlight": "h", "source_url": U + f"g{i}"} for i in range(2)]
        self.put("2026-09-W3_global_case.json", weekly("2026-09-W3", "global_case", gc, [], ""))
        r = self.run_report("2026-09-W3")["insight"]
        label_keys = {t["article_key"] for t in r["top_articles"] if not t["period_reliable"]}
        self.assertEqual(len(label_keys), 2)
        clustered = {k for c in r["issues"]["clusters"] for k in c["article_keys"]}
        self.assertTrue(label_keys.isdisjoint(clustered))  # 같은 프로젝트명이지만 라벨 귀속이라 이슈 분석에서 제외
        g = next(v for v in r["view_changes"] if v["view_id"] == "global_case")
        self.assertEqual(g["current_articles"], 0)


class TestEmptyAndDefects(WeekCase):
    def test_no_data_for_week(self):
        self.week("2026-09-W3", R3, "2026-09-23", n=6)
        o = self.run_report("2026-10-W1")
        self.assertEqual((o["status"], o["insight"]["status"], o["lifestyle"]["status"], o["cross_trends"]["status"], o["cross_trends"]["reason"]),
                         ("no_data", "no_data", "no_data", "insufficient", "no_data"))
        self.assertEqual(rw.build_weekly_reports((), "2026-09-W3")["status"], "no_data")

    def test_legacy_aggregate_week_has_no_series_data(self):
        self.legacy({"2026-08-W4": {"reason": "legacy_aggregate", "approved": True}})
        self.week("2026-08-W4", "2026년 8월 1일 ~ 8월 31일", "2026-08-20", n=6)
        self.assertEqual(self.run_report("2026-08-W4")["status"], "no_data")

    def test_empty_domain_in_an_existing_week(self):
        self.week("2026-09-W3", R3, "2026-09-23", n=6)  # 라이프스타일 없음
        o = self.run_report("2026-09-W3")
        life = o["lifestyle"]
        self.assertEqual((life["status"], life["counts"]["unique_articles"], life["completeness"]["status"], len(life["completeness"]["missing_views"])), ("empty", 0, "incomplete", 10))
        self.assertEqual(life["top_articles"], [])
        self.assertIn("insufficient_sample", life["quality"]["warnings"])
        self.assertEqual(o["cross_trends"]["status"], "insufficient")

    def test_undated_and_missing_url_articles_are_flagged(self):
        self.week("2026-09-W3", R3, "2026-09-23", n=5, amenity_undated=3, no_url=2)
        r = self.run_report("2026-09-W3")["insight"]
        q = r["quality"]
        self.assertEqual((q["undated_articles"], q["missing_url_articles"]), (3, 2))
        self.assertIn("undated_articles", q["warnings"])
        self.assertIn("missing_url_articles", q["warnings"])
        nourl = [t for t in r["top_articles"] if t["url"] is None]
        self.assertEqual(len(nourl), 2)
        self.assertTrue(all(t["cap"] == 60 and t["score"] <= 60 for t in nourl))
        undated = [t for t in r["top_articles"] if t["published"] is None and t["url"]]
        self.assertTrue(all(t["components"]["recency"] == 0 for t in undated))

    def test_duplicates_are_merged_in_the_week(self):
        row = art("같은 기사 제목입니다", U + "d")
        self.put("2026-09-W3_trend.json", weekly("2026-09-W3", "trend", [row, dict(row)] + [art(f"다른 기사 제목 {i}", U + f"x{i}") for i in range(4)], [dict(row)], R3))
        c = self.run_report("2026-09-W3")["insight"]["counts"]
        self.assertEqual((c["items_in"], c["unique_articles"], c["merged_items"], c["within_file_duplicates"]), (7, 5, 2, 2))

    def test_multiple_ranges_under_one_label_are_recorded(self):
        self.put("2026-09-W3_trend.json", weekly("2026-09-W3", "trend", [art(f"기사 {i} 제목 입니다", U + f"a{i}") for i in range(3)], [], R3))
        self.put("2026-09-W3_amenity.json", weekly("2026-09-W3", "amenity", [{"title": "다른 범위 시설", "summary": "s", "source": "S", "source_url": U + "z"}], [], "2026년 9월 22일 ~ 9월 28일"))
        r = self.run_report("2026-09-W3")["insight"]
        self.assertEqual(r["counts"]["unique_articles"], 3)
        self.assertTrue(any(isinstance(n, dict) and n["code"] == "multiple_ranges_in_label" for n in r["notes"]))

    def test_invalid_label_is_rejected(self):
        for bad in ("bad", "2026-09", None, 5, "../x"):
            with self.assertRaises(ValueError):
                rw.build_weekly_reports((), bad)


class TestCross(WeekCase):
    def test_sufficient_samples_produce_shared_tag_analysis(self):
        self.week("2026-09-W3", R3, "2026-09-23", n=6, kw=6, life=6)
        c = self.run_report("2026-09-W3")["cross_trends"]
        self.assertEqual((c["status"], c["unique_articles"]), ("ok", {"insight": 6, "lifestyle": 6}))
        rows = {r["tag"]: r for r in c["tags"]}
        self.assertEqual(rows["wellness_health"]["class"], "shared")  # 시설(커뮤니티 시설)과 웰니스 뷰가 같은 태그를 갖는다
        every = c["shared"] + c["insight_only"] + c["lifestyle_only"] + c["unused"]
        self.assertEqual(len(every), 11)
        self.assertTrue(all("share_diff" in r for r in c["tags"]))

    def test_insufficient_when_either_domain_is_small(self):
        self.week("2026-09-W3", R3, "2026-09-23", n=6, life=4)
        c = self.run_report("2026-09-W3")["cross_trends"]
        self.assertEqual((c["status"], c["reason"], c["shared"], c["insight_only"], c["lifestyle_only"], c["unused"]), ("insufficient", "domain_sample_below_min", [], [], [], []))
        self.assertTrue(any(r["insight"]["articles"] for r in c["tags"]))  # 건수는 보여 주되
        self.assertFalse(any("class" in r for r in c["tags"]))  # 해석(공통/독립)은 하지 않는다

    def test_common_keywords_cross_counts(self):
        rows = [art(f"하이엔드 소식 {i}", U + f"i{i}") for i in range(5)]
        self.put("2026-09-W3_trend.json", weekly("2026-09-W3", "trend", rows, [], R3))
        self.put("2026-09-W3_wellness.json", weekly("2026-09-W3", "wellness", [art(f"하이엔드 웰니스 {i}", U + f"w{i}") for i in range(5)], [], R3))
        c = self.run_report("2026-09-W3")["cross_trends"]
        r = next(x for x in c["common_keywords"] if x["term"] == "ultra_luxury")
        self.assertEqual((r["insight_articles"], r["lifestyle_articles"], r["class"]), (5, 5, "shared"))
        life_only = next((x for x in c["common_keywords"] if x["term"] == "collectible"), None)
        self.assertIsNone(life_only)  # 어느 쪽에도 없으면 행이 없다


class TestPathAndSafety(FetchCase):
    def test_weekly_report_path_is_pure_and_validated(self):
        p = rw.weekly_report_path(self.dir, "2026-09-W3", "insight")
        self.assertEqual(p, self.dir / "analytics" / "weekly" / "2026-09-W3.insight.json")
        self.assertFalse(p.exists())
        self.assertFalse((self.dir / "analytics").exists())  # 만들지 않는다
        self.assertEqual(rw.weekly_report_path(self.dir, "2026-09-W3", "cross"), self.dir / "analytics" / "weekly" / "2026-09-W3.cross.json")  # P8: 실제 저장 규칙과 같다
        for bad in (("../2026-09-W3", "insight"), ("2026-09-W3", "x"), ("2026-9-W3", "lifestyle"), (None, "insight"), ("2026-09-W3/..", "insight")):
            with self.assertRaises(ValueError):
                rw.weekly_report_path(self.dir, *bad)

    def test_real_data_is_read_only_and_reports_are_stable(self):
        res = ri.load_weekly_items()
        for label in ("2026-09-W2", "2026-09-W3", "2026-08-W4", "2026-12-W1"):
            o = rw.build_weekly_reports(res.items, label, generated_on="2026-12-02")
            json.dumps(o, ensure_ascii=False)
            self.assertEqual(o, rw.build_weekly_reports(res.items, label, generated_on="2026-12-02"))
        w3 = rw.build_weekly_reports(res.items, "2026-09-W3")
        self.assertEqual(w3["status"], "ok")
        self.assertEqual((w3["insight"]["previous_week"]["found"], w3["insight"]["comparison"]["status"]), (False, "insufficient"))  # 9/14~9/20 데이터는 없다
        self.assertEqual(len(w3["insight"]["views"]), 4)
        self.assertEqual(len(w3["lifestyle"]["views"]), 10)

    def test_module_is_pure_and_stays_in_scope(self):
        src = (ROOT / "report_weekly.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        banned = {"socket", "ssl", "requests", "anthropic", "openai", "subprocess", "dotenv", "urllib.request", "http.client", "safe_fetch", "source_runner",
                  "tempfile", "shutil", "ops_state"}
        for n in ast.walk(tree):
            mods = [a.name for a in n.names] if isinstance(n, ast.Import) else [n.module or ""] if isinstance(n, ast.ImportFrom) else []
            for m in mods:
                self.assertNotIn(m, banned)
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        self.assertFalse({"write_text", "write_bytes", "open", "mkdir", "environ", "getenv", "COLLECTION_ENABLED", "fetch", "SafeFetcher", "write_json_atomic",
                          "today", "now", "utcnow", "random"} & names)
        funcs = {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
        self.assertFalse({f for f in funcs if f.startswith(("render", "write", "save", "monthly"))})  # P7-5/P7-6 기능은 없다

    def test_p5_and_safety_state_unchanged(self):
        import source_runner
        self.assertIs(source_runner.COLLECTION_ENABLED, False)
        self.assertEqual(json.loads((ROOT / "ops" / "source_registry.json").read_text("utf-8")), {"schema_version": 1, "sources": []})
        self.assertEqual(json.loads((ROOT / "ops" / "ai_policy.json").read_text("utf-8"))["ai_calls"], "blocked")


if __name__ == "__main__":
    unittest.main()
