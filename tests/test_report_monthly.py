"""P7-5 report_monthly 테스트: 월간 보고서 데이터(주거/라이프스타일/교차). 파일은 쓰지 않고 Fixture만 임시 디렉터리에 만든다."""

import ast
import json
import random
import unittest
from datetime import date
from pathlib import Path

import report_items as ri
import report_monthly as rm
import report_scoring as rs
import report_weekly as rw
from lifestyle_schema import LIFESTYLE_KEYS
from tests.test_report_items import art, weekly
from tests.test_report_weekly import WeekCase
from tests.test_safe_fetch import FetchCase

ROOT = Path(__file__).resolve().parent.parent
U = "https://news.example.com/"
TERM = "커뮤니티 시설"

# 2026-09의 일요일: 9/6, 9/13, 9/20, 9/27 / 2026-08의 일요일: 8/2, 8/9, 8/16, 8/23, 8/30
W = {"W1": ("2026-09-W1", "2026년 9월 7일 ~ 9월 13일", "2026-09-10"), "W2": ("2026-09-W2", "2026년 9월 14일 ~ 9월 20일", "2026-09-16"),
     "W3": ("2026-09-W3", "2026년 9월 21일 ~ 9월 27일", "2026-09-23"), "A4": ("2026-08-W4", "2026년 8월 24일 ~ 8월 30일", "2026-08-27"),
     "A3": ("2026-08-W3", "2026년 8월 17일 ~ 8월 23일", "2026-08-20")}


class MonthCase(WeekCase):
    def wk(self, key, **kw):
        label, rng, day = W[key]
        self.week(label, rng, day, **kw)

    def monthly(self, month, **kw):
        res = self.load(include_legacy_monthly=kw.pop("legacy_files", False))
        self.items = res.items
        return rm.build_monthly_reports(res.items, month, generated_on="2026-12-02", **kw)


class TestPeriods(unittest.TestCase):
    def test_bounds_and_previous_month(self):
        self.assertEqual(rm.month_bounds("2026-09"), (date(2026, 9, 1), date(2026, 9, 30)))
        self.assertEqual(rm.month_bounds("2028-02")[1], date(2028, 2, 29))
        self.assertEqual(rm.month_bounds("2026-02")[1], date(2026, 2, 28))
        self.assertEqual(rm.month_bounds("2026-12")[1], date(2026, 12, 31))
        self.assertEqual(rm.previous_month("2026-09"), "2026-08")
        self.assertEqual(rm.previous_month("2027-01"), "2026-12")
        self.assertEqual(rm.previous_month("2026-10"), "2026-09")
        self.assertEqual(rm.previous_month("2026-03"), "2026-02")

    def test_invalid_months(self):
        for bad in ("2026-13", "2026-00", "2026-9", "26-09", None, 5, "2026-09-01", "../2026-09"):
            with self.assertRaises(ValueError):
                rm.month_bounds(bad)
            with self.assertRaises(ValueError):
                rm.build_monthly_reports((), bad)

    def test_sundays_and_path(self):
        self.assertEqual([d.day for d in rm._sundays("2026-09")], [6, 13, 20, 27])
        self.assertEqual([d.day for d in rm._sundays("2026-08")], [2, 9, 16, 23, 30])
        self.assertEqual(len(rm._sundays("2026-02")), 4)

    def test_report_paths_are_pure_and_validated(self):
        base = Path("x")
        for kind in rm.KINDS:
            self.assertEqual(rm.monthly_report_path(base, "2026-09", kind), base / "analytics" / "monthly" / f"2026-09_report_{kind}.json")  # P8: 실제 저장 규칙과 같다
        self.assertFalse(base.exists())
        for bad in (("2026-09", "monthly"), ("2026-9", "cross"), ("2026-09", "../x"), (None, "cross")):
            with self.assertRaises(ValueError):
                rm.monthly_report_path(base, *bad)


