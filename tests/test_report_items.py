"""P7-1 report_items 테스트: 통합 Item 어댑터와 주차→월 귀속.

Fixture는 임시 디렉터리에만 쓴다. 실제 `data/`는 읽기만 하며(호환성 확인), FetchCase가 소켓/DNS/subprocess를 막고
`data/ops/api` 해시가 테스트 전후 같음을 확인한다(원본 불변성).
"""

import ast
import hashlib
import json
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

import dates
import report_items as ri
import view_registry as vr
from lifestyle_schema import LIFESTYLE_KEYS
from tests.test_safe_fetch import FetchCase

ROOT = Path(__file__).resolve().parent.parent
D = date


def art(title, url="https://news.example.com/a", dt="2026-09-23", source="Src", **extra):
    row = {"title": title, "summary": f"{title} 요약", "source": source, "source_url": url, "date": dt}
    row = {k: v for k, v in row.items() if v is not None}
    row.update(extra)
    return row


def weekly(label, category, domestic, glob, range_label="2026년 9월 21일 ~ 9월 27일"):
    return {"week": label, "category": category, "range_label": range_label, "domestic": domestic, "global": glob}


class Case(FetchCase):
    def put(self, name, obj, raw=None):
        (self.dir / name).write_text(raw if raw is not None else json.dumps(obj, ensure_ascii=False), encoding="utf-8")

    def load(self, **kw):
        return ri.load_weekly_items(self.dir, self.dir / "legacy.json", **kw)

    def legacy(self, weeks):
        self.put("legacy.json", {"schema_version": 1, "weeks": weeks})


# ---------------------------------------------------------------------------
# 주차·날짜 계산
# ---------------------------------------------------------------------------