class TestStructure(MonthCase):
    def setUp(self):
        super().setUp()
        self.wk("W2", n=6, kw=2, life=5)
        self.wk("W3", n=6, kw=4, life=5)
        self.out = self.monthly("2026-09")

    def test_three_independent_reports(self):
        o = self.out
        self.assertEqual((o["status"], sorted(o["files"]), o["files"]["cross"]), ("ok", ["cross", "insight", "lifestyle"], "2026-09_report_cross.json"))
        for d in ("insight", "lifestyle"):
            r = o[d]
            self.assertEqual((r["domain"], r["report_type"], r["rules_version"], r["generated_on"], r["as_of"]), (d, "monthly", rm.RULES_VERSION, "2026-12-02", "2026-09-30"))
            for key in ("month", "previous_month", "comparison", "counts", "completeness", "views", "view_changes", "keywords", "tags", "regions", "issues",
                        "top_articles", "quality", "label_basis", "notes", "score_note", "inputs"):
                self.assertIn(key, r, key)
            self.assertNotIn("cross_trends", r)  # 교차는 별도 보고서
        self.assertEqual(o["cross"]["report_type"], "monthly_cross")
        self.assertEqual((o["month"]["start"], o["month"]["end"]), ("2026-09-01", "2026-09-30"))

    def test_only_own_views_are_shown_in_registry_order(self):
        self.assertEqual([v["view_id"] for v in self.out["insight"]["views"]], ["trend", "amenity", "facility", "global_case"])
        self.assertEqual([v["label"] for v in self.out["insight"]["views"]], ["트렌드", "어메니티", "부대시설", "개발 사례"])
        self.assertEqual([v["view_id"] for v in self.out["lifestyle"]["views"]], list(LIFESTYLE_KEYS))
        self.assertEqual(self.out["lifestyle"]["views"][0]["label"], "Lifestyle 분석")
        self.assertEqual(self.out["lifestyle"]["views"][9]["label"], "명품 생활용품")

    def test_counts_are_unique_articles_over_the_month(self):
        c = self.out["insight"]["counts"]
        self.assertEqual((c["unique_articles"], c["items_in"], c["by_week"]), (12, 12, {"2026-09-W2": 6, "2026-09-W3": 6}))
        self.assertEqual(self.out["lifestyle"]["counts"]["unique_articles"], 10)
        trend = next(v for v in self.out["insight"]["views"] if v["view_id"] == "trend")
        self.assertEqual((trend["primary_articles"], trend["share"]), (12, 1.0))

    def test_weeks_and_completeness(self):
        m = self.out["insight"]["month"]["weeks"]
        self.assertEqual([(w["label"], w["sunday"]) for w in m], [("2026-09-W2", "2026-09-20"), ("2026-09-W3", "2026-09-27")])
        c = self.out["insight"]["completeness"]
        self.assertEqual((c["status"], c["expected_weeks"], c["weeks_present"], c["missing_weeks"]), ("incomplete", 4, 2, ["2026-09-06", "2026-09-13"]))
        self.assertIn("missing_weeks", self.out["insight"]["quality"]["warnings"])
        self.assertEqual({k: v for k, v in c.items() if k != "missing_views"}, {k: v for k, v in self.out["lifestyle"]["completeness"].items() if k != "missing_views"})

    def test_complete_month_when_every_sunday_has_a_week(self):
        self.wk("W1", n=6)
        self.put("2026-09-W0_trend.json", weekly("2026-09-W0", "trend", [art(f"첫 주 기사 제목 {i} 입니다", U + f"f{i}", dt="2026-09-03") for i in range(3)], [], "2026년 8월 31일 ~ 9월 6일"))
        c = self.monthly("2026-09")["insight"]["completeness"]
        self.assertEqual((c["status"], c["missing_weeks"]), ("complete", []))

    def test_keywords_and_notes(self):
        top = {t["term"]: t for t in self.out["insight"]["keywords"]["top"]}
        self.assertEqual(top["kw:커뮤니티 시설"]["articles"], 6)
        for d in ("insight", "lifestyle"):
            self.assertIn("시장 수요", " ".join(self.out[d]["notes"]))
            self.assertIn("합이 아니다", " ".join(self.out[d]["notes"]))
        self.assertEqual(self.out["cross"]["notes"], self.out["insight"]["notes"][:len(self.out["cross"]["notes"])])

    def test_deterministic_json_and_order_independent(self):
        s = json.dumps(self.out, ensure_ascii=False, sort_keys=True)
        self.assertEqual(s, json.dumps(rm.build_monthly_reports(self.items, "2026-09", generated_on="2026-12-02"), ensure_ascii=False, sort_keys=True))
        for seed in range(4):
            shuffled = list(self.items)
            random.Random(seed).shuffle(shuffled)
            self.assertEqual(rm.build_monthly_reports(shuffled, "2026-09", generated_on="2026-12-02"), self.out)
        self.assertEqual(rm.build_monthly_reports(self.items, "2026-09", generated_on=date(2026, 12, 2))["insight"]["generated_on"], "2026-12-02")
        self.assertIsNone(rm.build_monthly_reports(self.items, "2026-09")["cross"]["generated_on"])

    def test_domain_independence(self):
        only = rm.build_monthly_reports([i for i in self.items if i.domain == "insight"], "2026-09", generated_on="2026-12-02")
        for key in set(self.out["insight"]) - {"inputs"}:
            self.assertEqual(only["insight"][key], self.out["insight"][key], key)
        self.assertEqual(only["lifestyle"]["status"], "empty")
        self.assertEqual(only["cross"]["status"], "insufficient")

    def test_inputs_not_modified(self):
        before = tuple(self.items)
        rm.build_monthly_reports(self.items, "2026-09")
        self.assertEqual(tuple(self.items), before)


class TestPreviousMonth(MonthCase):
    def test_previous_month_present_gives_real_comparison(self):
        self.wk("A3", n=6, kw=1, life=5)
        self.wk("A4", n=6, kw=1, life=5)
        self.wk("W2", n=6, kw=6, life=5)
        self.wk("W3", n=6, kw=6, life=5)
        o = self.monthly("2026-09")
        r = o["insight"]
        self.assertEqual((r["previous_month"]["month"], r["previous_month"]["found"], r["previous_month"]["unique_articles"]), ("2026-08", True, 12))
        self.assertEqual((r["comparison"]["status"], r["keywords"]["changes"]["status"]), ("ok", "ok"))
        row = next(t for t in r["keywords"]["changes"]["terms"] if t["term"] == "kw:커뮤니티 시설")
        self.assertEqual((row["previous_articles"], row["current_articles"], row["status"]), (2, 12, "up"))
        self.assertTrue(all(v["status"] in ("continuing", "up", "down", "new", "disappeared") for v in r["view_changes"] if v["current_articles"] + v["previous_articles"] >= 3))
        tc = o["cross"]["tag_changes"]
        self.assertEqual((tc["insight"]["status"], tc["lifestyle"]["status"]), ("ok", "ok"))
        self.assertEqual(len(tc["insight"]["tags"]), 11)

    def test_missing_previous_month_is_not_replaced_by_older_month(self):
        self.wk("A3", n=6, kw=6, life=5)  # 8월 데이터는 있지만
        self.put("2026-10-W1_trend.json", weekly("2026-10-W1", "trend", [art(f"십월 기사 제목 {i} 입니다", U + f"o{i}", dt="2026-10-07") for i in range(6)], [], "2026년 10월 5일 ~ 10월 11일"))
        r = self.monthly("2026-10")["insight"]  # 9월 데이터가 없다
        self.assertEqual((r["previous_month"]["month"], r["previous_month"]["found"], r["previous_month"]["reason"]), ("2026-09", False, "previous_calendar_month_missing"))
        self.assertEqual((r["comparison"]["status"], r["keywords"]["changes"]["terms"], r["view_changes"]), ("insufficient", [], []))
        self.assertIn("no_previous_month", r["quality"]["warnings"])
        self.assertEqual(self.monthly("2026-10")["cross"]["tag_changes"]["insight"]["status"], "insufficient")

    def test_small_previous_sample_is_found_but_insufficient(self):
        self.wk("A4", n=3, kw=3)
        self.wk("W3", n=6, kw=6)
        r = self.monthly("2026-09")["insight"]
        self.assertEqual((r["previous_month"]["found"], r["comparison"]["status"], r["comparison"]["reason"]), (True, "insufficient", "sample_below_min"))

    def test_year_boundary_comparison(self):
        def put(label, rng, day, prefix, n=6, kw=0):
            rows = [art(f"{TERM} 연말 소식 {prefix}{i}" if i < kw else f"일반 연말 소식 {prefix}{i}", U + f"{prefix}{i}", dt=day) for i in range(n)]
            self.put(f"{label}_trend.json", weekly(label, "trend", rows, [], rng))
        put("2026-12-W3", "2026년 12월 21일 ~ 12월 27일", "2026-12-23", "d", kw=0)
        put("2026-12-W4", "2026년 12월 28일 ~ 2027년 1월 3일", "2026-12-30", "e", kw=5)  # 일요일 1/3 → 2027-01
        o = self.monthly("2027-01")
        self.assertEqual((o["insight"]["month"]["label"], o["insight"]["as_of"], o["insight"]["previous_month"]["month"]), ("2027-01", "2027-01-31", "2026-12"))
        self.assertEqual(o["insight"]["counts"]["unique_articles"], 6)  # 12/28~1/3 주는 1월
        self.assertTrue(o["insight"]["previous_month"]["found"])
        self.assertEqual(o["insight"]["previous_month"]["unique_articles"], 6)
        row = next(t for t in o["insight"]["keywords"]["changes"]["terms"] if t["term"] == "kw:커뮤니티 시설")
        self.assertEqual((row["previous_articles"], row["current_articles"], row["status"]), (0, 5, "new"))
        self.assertEqual(self.monthly("2026-12")["insight"]["counts"]["unique_articles"], 6)

    def test_boundary_weeks_belong_to_the_sunday_month(self):
        self.put("2026-07-W4_trend.json", weekly("2026-07-W4", "trend", [art(f"월경계 기사 제목 {i} 입니다", U + f"b{i}", dt="2026-07-30") for i in range(6)], [], "2026년 7월 27일 ~ 8월 2일"))
        self.put("2026-08-W5_trend.json", weekly("2026-08-W5", "trend", [art(f"월말 경계 기사 제목 {i} 입니다", U + f"c{i}", dt="2026-09-02") for i in range(6)], [], "2026년 8월 31일 ~ 9월 6일"))
        aug, sep = self.monthly("2026-08"), self.monthly("2026-09")
        self.assertEqual((aug["insight"]["counts"]["unique_articles"], sep["insight"]["counts"]["unique_articles"]), (6, 6))
        self.assertEqual([w["label"] for w in aug["insight"]["month"]["weeks"]], ["2026-07-W4"])
        self.assertEqual([w["label"] for w in sep["insight"]["month"]["weeks"]], ["2026-08-W5"])
        self.assertIn("2026-09-06", [w["sunday"] for w in sep["insight"]["month"]["weeks"]])
        self.assertEqual(sep["insight"]["previous_month"]["unique_articles"], 6)
        self.assertEqual(self.monthly("2026-07")["status"], "no_data")