class TestWeekMath(unittest.TestCase):
    def test_label_dates_follow_nth_monday_rule(self):
        self.assertEqual(ri.label_week_dates("2026-09-W1"), (D(2026, 9, 7), D(2026, 9, 13)))
        self.assertEqual(ri.label_week_dates("2026-09-W2"), (D(2026, 9, 14), D(2026, 9, 20)))
        self.assertEqual(ri.label_week_dates("2026-09-W3"), (D(2026, 9, 21), D(2026, 9, 27)))
        self.assertEqual(ri.label_week_dates("2026-08-W5"), (D(2026, 8, 31), D(2026, 9, 6)))

    def test_label_with_no_such_week_or_garbage(self):
        for bad in ("2026-09-W5", "2026-09-W0", "2026-13-W1", "2026-9-W1", "x", None, 5, "2026-09-w1"):
            self.assertIsNone(ri.label_week_dates(bad), bad)

    def test_labels_from_dates_module_round_trip(self):
        d = D(2026, 1, 1)
        for i in range(0, 420):
            today = D.fromordinal(d.toordinal() + i)
            p = dates.get_last_completed_week_period(today)
            self.assertEqual(ri.label_week_dates(p.week_label), (p.start, p.end), (today, p.week_label))

    def test_parse_range_label(self):
        self.assertEqual(ri.parse_range_label("2026년 9월 8일 ~ 9월 14일"), (D(2026, 9, 8), D(2026, 9, 14)))
        self.assertEqual(ri.parse_range_label("2026년 12월 29일 ~ 1월 4일"), (D(2026, 12, 29), D(2027, 1, 4)))
        self.assertEqual(ri.parse_range_label("2026년 12월 29일 ~ 2027년 1월 4일"), (D(2026, 12, 29), D(2027, 1, 4)))
        self.assertEqual(ri.parse_range_label("2026년 8월 1일 ~ 8월 31일"), (D(2026, 8, 1), D(2026, 8, 31)))

    def test_parse_range_label_rejects_garbage(self):
        for bad in ("2026년 2월 30일 ~ 3월 1일", "2026년 9월 14일 ~ 9월 8일", "9월 8일 ~ 9월 14일", "", None, 5, "2026.09.08 ~ 09.14",
                    "2026년 9월 8일 ~ 2026년 13월 1일"):
            self.assertIsNone(ri.parse_range_label(bad), bad)

    def test_attribution_uses_the_sunday_month(self):
        cases = [
            (D(2026, 9, 21), D(2026, 9, 27), "2026-09"),
            (D(2026, 8, 31), D(2026, 9, 6), "2026-09"),  # 월요일은 8월이지만 일요일(9/6)이 9월
            (D(2026, 9, 28), D(2026, 10, 4), "2026-10"),
            (D(2026, 6, 29), D(2026, 7, 5), "2026-07"),
            (D(2026, 12, 28), D(2027, 1, 3), "2027-01"),  # 연말-연초
            (D(2026, 8, 24), D(2026, 8, 30), "2026-08"),
            (D(2026, 7, 27), D(2026, 8, 2), "2026-08"),  # 월요일은 7월, 일요일(8/2)이 8월
        ]
        for start, end, month in cases:
            sunday, got, issues = ri.attribution_for_range(start, end)
            self.assertEqual((got, issues), (month, ()), (start, end))
            self.assertEqual(sunday.isoweekday(), 7)

    def test_five_sunday_month_has_five_attributed_weeks(self):
        starts = [D(2026, 7, 27), D(2026, 8, 3), D(2026, 8, 10), D(2026, 8, 17), D(2026, 8, 24), D(2026, 8, 31)]
        months = [ri.attribution_for_range(s, D.fromordinal(s.toordinal() + 6))[1] for s in starts]
        self.assertEqual(months, ["2026-08"] * 5 + ["2026-09"])

    def test_nonstandard_ranges(self):
        sunday, month, issues = ri.attribution_for_range(D(2026, 9, 8), D(2026, 9, 14))  # 화~월
        self.assertEqual((sunday, month, issues), (D(2026, 9, 13), "2026-09", ("range_not_monday_to_sunday",)))
        self.assertEqual(ri.attribution_for_range(D(2026, 8, 1), D(2026, 8, 31)), (None, None, ("range_not_a_week",)))
        self.assertEqual(ri.attribution_for_range(D(2026, 9, 21), D(2026, 9, 23)), (None, None, ("no_sunday_in_range",)))
        self.assertEqual(ri.attribution_for_range(D(2026, 9, 27), D(2026, 9, 27))[1], "2026-09")  # 일요일 하루

    def test_nonstandard_range_uses_the_sunday_not_the_end_date(self):
        sunday, month, issues = ri.attribution_for_range(D(2026, 8, 26), D(2026, 9, 1))  # 수~화, 일요일은 8/30
        self.assertEqual((sunday, month), (D(2026, 8, 30), "2026-08"))
        self.assertEqual(issues, ("range_not_monday_to_sunday",))
        sunday, month, _ = ri.attribution_for_range(D(2026, 9, 2), D(2026, 9, 8))  # 수~화, 일요일은 9/6
        self.assertEqual(month, "2026-09")
        sunday, month, _ = ri.attribution_for_range(D(2026, 8, 29), D(2026, 9, 4))  # 토~금, 일요일은 8/30
        self.assertEqual(month, "2026-08")

    def test_legacy_aggregate_is_excluded_even_when_the_range_looks_like_a_week(self):
        w = ri.week_info("2026-09-W3", "2026년 9월 21일 ~ 9월 27일", {"2026-09-W3": {"reason": "legacy_aggregate"}})
        self.assertEqual((w.attribution_month, w.series_eligible, w.approved_exception), ("2026-09", False, True))

    def test_week_info_prefers_actual_dates_and_records_conflict(self):
        w = ri.week_info("2026-09-W2", "2026년 9월 8일 ~ 9월 14일")
        self.assertEqual((w.start, w.end, w.sunday, w.attribution_month, w.basis), (D(2026, 9, 8), D(2026, 9, 14), D(2026, 9, 13), "2026-09", "range"))
        self.assertEqual((w.label_start, w.label_end), (D(2026, 9, 14), D(2026, 9, 20)))
        self.assertIn("label_date_conflict", w.issues)
        self.assertFalse(w.approved_exception)
        self.assertTrue(w.series_eligible)

    def test_label_month_differs_from_actual_attribution(self):
        w = ri.week_info("2026-08-W5", "2026년 8월 31일 ~ 9월 6일")
        self.assertEqual(w.attribution_month, "2026-09")
        self.assertIn("month_differs_from_label", w.issues)
        self.assertNotIn("label_date_conflict", w.issues)
        w = ri.week_info("2026-09-W1", "2026년 8월 31일 ~ 9월 6일")  # 라벨 날짜와 다르다
        self.assertIn("label_date_conflict", w.issues)

    def test_week_info_clean_case_has_no_issues(self):
        w = ri.week_info("2026-09-W3", "2026년 9월 21일 ~ 9월 27일")
        self.assertEqual((w.issues, w.series_eligible, w.approved_exception, w.legacy_reason), ((), True, False, None))

    def test_legacy_exceptions_are_respected(self):
        legacy = {"2026-09-W2": {"reason": "legacy_label_conflict"}, "2026-08-W4": {"reason": "legacy_aggregate"}}
        w = ri.week_info("2026-09-W2", "2026년 9월 8일 ~ 9월 14일", legacy)
        self.assertTrue(w.approved_exception and w.series_eligible)
        self.assertEqual(w.legacy_reason, "legacy_label_conflict")
        self.assertIn("label_date_conflict", w.issues)  # 승인되어도 불일치 사실은 남긴다
        agg = ri.week_info("2026-08-W4", "2026년 8월 1일 ~ 8월 31일", legacy)
        self.assertEqual((agg.attribution_month, agg.series_eligible, agg.approved_exception), (None, False, True))
        self.assertIn("legacy_aggregate_excluded_from_series", agg.issues)
        self.assertIn("range_not_a_week", agg.issues)

    def test_unreadable_range_falls_back_to_label_and_says_so(self):
        for rl in (None, "", "garbage"):
            w = ri.week_info("2026-09-W3", rl)
            self.assertEqual((w.basis, w.attribution_month, w.start), ("label", "2026-09", D(2026, 9, 21)))
            self.assertIn("attribution_from_label", w.issues)
        w = ri.week_info("2026-09-W3", None)
        self.assertIn("range_label_missing", w.issues)
        self.assertIn("range_label_unparsed", ri.week_info("2026-09-W3", "garbage").issues)

    def test_nothing_usable_means_no_attribution(self):
        w = ri.week_info("bogus", "garbage")
        self.assertEqual((w.basis, w.attribution_month, w.series_eligible), ("none", None, False))
        w = ri.week_info("2026-09-W5", None)  # 그 달에 없는 주 + 날짜 없음
        self.assertEqual((w.basis, w.attribution_month), ("none", None))

    def test_monthly_file_week(self):
        w = ri.monthly_file_week("2026-08")
        self.assertEqual((w.attribution_month, w.basis, w.series_eligible, w.label), ("2026-08", "monthly_file", False, None))
        self.assertEqual(ri.monthly_file_week("2026-13").attribution_month, None)