class TestLabelBasisAndDuplicates(MonthCase):
    def test_label_basis_counts_but_is_excluded_from_analysis(self):
        self.wk("A4", n=6)
        self.wk("W3", n=6)
        self.put("2026-09-W2_amenity.json", weekly("2026-09-W2", "amenity", [{"title": f"{TERM} 라벨 시설 {i}", "summary": f"{TERM} 요약", "source": "S", "source_url": U + f"lb{i}"} for i in range(4)], [], ""))
        r = self.monthly("2026-09")["insight"]
        self.assertEqual(r["counts"]["unique_articles"], 10)
        self.assertEqual((r["counts"]["label_basis_articles"], r["counts"]["period_reliable_articles"]), (4, 6))
        self.assertEqual(r["keywords"]["changes"]["samples"]["current"], 6)
        self.assertEqual(r["keywords"]["changes"]["samples"]["excluded_unreliable_current"], 4)
        self.assertNotIn("kw:커뮤니티 시설", {t["term"] for t in r["keywords"]["changes"]["terms"]})
        self.assertEqual(r["issues"]["excluded_label_basis_articles"], 4)
        self.assertIn("label_basis_present", r["quality"]["warnings"])
        self.assertEqual(r["label_basis"]["articles"], 4)
        rows = [t for t in r["top_articles"] if not t["period_reliable"]]
        self.assertTrue(rows and all(t["components"]["recency"] == 0 and t["published"] is None for t in rows))
        view = {v["view_id"]: v for v in r["views"]}
        self.assertEqual(view["amenity"]["primary_articles"], 4)
        self.assertEqual(self.monthly("2026-09")["cross"]["label_basis"]["insight"], 4)

    def test_same_article_in_two_weeks_counts_once(self):
        self.wk("W2", n=6, url_prefix="same-", life=5)
        self.wk("W3", n=6, url_prefix="same-", life=5)
        r = self.monthly("2026-09")["insight"]
        c = r["counts"]
        self.assertEqual((c["items_in"], c["unique_articles"], c["merged_items"], c["repeated_across_weeks"], c["by_week"]),
                         (12, 6, 6, 6, {"2026-09-W2": 6, "2026-09-W3": 6}))
        weeks = {tuple(t["weeks"]) for t in r["top_articles"]}
        self.assertEqual(weeks, {("2026-09-W2", "2026-09-W3")})
        weekly_total = sum(rw.build_weekly_reports(self.items, lbl)["insight"]["counts"]["unique_articles"] for lbl in ("2026-09-W2", "2026-09-W3"))
        self.assertEqual(weekly_total, 12)  # 주간 보고서를 더하면 12, 월간은 직접 집계해서 6
        self.assertNotEqual(weekly_total, c["unique_articles"])

    def test_legacy_monthly_is_excluded_by_default_and_deduped_when_enabled(self):
        self.wk("W3", n=6, life=5)
        self.put("2026-09_global_case.json", {"market_overview": "x", "deals": [
            {"project": "레거시 프로젝트 이름", "region": "UAE 두바이", "news": "뉴스", "source_url": U + "lg1"},
            {"project": "주간과 같은 기사", "region": "미국", "news": "뉴스", "source_url": U + "2026-09-W3-0"}]})
        self.put("2026-09_monthly.json", {"status": "published", "source_weeks": ["2026-09-W3"], "amenity": {"items": [{"name": "파생된 어메니티", "description": "d", "region": "domestic"}]}, "facility": {"items": []}})
        base = self.monthly("2026-09", legacy_files=True)
        self.assertEqual(base["insight"]["counts"]["unique_articles"], 6)
        self.assertEqual(base["insight"]["inputs"]["excluded"]["legacy_monthly_not_requested"], 3)
        withl = self.monthly("2026-09", legacy_files=True, include_legacy_monthly=True)
        self.assertEqual(withl["insight"]["counts"]["unique_articles"], 7)  # 레거시 1건 추가, 같은 URL은 병합, 주간에서 파생된 항목은 제외
        self.assertEqual(withl["insight"]["inputs"]["excluded"]["legacy_dropped_derived"], 1)
        self.assertEqual(withl["insight"]["counts"]["merged_items"], 1)
        self.assertTrue(withl["insight"]["inputs"]["include_legacy_monthly"])
        self.assertEqual(withl["insight"]["counts"]["label_basis_articles"], 2)  # 구형 월간 항목이 들어간 기사 2건은 날짜 분석에서 빠진다(기존 신뢰도 규칙: 모든 항목이 실제 날짜 기반이어야 한다)

    def test_within_file_duplicates_url_and_date_gaps(self):
        row = art("같은 기사 제목입니다", U + "d")
        rows = [row, dict(row)] + [art(f"다른 기사 제목 {i} 입니다", U + f"x{i}") for i in range(3)] + [art("주소 없는 기사 제목입니다", url=None, dt=None)]
        self.put("2026-09-W3_trend.json", weekly("2026-09-W3", "trend", rows, [], W["W3"][1]))
        r = self.monthly("2026-09")["insight"]
        self.assertEqual((r["counts"]["items_in"], r["counts"]["unique_articles"], r["counts"]["within_file_duplicates"]), (6, 5, 1))
        self.assertEqual((r["quality"]["missing_url_articles"], r["quality"]["undated_articles"]), (1, 1))
        nourl = next(t for t in r["top_articles"] if t["url"] is None)
        self.assertEqual((nourl["cap"], nourl["components"]["recency"]), (60, 0))
        self.assertTrue({"missing_url_articles", "undated_articles"} <= set(r["quality"]["warnings"]))


class TestAsOfAndClusters(MonthCase):
    def test_as_of_is_the_last_day_of_the_month(self):
        self.put("2026-09-W3_trend.json", weekly("2026-09-W3", "trend", [art(f"월말 기사 제목 {i} 입니다", U + f"m{i}", dt=d) for i, d in enumerate(["2026-09-30", "2026-09-23", "2026-09-10", "2026-08-31", "2026-09-27", "2026-09-26"])], [], W["W3"][1]))
        r = self.monthly("2026-09")["insight"]
        self.assertEqual(r["as_of"], "2026-09-30")
        rec = {t["published"]: t["components"]["recency"] for t in r["top_articles"]}
        self.assertEqual((rec["2026-09-30"], rec["2026-09-23"], rec["2026-09-10"], rec["2026-08-31"]), (15, 15, 5, 5))  # 7일/14일/30일 구간은 9/30 기준

    def test_clusters_span_weeks_and_status_against_previous_month(self):
        for label, rng, day in (("2026-08-W4", W["A4"][1], "2026-08-27"), ("2026-09-W2", W["W2"][1], "2026-09-16"), ("2026-09-W3", W["W3"][1], "2026-09-23")):
            gc = [{"project": "프로젝트 가나다라", "location": "서울", "developer": "시행", "summary": "s", "highlight": "h", "source_url": U + f"{label}-g{i}"} for i in range(1)]
            self.put(f"{label}_global_case.json", weekly(label, "global_case", [], gc, rng))
        r = self.monthly("2026-09")["insight"]
        (c,) = r["issues"]["clusters"]
        self.assertEqual((c["size"], c["weeks"], c["week_count"], c["status"], c["basis"]), (2, ["2026-09-W2", "2026-09-W3"], 2, "continuing", ["project"]))
        # 직전 달 자료가 아예 없으면 no_previous
        self.assertEqual(self.monthly("2026-10")["status"], "no_data")

    def test_label_basis_articles_never_enter_clusters(self):
        self.wk("A4", n=6)
        self.wk("W3", n=6)
        gc = [{"project": "프로젝트 가나다라", "location": "서울", "developer": "시행", "summary": "s", "highlight": "h", "source_url": U + f"g{i}"} for i in range(2)]
        self.put("2026-09-W3_global_case.json", weekly("2026-09-W3", "global_case", gc, [], ""))
        r = self.monthly("2026-09")["insight"]
        label_keys = {t["article_key"] for t in r["top_articles"] if not t["period_reliable"]}
        self.assertEqual(len(label_keys), 2)
        self.assertTrue(label_keys.isdisjoint({k for c in r["issues"]["clusters"] for k in c["article_keys"]}))