# ---------------------------------------------------------------------------
# 어댑터: 4가지 주거 구조 + 라이프스타일 10개
# ---------------------------------------------------------------------------


def facility_payload(label="2026-09-W3"):
    def grp(prefix):
        return {"popular": [{"name": f"{prefix} 인기1", "trend": "지속 강세", "summary": "요약", "source_url": "https://news.example.com/f1"}],
                "emerging": [{"name": f"{prefix} 신규1", "trend": "신규", "summary": "요약", "source_url": "https://news.example.com/f2"}]}
    return {"week": label, "category": "facility", "range_label": "2026년 9월 21일 ~ 9월 27일", "domestic": grp("국내"), "global": grp("해외")}


class TestAdapterShapes(Case):
    def setUp(self):
        super().setUp()
        L = "2026-09-W3"
        self.put(f"{L}_trend.json", weekly(L, "trend", [art("트렌드 국내 하나", "https://n.example.com/t1")], [art("트렌드 해외 하나", "https://n.example.com/t2")]))
        self.put(f"{L}_amenity.json", weekly(L, "amenity", [{"title": "어메니티 국내", "summary": "요약", "facility_type": "서비스", "source": "S", "source_url": "https://n.example.com/a1"}],
                                             [{"title": "어메니티 해외", "summary": "요약", "facility_type": "운영", "source": "S", "source_url": "https://n.example.com/a2"}]))
        self.put(f"{L}_facility.json", facility_payload(L))
        self.put(f"{L}_global_case.json", weekly(L, "global_case", [{"project": "프로젝트 국내", "location": "서울", "developer": "시행사", "summary": "요약", "highlight": "핵심", "source_url": "https://n.example.com/g1"}],
                                                 [{"project": "프로젝트 해외", "location": "두바이", "developer": "개발사", "summary": "요약", "highlight": "핵심", "source_url": "https://n.example.com/g2"}]))
        for i, key in enumerate(LIFESTYLE_KEYS):
            self.put(f"{L}_{key}.json", weekly(L, key, [art(f"{key} 국내", f"https://n.example.com/l{i}a")], [art(f"{key} 해외", f"https://n.example.com/l{i}b")]))
        self.res = self.load()

    def test_all_14_categories_load_with_registry_names_and_order(self):
        reg = vr.get_registry()
        cats = []
        for it in self.res.items:
            if it.category not in cats:
                cats.append(it.category)
        self.assertEqual(set(cats), {v.id for v in reg.views})
        self.assertEqual(len(cats), 14)
        for it in self.res.items:
            self.assertEqual(it.category_label, reg.by_id(it.category).label)
            self.assertEqual(it.domain, "insight" if reg.by_id(it.category).domain == "housing" else "lifestyle")
        # 로드 순서는 파일명 순(결정적)이다. 표시 순서(주거 4 → 라이프스타일 10, 기존 순서)는 View Registry가 정한다.
        self.assertEqual([v.id for v in reg.views if v.domain == "lifestyle"], list(LIFESTYLE_KEYS))

    def test_schema_kinds_and_titles(self):
        by = {i.title: i for i in self.res.items}
        self.assertEqual(by["트렌드 국내 하나"].schema_kind, "article")
        self.assertEqual(by["어메니티 국내"].schema_kind, "amenity")
        self.assertEqual(by["어메니티 국내"].facility_type, "서비스")
        self.assertEqual(by["국내 인기1"].schema_kind, "facility")
        self.assertEqual((by["국내 인기1"].group, by["국내 신규1"].group), ("popular", "emerging"))
        self.assertEqual(by["국내 인기1"].trend_label, "지속 강세")
        gc = by["프로젝트 해외"]
        self.assertEqual((gc.schema_kind, gc.location, gc.developer, gc.highlight), ("global_case", "두바이", "개발사", "핵심"))
        for key in LIFESTYLE_KEYS:
            self.assertEqual(by[f"{key} 국내"].schema_kind, "article")

    def test_declared_region_comes_only_from_the_file_bucket(self):
        for it in self.res.items:
            self.assertEqual(it.declared_region, {"domestic": "domestic", "global": "overseas"}[it.bucket])

    def test_item_counts_per_file(self):
        self.assertEqual(len(self.res.items), 2 * 14 + 2)  # 14개 카테고리 × (국내 1 + 해외 1) + facility 4개 중 추가 2
        self.assertEqual(len([i for i in self.res.items if i.category == "facility"]), 4)
        self.assertEqual(self.res.problems, ())

    def test_traceability(self):
        refs = [i.ref for i in self.res.items]
        self.assertEqual(len(refs), len(set(refs)))
        self.assertEqual(len({i.item_id for i in self.res.items}), len(refs))
        it = next(i for i in self.res.items if i.title == "국내 신규1")
        self.assertEqual((it.source_file, it.bucket, it.group, it.index), ("2026-09-W3_facility.json", "domestic", "emerging", 0))
        self.assertEqual(it.ref, "2026-09-W3_facility.json#domestic.emerging[0]")
        raw = json.loads((self.dir / it.source_file).read_text(encoding="utf-8"))["domestic"]["emerging"][0]
        self.assertEqual(it.content_sha256, hashlib.sha256(json.dumps(raw, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest())

    def test_no_invented_fields(self):
        facility = next(i for i in self.res.items if i.title == "국내 인기1")
        self.assertIsNone(facility.source)
        self.assertIsNone(facility.date_raw)
        self.assertIsNone(facility.published)
        self.assertEqual(facility.date_status, "missing")
        for name in ("tags", "views", "region"):
            self.assertFalse(hasattr(facility, name), name)
        self.assertNotIn("missing_date", facility.issues)  # facility 형태에는 원래 date가 없다

    def test_item_to_dict_is_json_serialisable(self):
        d = ri.item_to_dict(next(i for i in self.res.items if i.category == "trend"))
        json.dumps(d, ensure_ascii=False)
        self.assertEqual(d["week"]["attribution_month"], "2026-09")
        self.assertEqual(d["published"], "2026-09-23")

    def test_load_is_deterministic(self):
        self.assertEqual(self.load(), self.res)


# ---------------------------------------------------------------------------
# 누락·손상·빈 데이터·중복·날짜
# ---------------------------------------------------------------------------


class TestDefectiveData(Case):
    L = "2026-09-W3"

    def one(self, payload=None, raw=None, category="trend", name=None):
        self.put(name or f"{self.L}_{category}.json", payload, raw)
        return self.load()

    def codes(self, res):
        return [p.code for p in res.problems]

    def test_empty_lists_are_fine(self):
        res = self.one(weekly(self.L, "trend", [], []))
        self.assertEqual((res.items, res.problems), ((), ()))
        self.assertEqual(res.files[0].item_count, 0)

    def test_missing_buckets_are_reported_not_invented(self):
        res = self.one({"week": self.L, "category": "trend", "range_label": "2026년 9월 21일 ~ 9월 27일"})
        self.assertEqual(self.codes(res), ["bucket_missing", "bucket_missing"])
        self.assertEqual(res.items, ())

    def test_bucket_with_wrong_type(self):
        res = self.one(weekly(self.L, "trend", "oops", {"a": 1}))
        self.assertEqual(self.codes(res), ["bucket_invalid", "bucket_invalid"])

    def test_missing_or_blank_titles_are_skipped_and_counted(self):
        rows = [art("정상 제목 하나"), {"summary": "제목 없음", "source_url": "https://n.example.com/x"}, {"title": "   "}, {"title": 123}, "문자열", None]
        res = self.one(weekly(self.L, "trend", rows, []))
        self.assertEqual([i.title for i in res.items], ["정상 제목 하나"])
        self.assertEqual(res.files[0].skipped_items, 5)
        self.assertEqual(sorted(self.codes(res)), ["item_not_object", "item_not_object", "item_skipped_missing_title", "item_skipped_missing_title", "item_skipped_missing_title"])

    def test_missing_expected_fields_become_issues_only(self):
        res = self.one(weekly(self.L, "trend", [{"title": "필드 없는 기사"}], []))
        (it,) = res.items
        self.assertEqual((it.summary, it.source, it.source_url, it.date_raw, it.published), (None, None, None, None, None))
        self.assertEqual(set(it.issues), {"missing_source", "missing_source_url", "missing_date", "missing_summary"})

    def test_non_http_url_is_flagged_not_changed(self):
        res = self.one(weekly(self.L, "trend", [art("이상한 주소 기사", url="ftp://x.example.com/a")], []))
        self.assertEqual(res.items[0].source_url, "ftp://x.example.com/a")
        self.assertIn("source_url_not_http", res.items[0].issues)

    def test_facility_group_problems(self):
        payload = facility_payload(self.L)
        del payload["domestic"]["emerging"]
        payload["global"]["extra_group"] = []
        res = self.one(payload, category="facility")
        self.assertIn("group_missing", self.codes(res))
        self.assertIn("unknown_group", self.codes(res))
        self.assertEqual(len(res.items), 3)
        res = self.one({**facility_payload(self.L), "domestic": []}, category="facility")
        self.assertIn("bucket_invalid", self.codes(res))

    def test_corrupt_files(self):
        cases = {
            "truncated": '{"week": "2026-09-W3", "category": "trend", "domestic": [',
            "empty": "",
            "duplicate_key": '{"week": "2026-09-W3", "week": "2026-09-W3", "category": "trend", "domestic": [], "global": []}',
            "nan": '{"week": "2026-09-W3", "category": "trend", "domestic": [], "global": [], "x": NaN}',
            "binary": "\x00\x01\x02",
        }
        for tag, raw in cases.items():
            res = self.one(raw=raw)
            self.assertEqual(self.codes(res), ["json_invalid"], tag)
            self.assertEqual(res.items, ())

    def test_non_object_payload(self):
        for raw in ("[]", '"x"', "5", "null"):
            res = self.one(raw=raw)
            self.assertEqual(self.codes(res), ["json_invalid"], raw)  # 엄격 로더가 객체가 아닌 JSON을 거부한다

    def test_oversized_file(self):
        with mock.patch.object(ri, "MAX_FILE_BYTES", 50):
            res = self.one(weekly(self.L, "trend", [art("정상 제목 하나")], []))
        self.assertEqual(self.codes(res), ["file_too_large"])

    def test_week_and_category_must_match_the_file_name(self):
        res = self.one(weekly("2026-09-W2", "trend", [art("정상 제목 하나")], []))
        self.assertEqual(self.codes(res), ["week_mismatch"])
        self.assertEqual(res.items, ())
        res = self.one(weekly(self.L, "amenity", [art("정상 제목 하나")], []))
        self.assertEqual(self.codes(res), ["category_mismatch"])
        self.assertEqual(res.items, ())

    def test_unknown_category_and_foreign_files(self):
        self.put(f"{self.L}_bogus.json", weekly(self.L, "bogus", [], []))
        self.put("insight_index.json", {"weeks": []})
        self.put("notes.json", {})
        self.put("2026-09_monthly.json", {"status": "published"})
        res = self.load()
        self.assertEqual([p.code for p in res.problems], ["unknown_category"])
        self.assertEqual(set(res.ignored), {"insight_index.json", "notes.json", "2026-09_monthly.json"})

    def test_missing_data_dir(self):
        res = ri.load_weekly_items(self.dir / "nope", None)
        self.assertEqual((res.items, [p.code for p in res.problems]), ((), ["data_dir_unreadable"]))

    def test_exact_duplicates_are_marked_not_removed(self):
        row = art("같은 기사 제목입니다", "https://n.example.com/d")
        res = self.one(weekly(self.L, "trend", [row, dict(row)], [dict(row)]))
        self.assertEqual(len(res.items), 3)
        self.assertEqual([i.duplicate_of for i in res.items], [None, res.items[0].ref, res.items[0].ref])
        self.assertTrue(all("duplicate_in_file" in i.issues for i in res.items[1:]))

    def test_same_url_and_title_is_a_duplicate_even_if_other_fields_differ(self):
        a, b = art("같은 기사 제목입니다", "https://n.example.com/d"), art("같은  기사 제목입니다", "https://n.example.com/d", dt="2026-09-24")
        res = self.one(weekly(self.L, "trend", [a], [b]))
        self.assertEqual(res.items[1].duplicate_of, res.items[0].ref)

    def test_same_url_with_different_titles_is_not_a_duplicate(self):
        a, b = art("시설 하나의 이름", "https://n.example.com/s"), art("시설 둘의 이름", "https://n.example.com/s")
        res = self.one(weekly(self.L, "trend", [a, b], []))
        self.assertEqual([i.duplicate_of for i in res.items], [None, None])
        self.assertIn("shared_source_url", res.items[1].issues)

    def test_duplicates_are_not_matched_across_files(self):
        row = art("같은 기사 제목입니다", "https://n.example.com/d")
        self.put("2026-09-W3_trend.json", weekly(self.L, "trend", [row], []))
        self.put("2026-09-W3_wellness.json", weekly(self.L, "wellness", [row], []))
        res = self.load()
        self.assertEqual([i.duplicate_of for i in res.items], [None, None])  # 복수 분류 후보는 지우지 않는다(P7-2의 몫)

    def test_date_handling(self):
        rows = [art("날짜 정상 기사", dt="2026-09-23"), art("점 구분 날짜 기사", dt="2026.9.24"), art("모호한 날짜 기사", dt="9/23/2026"),
                art("날짜 없는 기사입니다", dt=None), art("빈 날짜 기사입니다", dt="  "), art("숫자 날짜 기사입니다", dt=20260923),
                art("문장 속 날짜 기사입니다", dt="보도 2026-09-23 기준 상황")]
        res = self.one(weekly(self.L, "trend", rows, []))
        got = {i.title: (i.date_status, i.published) for i in res.items}
        self.assertEqual(got["날짜 정상 기사"], ("ok", D(2026, 9, 23)))
        self.assertEqual(got["점 구분 날짜 기사"], ("ok", D(2026, 9, 24)))
        self.assertEqual(got["모호한 날짜 기사"], ("unparsed", None))
        self.assertEqual(got["날짜 없는 기사입니다"], ("missing", None))
        self.assertEqual(got["빈 날짜 기사입니다"], ("missing", None))
        self.assertEqual(got["숫자 날짜 기사입니다"], ("unparsed", None))
        self.assertEqual(got["문장 속 날짜 기사입니다"], ("low_confidence", None))
        by = {i.title: i for i in res.items}
        self.assertEqual(by["모호한 날짜 기사"].date_raw, "9/23/2026")  # 원문은 그대로 보존
        self.assertIn("date_unparsed", by["모호한 날짜 기사"].issues)
        self.assertIn("missing_date", by["날짜 없는 기사입니다"].issues)
        self.assertIsNone(by["날짜 없는 기사입니다"].published)

    def test_date_does_not_drive_week_or_month(self):
        row = art("다른 달 날짜 기사", dt="2026-12-25")
        res = self.one(weekly(self.L, "trend", [row], []))
        self.assertEqual(res.items[0].attribution_month, "2026-09")


# ---------------------------------------------------------------------------
# 예외 주차·월 귀속·구형 월간
# ---------------------------------------------------------------------------


class TestWeeksAndLegacy(Case):
    def test_legacy_registry_states(self):
        self.assertEqual(ri.load_legacy_weeks(self.dir / "missing.json"), ({}, None))
        self.put("bad.json", None, raw="{broken")
        self.assertEqual(ri.load_legacy_weeks(self.dir / "bad.json"), ({}, "legacy_registry_invalid"))
        self.put("shape.json", {"weeks": []})
        self.assertEqual(ri.load_legacy_weeks(self.dir / "shape.json"), ({}, "legacy_registry_invalid"))
        self.legacy({"2026-09-W2": {"reason": "legacy_label_conflict", "approved": True}, "2026-08-W4": {"reason": "legacy_aggregate", "approved": False},
                     "bad label": {"approved": True}, "2026-09-W9": "x"})
        reg, code = ri.load_legacy_weeks(self.dir / "legacy.json")
        self.assertEqual((reg, code), ({"2026-09-W2": {"reason": "legacy_label_conflict"}}, None))

    def test_corrupt_legacy_registry_is_reported_and_exceptions_are_not_assumed(self):
        self.put("legacy.json", None, raw="{broken")
        self.put("2026-08-W4_trend.json", weekly("2026-08-W4", "trend", [art("월간 집계 기사 제목")], [], "2026년 8월 1일 ~ 8월 31일"))
        res = self.load()
        self.assertIn("legacy_registry_invalid", [p.code for p in res.problems])
        self.assertFalse(res.items[0].series_eligible)  # 날짜가 한 주가 아니므로 귀속 불가(승인 없이도 시계열 제외)
        self.assertIsNone(res.items[0].attribution_month)

    def test_approved_exception_weeks(self):
        self.legacy({"2026-08-W4": {"reason": "legacy_aggregate", "approved": True}, "2026-09-W2": {"reason": "legacy_label_conflict", "approved": True}})
        self.put("2026-08-W4_trend.json", weekly("2026-08-W4", "trend", [art("월간 집계 기사 제목")], [], "2026년 8월 1일 ~ 8월 31일"))
        self.put("2026-09-W2_trend.json", weekly("2026-09-W2", "trend", [art("라벨 충돌 주간 기사")], [], "2026년 9월 8일 ~ 9월 14일"))
        res = self.load()
        agg, conflict = res.items
        self.assertEqual((agg.series_eligible, agg.week.approved_exception, agg.week.legacy_reason), (False, True, "legacy_aggregate"))
        self.assertEqual(len(res.items), 2)  # 제외는 시계열 사용 여부일 뿐 항목은 읽는다
        self.assertEqual((conflict.series_eligible, conflict.attribution_month, conflict.week.approved_exception), (True, "2026-09", True))
        self.assertIn("label_date_conflict", conflict.week.issues)
        self.assertEqual(ri.month_weeks(res.files, "2026-09"), (("2026-09-W2", D(2026, 9, 8)),))
        self.assertEqual(ri.month_weeks(res.files, "2026-08"), ())

    def test_unapproved_conflict_still_uses_actual_dates_and_is_visible(self):
        self.put("2026-09-W2_trend.json", weekly("2026-09-W2", "trend", [art("라벨 충돌 주간 기사")], [], "2026년 9월 8일 ~ 9월 14일"))
        (it,) = self.load().items
        self.assertEqual((it.attribution_month, it.week.approved_exception), ("2026-09", False))
        self.assertIn("label_date_conflict", it.week.issues)

    def test_five_week_month_and_boundary_weeks(self):
        ranges = {"2026-07-W4": "2026년 7월 27일 ~ 8월 2일", "2026-08-W1": "2026년 8월 3일 ~ 8월 9일", "2026-08-W2": "2026년 8월 10일 ~ 8월 16일",
                  "2026-08-W3": "2026년 8월 17일 ~ 8월 23일", "2026-08-W4": "2026년 8월 24일 ~ 8월 30일", "2026-08-W5": "2026년 8월 31일 ~ 9월 6일"}
        for label, rng in ranges.items():
            self.put(f"{label}_trend.json", weekly(label, "trend", [art(f"{label} 기사 제목 입니다", f"https://n.example.com/{label}")], [], rng))
        res = self.load()
        aug = ri.month_weeks(res.files, "2026-08")
        self.assertEqual([label for label, _ in aug], ["2026-07-W4", "2026-08-W1", "2026-08-W2", "2026-08-W3", "2026-08-W4"])
        self.assertEqual([label for label, _ in ri.month_weeks(res.files, "2026-09")], ["2026-08-W5"])
        self.assertEqual(len(ri.items_for_month(res.items, "2026-08")), 5)
        self.assertEqual(len(ri.items_for_month(res.items, "2026-09")), 1)
        self.assertEqual(ri.items_for_month(res.items, "2026-07"), ())
        w5 = next(i for i in res.items if i.source_file.startswith("2026-08-W5"))
        self.assertEqual((w5.week.sunday, w5.week.attribution_month), (D(2026, 9, 6), "2026-09"))
        self.assertIn("month_differs_from_label", w5.week.issues)

    def test_year_boundary(self):
        self.put("2026-12-W4_trend.json", weekly("2026-12-W4", "trend", [art("연말 기사 제목 입니다")], [], "2026년 12월 28일 ~ 2027년 1월 3일"))
        (it,) = self.load().items
        self.assertEqual((it.attribution_month, it.week.start, it.week.end), ("2027-01", D(2026, 12, 28), D(2027, 1, 3)))

    def test_legacy_monthly_files_are_opt_in_and_not_series(self):
        self.put("2026-08_global_case.json", {"market_overview": "x", "deals": [
            {"project": "AMAALA", "region": "사우디아라비아 홍해", "news": "뉴스 요약", "source_url": "https://n.example.com/m1", "image_url": "x"},
            {"project": "푼타 카시케", "region": "코스타리카", "news": "뉴스 요약 둘"}, {"news": "제목 없음"}, "문자열"]})
        self.put("2026-08_monthly.json", {"status": "published", "source_weeks": ["2026-08-W4"], "trend": {}, "listings": {},
                                          "amenity": {"items": [{"name": "월간 어메니티", "description": "설명", "region": "domestic", "facility_type": "서비스"}]},
                                          "facility": {"items": [{"name": "월간 시설", "description": "설명", "region": "overseas", "trend": "신규"}, {"name": "지역 불명", "description": "설명", "region": "mars"}]}})
        self.put("2026-09_monthly.json", {"status": "in_progress", "amenity": {"items": [{"name": "(placeholder)", "description": "(placeholder)", "region": "domestic"}]}})
        self.put("2026-10_monthly.json", {"month": "2026-10", "status": "coming_soon"})
        self.assertEqual(self.load().items, ())  # 기본값은 읽지 않는다
        res = self.load(include_legacy_monthly=True)
        by = {i.title: i for i in res.items}
        self.assertEqual(set(by), {"AMAALA", "푼타 카시케", "월간 어메니티", "월간 시설", "지역 불명"})
        gc = by["AMAALA"]
        self.assertEqual((gc.schema_kind, gc.category, gc.region_text, gc.declared_region, gc.summary), ("legacy_monthly_global_case", "global_case", "사우디아라비아 홍해", None, "뉴스 요약"))
        self.assertEqual(by["푼타 카시케"].declared_region, None)  # 자유 서술 지역은 해석하지 않는다
        self.assertEqual((by["월간 어메니티"].declared_region, by["월간 시설"].declared_region, by["지역 불명"].declared_region), ("domestic", "overseas", None))
        self.assertEqual((by["월간 시설"].trend_label, by["월간 어메니티"].facility_type), ("신규", "서비스"))
        for it in res.items:
            self.assertEqual((it.attribution_month, it.series_eligible, it.week.basis), ("2026-08", False, "monthly_file"))
        self.assertEqual(by["월간 어메니티"].derived_from_weeks, ("2026-08-W4",))
        codes = [(p.file, p.code) for p in res.problems]
        self.assertIn(("2026-09_monthly.json", "not_published"), codes)
        self.assertIn(("2026-10_monthly.json", "not_published"), codes)
        self.assertIn(("2026-08_monthly.json", "section_not_adapted"), codes)
        self.assertEqual(sum(1 for c in codes if c == ("2026-08_global_case.json", "item_skipped_missing_title")), 1)
        self.assertEqual(ri.items_for_month(res.items, "2026-08"), ())  # 주간 시계열에 섞이지 않는다

    def test_legacy_monthly_corrupt_and_shape_errors(self):
        self.put("2026-08_global_case.json", None, raw="{x")
        self.put("2026-09_global_case.json", {"market_overview": "x"})
        self.put("2026-07_monthly.json", ["x"])
        res = self.load(include_legacy_monthly=True)
        self.assertEqual(sorted(p.code for p in res.problems), ["deals_missing", "json_invalid", "json_invalid"])
        self.assertEqual(res.items, ())


# ---------------------------------------------------------------------------
# 실제 데이터 호환성(읽기 전용) + 원본 불변성 + 안전
# ---------------------------------------------------------------------------


class TestRealDataAndSafety(FetchCase):
    def test_real_weekly_data_loads_without_problems_and_is_not_modified(self):
        res = ri.load_weekly_items()
        self.assertTrue(res.items)
        self.assertEqual([p for p in res.problems], [])
        cats = {i.category for i in res.items}
        self.assertTrue({v.id for v in vr.get_registry().views} <= cats)  # 14개 분류 모두 최소 한 주 이상 존재
        w3 = [i for i in res.items if i.week.label == "2026-09-W3"]
        self.assertTrue(w3 and all(i.series_eligible and i.attribution_month == "2026-09" for i in w3))
        w2 = [i for i in res.items if i.week.label == "2026-09-W2"]
        self.assertTrue(w2 and all(i.week.approved_exception and "label_date_conflict" in i.week.issues for i in w2))
        w4 = [i for i in res.items if i.week.label == "2026-08-W4"]
        self.assertTrue(w4 and all((not i.series_eligible) and i.week.legacy_reason == "legacy_aggregate" for i in w4))
        self.assertIn("insight_index.json", res.ignored)
        # 실제 데이터에는 없는 필드를 만들지 않는다
        for i in res.items:
            if i.category in ("amenity", "facility", "global_case"):
                self.assertIsNone(i.published)

    def test_real_legacy_monthly_is_readable(self):
        res = ri.load_weekly_items(include_legacy_monthly=True)
        legacy = [i for i in res.items if i.schema_kind.startswith("legacy_monthly_")]
        self.assertTrue(legacy)
        self.assertTrue(all(not i.series_eligible and i.week.basis == "monthly_file" for i in legacy))

    def test_module_never_writes_or_touches_network_ai_env(self):
        src = (ROOT / "report_items.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        banned_mods = {"socket", "ssl", "requests", "anthropic", "openai", "subprocess", "dotenv", "urllib.request", "http.client", "safe_fetch",
                       "source_runner", "tempfile", "shutil"}
        for n in ast.walk(tree):
            mods = [a.name for a in n.names] if isinstance(n, ast.Import) else [n.module or ""] if isinstance(n, ast.ImportFrom) else []
            for m in mods:
                self.assertNotIn(m, banned_mods, m)
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        self.assertFalse({"write_text", "write_bytes", "open", "unlink", "rename", "replace", "rmdir", "mkdir", "remove", "environ", "getenv",
                          "COLLECTION_ENABLED", "fetch", "SafeFetcher", "run_collection", "write_json_atomic"} & names)

    def test_p5_p6_state_unchanged(self):
        import source_runner
        self.assertIs(source_runner.COLLECTION_ENABLED, False)
        self.assertEqual(json.loads((ROOT / "ops" / "source_registry.json").read_text("utf-8")), {"schema_version": 1, "sources": []})
        self.assertEqual(json.loads((ROOT / "ops" / "ai_policy.json").read_text("utf-8"))["ai_calls"], "blocked")
        self.assertEqual(len(vr.get_registry().views), 14)

    def test_fixture_directory_is_not_modified_by_loading(self):
        d = self.dir / "fx"
        d.mkdir()
        (d / "2026-09-W3_trend.json").write_text(json.dumps(weekly("2026-09-W3", "trend", [art("정상 제목 하나")], []), ensure_ascii=False), encoding="utf-8")
        (d / "legacy.json").write_text(json.dumps({"weeks": {}}), encoding="utf-8")
        before = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in d.iterdir()}
        ri.load_weekly_items(d, d / "legacy.json", include_legacy_monthly=True)
        after = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in d.iterdir()}
        self.assertEqual(before, after)
        self.assertEqual(sorted(p.name for p in d.iterdir()), sorted(before))


if __name__ == "__main__":
    unittest.main()