class TestCross(MonthCase):
    def test_sufficient_cross_has_statements_with_evidence(self):
        self.wk("W2", n=6, kw=6, life=6)
        self.wk("W3", n=6, kw=6, life=6)
        c = self.monthly("2026-09")["cross"]
        self.assertEqual((c["status"], c["unique_articles"], c["interpretation"]["status"]), ("ok", {"insight": 12, "lifestyle": 12}, "ok"))
        self.assertEqual(len(c["shared"] + c["insight_only"] + c["lifestyle_only"] + c["unused"]), 11)
        shared = next(s for s in c["interpretation"]["statements"] if s["tag"] == "wellness_health")
        self.assertEqual((shared["status"], shared["code"].startswith("shared_")), ("ok", True))
        for s in c["interpretation"]["statements"]:
            self.assertIn("evidence", s)
            if s["status"] == "ok":
                self.assertIn("수요가 아님", s["text"])
        rows = {r["tag"]: r for r in c["tags"]}
        self.assertEqual(rows["wellness_health"]["class"], "shared")
        self.assertTrue(all("share_diff" in r for r in c["tags"]))

    def test_insufficient_when_either_domain_is_small(self):
        self.wk("W3", n=6, life=4)
        c = self.monthly("2026-09")["cross"]
        self.assertEqual((c["status"], c["reason"], c["shared"], c["insight_only"], c["lifestyle_only"], c["unused"]), ("insufficient", "domain_sample_below_min", [], [], [], []))
        self.assertEqual(c["interpretation"], {"status": "insufficient", "reason": "domain_sample_below_min", "statements": []})
        self.assertTrue(any(r["insight"]["articles"] for r in c["tags"]))  # 건수는 보여 준다
        self.assertFalse(any("class" in r for r in c["tags"]))

    def test_common_keyword_distribution(self):
        self.put("2026-09-W3_trend.json", weekly("2026-09-W3", "trend", [art(f"하이엔드 소식 {i}", U + f"i{i}") for i in range(5)], [], W["W3"][1]))
        self.put("2026-09-W3_wellness.json", weekly("2026-09-W3", "wellness", [art(f"하이엔드 웰니스 {i}", U + f"w{i}") for i in range(5)], [], W["W3"][1]))
        c = self.monthly("2026-09")["cross"]
        r = next(x for x in c["common_keywords"] if x["term"] == "ultra_luxury")
        self.assertEqual((r["insight_articles"], r["lifestyle_articles"], r["class"]), (5, 5, "shared"))

    def test_interpretation_rules(self):
        def tag(name, a, b, sa, sb, cls):
            return {"tag": name, "insight": {"articles": a, "share": sa}, "lifestyle": {"articles": b, "share": sb}, "class": cls}
        cross = {"status": "ok", "reason": None, "tags": [
            tag("t_hi_ins", 5, 3, 0.6, 0.4, "shared"), tag("t_hi_life", 3, 5, 0.3, 0.5, "shared"), tag("t_bal", 4, 4, 0.5, 0.45, "shared"),
            tag("t_edge_up", 4, 4, 0.5, 0.4, "shared"), tag("t_edge_dn", 4, 4, 0.4, 0.5, "shared"),
            tag("t_low", 2, 5, 0.2, 0.5, "shared"), tag("t_ins_only", 4, 0, 0.5, 0.0, "insight_only"), tag("t_ins_few", 2, 0, 0.2, 0.0, "insight_only"),
            tag("t_life_only", 0, 3, 0.0, 0.4, "lifestyle_only"), tag("t_unused", 0, 0, 0.0, 0.0, "unused")]}
        out = rm._interpret(cross)
        by = {s["tag"]: s for s in out["statements"]}
        self.assertEqual(out["status"], "ok")
        self.assertEqual(by["t_hi_ins"]["code"], "shared_higher_in_insight")
        self.assertEqual(by["t_hi_life"]["code"], "shared_higher_in_lifestyle")
        self.assertEqual(by["t_bal"]["code"], "shared_balanced")
        self.assertEqual((by["t_edge_up"]["code"], by["t_edge_dn"]["code"]), ("shared_higher_in_insight", "shared_higher_in_lifestyle"))  # 정확히 ±0.10은 포함
        self.assertEqual((by["t_low"]["code"], by["t_low"]["status"]), ("tag_evidence_below_min", "insufficient"))  # 한쪽이 3건 미만
        self.assertEqual(by["t_ins_only"]["code"], "independent_insight")
        self.assertEqual((by["t_ins_few"]["code"], by["t_ins_few"]["status"]), ("tag_evidence_below_min", "insufficient"))
        self.assertEqual(by["t_life_only"]["code"], "independent_lifestyle")  # 정확히 3건은 해석
        self.assertNotIn("t_unused", by)
        self.assertEqual([s["status"] != "ok" for s in out["statements"]], sorted(s["status"] != "ok" for s in out["statements"]))  # 해석 가능한 문장이 먼저
        self.assertEqual(out["statements"], rm._interpret(cross)["statements"])
        self.assertEqual(rm._interpret({"status": "insufficient", "reason": "domain_sample_below_min", "tags": []}), {"status": "insufficient", "reason": "domain_sample_below_min", "statements": []})

    def test_tag_changes_use_period_reliable_articles_only(self):
        self.wk("A4", n=6, life=5)
        self.wk("W3", n=6, life=5)
        self.put("2026-09-W2_amenity.json", weekly("2026-09-W2", "amenity", [{"title": f"{TERM} 라벨 시설 {i}", "summary": "s", "source": "S", "source_url": U + f"z{i}"} for i in range(3)], [], ""))
        tc = self.monthly("2026-09")["cross"]["tag_changes"]["insight"]
        self.assertEqual(tc["status"], "ok")
        self.assertTrue(all(t["current_articles"] <= 6 for t in tc["tags"]))


    def test_tag_changes_need_enough_reliable_articles_in_both_months(self):
        self.wk("A4", n=6, life=5)
        self.wk("W3", n=3, life=5)  # 이번 달 주거 표본이 5건 미만
        tc = self.monthly("2026-09")["cross"]["tag_changes"]
        self.assertEqual((tc["insight"]["status"], tc["lifestyle"]["status"]), ("insufficient", "ok"))
        self.assertTrue(all(t["status"] == "insufficient" for t in tc["insight"]["tags"]))
        self.assertEqual(self.monthly("2026-09")["cross"]["status"], "insufficient")


class TestEmptyAndSafety(MonthCase):
    def test_no_data_and_empty_input(self):
        self.wk("W3", n=6)
        o = self.monthly("2026-10")
        self.assertEqual((o["status"], o["insight"]["status"], o["lifestyle"]["status"], o["cross"]["status"], o["cross"]["interpretation"]["status"]),
                         ("no_data", "no_data", "no_data", "no_data", "insufficient"))
        self.assertEqual(rm.build_monthly_reports((), "2026-09")["status"], "no_data")

    def test_legacy_aggregate_week_does_not_make_a_month(self):
        self.legacy({"2026-08-W4": {"reason": "legacy_aggregate", "approved": True}})
        self.put("2026-08-W4_trend.json", weekly("2026-08-W4", "trend", [art(f"집계 기사 제목 {i} 입니다", U + f"a{i}") for i in range(6)], [], "2026년 8월 1일 ~ 8월 31일"))
        self.assertEqual(self.monthly("2026-08")["status"], "no_data")

    def test_empty_domain_in_an_existing_month(self):
        self.wk("W3", n=6)
        life = self.monthly("2026-09")["lifestyle"]
        self.assertEqual((life["status"], life["counts"]["unique_articles"], life["completeness"]["missing_views"] == list(LIFESTYLE_KEYS), life["top_articles"]), ("empty", 0, True, []))
        self.assertIn("insufficient_sample", life["quality"]["warnings"])


class TestPurityAndRealData(FetchCase):
    def test_module_is_pure_and_does_not_sum_weekly_reports(self):
        tree = ast.parse((ROOT / "report_monthly.py").read_text(encoding="utf-8"))
        banned = {"socket", "ssl", "requests", "anthropic", "openai", "subprocess", "dotenv", "urllib.request", "http.client", "safe_fetch", "source_runner", "tempfile", "shutil", "ops_state"}
        for n in ast.walk(tree):
            mods = [a.name for a in n.names] if isinstance(n, ast.Import) else [n.module or ""] if isinstance(n, ast.ImportFrom) else []
            for m in mods:
                self.assertNotIn(m, banned)
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        self.assertFalse({"write_text", "write_bytes", "open", "mkdir", "environ", "getenv", "COLLECTION_ENABLED", "fetch", "SafeFetcher", "write_json_atomic",
                          "today", "now", "utcnow", "random", "build_weekly_reports"} & names)  # 주간 보고서 결과를 합산하지 않는다
        funcs = {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
        self.assertFalse({f for f in funcs if f.startswith(("render", "write", "save"))})  # P7-6 기능 없음

    def test_real_data_is_read_only_and_stable(self):
        res = ri.load_weekly_items(include_legacy_monthly=True)
        for month in ("2026-09", "2026-08", "2026-10", "2026-12", "2027-01"):
            for leg in (False, True):
                o = rm.build_monthly_reports(res.items, month, generated_on="2026-12-02", include_legacy_monthly=leg)
                json.dumps(o, ensure_ascii=False)
                self.assertEqual(o, rm.build_monthly_reports(res.items, month, generated_on="2026-12-02", include_legacy_monthly=leg))
        o = rm.build_monthly_reports(res.items, "2026-09")
        self.assertEqual(o["status"], "ok")
        weekly_sum = sum(rw.build_weekly_reports(res.items, lbl)["insight"]["counts"]["unique_articles"] for lbl in ("2026-09-W2", "2026-09-W3"))
        self.assertLessEqual(o["insight"]["counts"]["unique_articles"], weekly_sum)
        self.assertEqual((len(o["insight"]["views"]), len(o["lifestyle"]["views"])), (4, 10))
        self.assertEqual(o["insight"]["previous_month"]["found"], False)  # 2026-08은 월간 집계 주차뿐이라 시계열 데이터가 없다

    def test_safety_state_unchanged(self):
        import source_runner
        self.assertIs(source_runner.COLLECTION_ENABLED, False)
        self.assertEqual(json.loads((ROOT / "ops" / "source_registry.json").read_text("utf-8")), {"schema_version": 1, "sources": []})
        self.assertEqual(json.loads((ROOT / "ops" / "ai_policy.json").read_text("utf-8"))["ai_calls"], "blocked")


if __name__ == "__main__":
    unittest.main()
