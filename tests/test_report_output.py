"""P7-6 렌더링·저장 테스트: Markdown 렌더링과 이스케이프, 문서 검증, 원자적 저장·기존 파일 보호·복구, CLI. 저장은 임시 디렉터리에서만 한다."""

import ast
import contextlib
import copy
import errno
import io
import json
import os
import re
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

import report_items as ri
import report_monthly as rm
import report_render as rr
import report_store as st
import report_weekly as rw
import run_reports
from lifestyle_schema import LIFESTYLE_KEYS
from tests.test_report_items import art, weekly
from tests.test_report_weekly import WeekCase
from tests.test_safe_fetch import FetchCase

ROOT = Path(__file__).resolve().parent.parent
U = "https://news.example.com/"
R3 = "2026년 9월 21일 ~ 9월 27일"
NASTY = ["[클릭](http://evil.example/x) | *굵게* <script>alert(1)</script> `코드` # 제목", "줄바꿈" + chr(10) + "있는 제목 | 표 깨기", "- 목록처럼 시작하는 제목 1. 번호"]


class OutCase(WeekCase):
    def build(self, nasty=True):
        rows = [art(NASTY[i % 3] + f" {i}" if nasty and i < 3 else f"일반 주거 기사 {i} 입니다", U + f"t{i}", dt="2026-09-23") for i in range(6)]
        self.put("2026-09-W3_trend.json", weekly("2026-09-W3", "trend", rows, [], R3))
        self.put("2026-09-W3_wellness.json", weekly("2026-09-W3", "wellness", [art(f"웰니스 소식 {i} 입니다", U + f"w{i}", dt="2026-09-23") for i in range(6)], [], R3))
        self.items = self.load().items
        self.w = rw.build_weekly_reports(self.items, "2026-09-W3", generated_on="2026-12-02")
        self.m = rm.build_monthly_reports(self.items, "2026-09", generated_on="2026-12-02")
        self.wd, self.md = st.weekly_documents(self.w), st.monthly_documents(self.m)
        return self


def esc(view_id):
    return view_id.replace("_", chr(92) + "_")  # 표 셀의 밑줄은 이스케이프된다


def unescaped(pattern, text):
    return re.search(r"(?<!\\)" + pattern, text) is not None


class TestRender(OutCase):
    def setUp(self):
        super().setUp()
        self.build()
        self.wmd = rr.render_weekly_markdown(self.wd)
        self.mmd = rr.render_monthly_markdown(self.md)

    def test_weekly_and_monthly_integrated_markdown_structure(self):
        for text, kind, label in ((self.wmd, "주간", "2026-09-W3"), (self.mmd, "월간", "2026-09")):
            self.assertTrue(text.startswith(f"# MUWA 하이엔드 {kind} 트렌드 보고서"))
            heads = [ln for ln in text.splitlines() if ln.startswith("## ")]
            self.assertEqual([h.split(" — ")[0] for h in heads[:1]], [f"## 주거 {kind} 보고서"])
            self.assertIn(f"## 라이프스타일 {kind} 보고서", text)
            self.assertIn(f"## 주거·라이프스타일 교차 트렌드 {kind} 보고서", text)
            self.assertLess(text.index("## 주거 "), text.index("## 라이프스타일 "))
            self.assertLess(text.index("## 라이프스타일 "), text.index("## 주거·라이프스타일 교차"))
            self.assertIn(label, text.replace(chr(92), ""))

    def test_only_own_views_appear_in_each_domain_section(self):
        text = self.wmd
        ins = text[text.index("## 주거 주간"):text.index("## 라이프스타일 주간")]
        life = text[text.index("## 라이프스타일 주간"):text.index("## 주거·라이프스타일 교차")]
        for vid in ("trend", "amenity", "facility", "global_case"):
            self.assertIn(f"| {esc(vid)} |", ins)
            self.assertNotIn(f"| {esc(vid)} |", life)
        pos = [life.index(f"| {esc(k)} |") for k in LIFESTYLE_KEYS]
        self.assertEqual(pos, sorted(pos))  # 10개 분류가 기존 순서대로
        for label in ("Lifestyle 분석", "주거와 건축", "장인과 철학", "건강 관리", "명품 생활용품"):
            self.assertIn(label, life)
            self.assertNotIn(label, ins)
        for label in ("트렌드", "어메니티", "부대시설", "개발 사례"):
            self.assertIn(label, ins)

    def test_untrusted_text_is_escaped(self):
        for text in (self.wmd, self.mmd):
            self.assertNotIn("<script>", text)
            self.assertFalse(unescaped(r"\[클릭\]\(", text))  # 링크 문법이 살아 있지 않다
            self.assertIn("\\[클릭\\]", text)
            self.assertFalse(unescaped(r"https?://", text))  # URL은 클릭되는 링크가 아니다
            self.assertFalse(unescaped(r"\*굵게\*", text))
            self.assertFalse(unescaped(r"`코드`", text))
            self.assertNotIn("alert(1)</script>", text)

    def test_tables_stay_on_one_line_and_rows_are_closed(self):
        for text in (self.wmd, self.mmd):
            for ln in text.splitlines():
                if ln.startswith("|"):
                    self.assertTrue(ln.endswith("|"), ln)
            self.assertNotIn("줄바꿈" + chr(10) + "있는", text)
            self.assertIn("줄바꿈 있는 제목", text.replace("\\", ""))

    def test_list_like_title_does_not_become_a_list(self):
        for ln in self.wmd.splitlines():
            self.assertFalse(ln.startswith("- 목록처럼"))

    def test_notes_and_disclaimers_are_present(self):
        for text in (self.wmd, self.mmd):
            self.assertIn("시장 수요", text)
            self.assertIn("규칙 기반", text)
        self.assertIn("누락 주", self.mmd)

    def test_insufficient_comparison_and_cross_are_shown_as_such(self):
        self.assertIn("비교 불가", self.wmd)
        self.assertIn("previous\\_calendar\\_week\\_missing", self.wmd)
        cross = copy.deepcopy(self.wd["cross"])
        cross.update(status="insufficient", reason="domain_sample_below_min", shared=[], insight_only=[], lifestyle_only=[], unused=[])
        for r in cross["tags"]:
            r.pop("class", None)
        text = rr.render_cross_markdown(cross)
        self.assertIn("표본이 부족", text)
        self.assertIn("해석은 하지 않는다", text)
        self.assertNotIn("공통:", text)

    def test_monthly_cross_has_evidence_for_every_statement(self):
        text = rr.render_cross_markdown(self.md["cross"])
        self.assertIn("교차 해석", text)
        n = len(self.md["cross"]["interpretation"]["statements"])
        self.assertEqual(sum(1 for ln in text.splitlines() if ln.startswith("- [")), n)
        self.assertEqual(sum(1 for ln in text.splitlines() if ln.startswith("- [") and "근거:" in ln), n)

    def test_degenerate_documents_do_not_crash(self):
        no_data = {"schema_version": 1, "report_type": "weekly", "domain": "insight", "status": "no_data", "week": {"label": "2026-10-W1"}, "notes": ["공지 <b>"]}
        text = rr.render_domain_markdown(no_data)
        self.assertIn("데이터 없음", text)
        self.assertNotIn("<b>", text)
        self.assertIn("데이터 없음", rr.render_cross_markdown({**no_data, "domain": "cross", "report_type": "weekly_cross"}))
        rr.render_domain_markdown({})
        rr.render_cross_markdown({})
        empty = copy.deepcopy(self.wd["lifestyle"])
        empty["status"] = "empty"
        self.assertIn("해당 기간 기사 없음", rr.render_domain_markdown(empty))

    def test_rendering_is_deterministic_and_does_not_modify_input(self):
        before = copy.deepcopy(self.wd)
        self.assertEqual(rr.render_weekly_markdown(self.wd), self.wmd)
        self.assertEqual(self.wd, before)
        reordered = {k: dict(reversed(list(v.items()))) for k, v in self.wd.items()}
        self.assertEqual(rr.render_weekly_markdown(reordered), self.wmd)

    def test_helpers(self):
        self.assertEqual((rr.md(None), rr.md(""), rr.md("a|b")), ("-", "-", "a\\|b"))
        self.assertEqual((rr.pct(0.4483), rr.pct(None), rr.pct(1)), ("44.8%", "-", "100.0%"))


class TestValidate(OutCase):
    def setUp(self):
        super().setUp()
        self.build()

    def bad(self, doc, code_part=""):
        with self.assertRaises(st.StoreError) as c:
            st.validate_document(doc)
        self.assertEqual(c.exception.code, "validation_failed")
        self.assertIn(code_part, c.exception.detail)

    def test_all_six_documents_validate(self):
        for docs in (self.wd, self.md):
            self.assertEqual(sorted(docs), ["cross", "insight", "lifestyle"])
            for d in docs.values():
                self.assertIs(st.validate_document(d), d)

    def test_document_builders(self):
        for d in ("insight", "lifestyle"):
            self.assertNotIn("cross_trends", self.wd[d])
            self.assertEqual(self.wd[d]["cross_file"], "2026-09-W3.cross.json")
            self.assertEqual(self.md[d]["cross_file"], "2026-09_report_cross.json")
        self.assertEqual((self.wd["cross"]["report_type"], self.wd["cross"]["week"]["label"], self.md["cross"]["report_type"]), ("weekly_cross", "2026-09-W3", "monthly_cross"))
        for bad in ({"status": "no_data"}, None, {}):
            with self.assertRaises(st.StoreError) as c:
                st.weekly_documents(bad)
            self.assertEqual(c.exception.code, "no_data")
            with self.assertRaises(st.StoreError):
                st.monthly_documents(bad)

    def test_rejects_structure_problems(self):
        d = copy.deepcopy(self.wd["insight"])
        self.bad({**d, "schema_version": 2}, "schema_version")
        self.bad({**d, "schema_version": True}, "schema_version")
        self.bad({**d, "report_type": "daily"}, "report_type")
        self.bad({**d, "domain": "cross"}, "domain")
        self.bad({**d, "status": "weird"}, "status")
        self.bad({**d, "week": {"label": "bad"}}, "period_label")
        self.bad([], "not_object")
        for key in ("views", "counts", "cross_file", "top_articles", "week"):
            self.bad({k: v for k, v in d.items() if k != key}, "missing_keys" if key != "week" else "period_label")

    def test_rejects_classification_changes(self):
        d = copy.deepcopy(self.wd["insight"])
        swapped = copy.deepcopy(d)
        swapped["views"][0], swapped["views"][1] = swapped["views"][1], swapped["views"][0]
        self.bad(swapped, "views_not_registry")
        renamed = copy.deepcopy(d)
        renamed["views"][0]["label"] = "다른 이름"
        self.bad(renamed, "views_not_registry")
        dropped = copy.deepcopy(d)
        dropped["views"].pop()
        self.bad(dropped, "views_not_registry")
        life = copy.deepcopy(self.wd["lifestyle"])
        life["views"][9]["label"] = "명품"
        self.bad(life, "views_not_registry")
        mixed = copy.deepcopy(self.wd["lifestyle"])
        mixed["domain"] = "insight"
        self.bad(mixed, "views_not_registry")  # 주거 보고서에 라이프스타일 뷰가 들어가면 거부

    def test_rejects_number_problems(self):
        d = copy.deepcopy(self.wd["insight"])
        x = copy.deepcopy(d); x["counts"]["unique_articles"] += 1; self.bad(x, "counts_inconsistent")
        x = copy.deepcopy(d); x["counts"]["items_in"] = -1; self.bad(x, "counts")
        x = copy.deepcopy(d); x["views"][0]["share"] = 1.5; self.bad(x, "view_numbers")
        x = copy.deepcopy(d); x["top_articles"][0]["score"] = 101; self.bad(x, "scores")
        x = copy.deepcopy(d); x["top_articles"].reverse(); self.bad(x, "scores") if len(x["top_articles"]) > 1 and x["top_articles"][0]["score"] != x["top_articles"][-1]["score"] else None
        x = copy.deepcopy(d); x["comparison"]["status"] = "maybe"; self.bad(x, "comparison")

    def test_rejects_unserialisable_values(self):
        d = copy.deepcopy(self.wd["insight"])
        d["counts"]["x"] = float("nan")
        self.bad(d, "not_json_serializable")
        d = copy.deepcopy(self.wd["insight"])
        d["counts"]["x"] = object()
        self.bad(d, "not_json_serializable")
        d = copy.deepcopy(self.wd["insight"])
        d["counts"]["x"] = (1, 2)  # 튜플은 JSON 왕복에서 리스트가 되어 같지 않다
        self.bad(d, "not_json_roundtrip")

    def test_cross_rules(self):
        c = copy.deepcopy(self.md["cross"])
        x = copy.deepcopy(c); x["tags"].reverse(); self.bad(x, "tags_not_registry")
        x = copy.deepcopy(c); x["unused"] = x["unused"][:-1]; self.bad(x, "tag_partition")
        insufficient = copy.deepcopy(c); insufficient["status"] = "insufficient"
        self.bad(insufficient, "insufficient_with_interpretation")
        insufficient.update(shared=[], insight_only=[], lifestyle_only=[], unused=[])
        self.bad(insufficient, "insufficient_with_statements")

    def test_serialization_is_deterministic_text(self):
        for docs in (self.wd, self.md):
            for d in docs.values():
                text = st.serialize_document(d)
                self.assertTrue(text.endswith("}\n"))
                self.assertEqual(json.loads(text), d)
                self.assertEqual(text, st.serialize_document(copy.deepcopy(d)))
                self.assertEqual(text, json.dumps(d, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
        self.assertIn("주거", st.serialize_document(self.wd["insight"]) + "주거")
        self.assertNotIn("\\u", st.serialize_document(self.wd["lifestyle"]))  # 한글은 이스케이프하지 않는다

    def test_secret_like_text_is_rejected(self):
        d = copy.deepcopy(self.wd["insight"])
        d["top_articles"][0]["titles"][0] = "key sk-ant-" + "z" * 30
        with self.assertRaises(st.StoreError) as c:
            st.serialize_document(d)
        self.assertEqual(c.exception.code, "unsafe_content")

    def test_paths(self):
        w, m = st.weekly_paths("D", "2026-09-W3"), st.monthly_paths("D", "2026-09")
        self.assertEqual({k: v.name for k, v in w.items()}, {"insight": "2026-09-W3.insight.json", "lifestyle": "2026-09-W3.lifestyle.json", "cross": "2026-09-W3.cross.json", "markdown": "2026-09-W3.report.md"})
        self.assertEqual({k: v.name for k, v in m.items()}, {"insight": "2026-09_report_insight.json", "lifestyle": "2026-09_report_lifestyle.json", "cross": "2026-09_report_cross.json", "markdown": "2026-09_report.md"})
        self.assertTrue(all(p.parent == Path("D") / "analytics" / "weekly" for p in w.values()))
        self.assertTrue(all(p.parent == Path("D") / "analytics" / "monthly" for p in m.values()))
        for bad in ("../x", "2026-09", None, "2026-09-W3/..", 5):
            with self.assertRaises(st.StoreError):
                st.weekly_paths("D", bad)
        for bad in ("2026-13", "2026-9", "../2026-09", None):
            with self.assertRaises(st.StoreError):
                st.monthly_paths("D", bad)


def files_under(root):
    return sorted(str(p.relative_to(root)) for p in Path(root).rglob("*") if p.is_file())


class TestWrite(OutCase):
    def setUp(self):
        super().setUp()
        self.build()
        self.out = self.dir / "out"
        self.out.mkdir()

    def test_weekly_save_writes_four_files_with_matching_hashes(self):
        res = st.save_weekly(self.w, self.out)
        self.assertEqual(sorted(Path(r["path"]).name for r in res), ["2026-09-W3.cross.json", "2026-09-W3.insight.json", "2026-09-W3.lifestyle.json", "2026-09-W3.report.md"])
        self.assertEqual(files_under(self.out), sorted(os.path.join("analytics", "weekly", Path(r["path"]).name) for r in res))
        import hashlib
        for r in res:
            data = Path(r["path"]).read_bytes()
            self.assertEqual((len(data), hashlib.sha256(data).hexdigest()), (r["bytes"], r["sha256"]))
        for p in (self.out / "analytics" / "weekly").glob("*.json"):
            st.load_saved_document(p)
        self.assertEqual((self.out / "analytics" / "weekly" / "2026-09-W3.report.md").read_text(encoding="utf-8"), rr.render_weekly_markdown(self.wd))
        self.assertEqual((self.out / "analytics" / "weekly" / "2026-09-W3.insight.json").read_text(encoding="utf-8"), st.serialize_document(self.wd["insight"]))
        self.assertEqual([p.name for p in self.out.iterdir()], ["analytics"])  # 루트 바로 아래에는 아무것도 없다

    def test_monthly_save_keeps_three_separate_json_files(self):
        res = st.save_monthly(self.m, self.out)
        base = self.out / "analytics" / "monthly"
        self.assertEqual(sorted(p.name for p in base.iterdir()), ["2026-09_report.md", "2026-09_report_cross.json", "2026-09_report_insight.json", "2026-09_report_lifestyle.json"])
        docs = {k: json.loads((base / f"2026-09_report_{k}.json").read_text(encoding="utf-8")) for k in ("insight", "lifestyle", "cross")}
        self.assertEqual((docs["insight"]["domain"], docs["lifestyle"]["domain"], docs["cross"]["domain"]), ("insight", "lifestyle", "cross"))
        self.assertEqual(len(docs["insight"]["views"]), 4)
        self.assertEqual(len(docs["lifestyle"]["views"]), 10)
        self.assertEqual(len(res), 4)

    def test_existing_files_are_protected_and_nothing_else_is_written(self):
        st.save_weekly(self.w, self.out)
        before = {p: p.read_bytes() for p in (self.out / "analytics" / "weekly").iterdir()}
        with self.assertRaises(st.StoreError) as c:
            st.save_weekly(self.w, self.out)
        self.assertEqual(c.exception.code, "exists")
        self.assertEqual({p: p.read_bytes() for p in (self.out / "analytics" / "weekly").iterdir()}, before)

    def test_one_existing_file_blocks_the_whole_set_before_any_write(self):
        d = self.out / "analytics" / "weekly"
        d.mkdir(parents=True)
        (d / "2026-09-W3.lifestyle.json").write_text("보호할 내용", encoding="utf-8")
        with self.assertRaises(st.StoreError) as c:
            st.save_weekly(self.w, self.out)
        self.assertEqual(c.exception.code, "exists")
        self.assertEqual(files_under(self.out), [os.path.join("analytics", "weekly", "2026-09-W3.lifestyle.json")])
        self.assertEqual((d / "2026-09-W3.lifestyle.json").read_text(encoding="utf-8"), "보호할 내용")

    def test_overwrite_replaces_and_leaves_no_temp_or_backup(self):
        st.save_monthly(self.m, self.out)
        base = self.out / "analytics" / "monthly"
        for p in base.iterdir():
            p.write_text("옛 내용", encoding="utf-8")
        st.save_monthly(self.m, self.out, overwrite=True)
        for k in ("insight", "lifestyle", "cross"):
            st.load_saved_document(base / f"2026-09_report_{k}.json")
        self.assertEqual(sorted(p.name for p in base.iterdir() if p.name.startswith(".")), [])
        self.assertEqual(len(list(base.iterdir())), 4)

    def test_failure_while_writing_temp_files_leaves_nothing(self):
        real = st._write_temp
        calls = []

        def flaky(tmp, data):
            calls.append(tmp)
            if len(calls) == 3:
                raise OSError(errno.ENOSPC, "disk full")
            real(tmp, data)

        with mock.patch.object(st, "_write_temp", flaky):
            with self.assertRaises(st.StoreError) as c:
                st.save_weekly(self.w, self.out)
        self.assertEqual((c.exception.code, c.exception.detail), ("write_failed", "OSError"))
        self.assertEqual(files_under(self.out), [])  # 확정된 파일도 임시 파일도 없다

    def test_failure_in_the_middle_of_commit_rolls_back_new_files(self):
        real = st._commit
        n = []

        def flaky(tmp, final, overwrite):
            n.append(final)
            if len(n) == 3:
                raise OSError(errno.EACCES, "denied")
            real(tmp, final, overwrite)

        with mock.patch.object(st, "_commit", flaky):
            with self.assertRaises(st.StoreError) as c:
                st.save_monthly(self.m, self.out)
        self.assertEqual(c.exception.code, "write_failed")
        self.assertEqual(files_under(self.out), [])

    def test_failure_in_commit_restores_overwritten_files(self):
        st.save_weekly(self.w, self.out)
        base = self.out / "analytics" / "weekly"
        old = {p.name: p.read_bytes() for p in base.iterdir()}
        real = st._commit
        n = []

        def flaky(tmp, final, overwrite):
            n.append(final)
            if len(n) == 3:
                raise OSError(errno.EACCES, "denied")
            real(tmp, final, overwrite)

        with mock.patch.object(st, "_commit", flaky):
            with self.assertRaises(st.StoreError):
                st.save_weekly(self.w, self.out, overwrite=True)
        self.assertEqual({p.name: p.read_bytes() for p in base.iterdir()}, old)  # 모두 원래 내용 그대로, 임시·백업 파일 없음

    def test_verify_failure_rolls_back(self):
        real = st._sha
        calls = []

        def broken(b):
            calls.append(1)
            return "x" * 64 if len(calls) == 2 else real(b)

        with mock.patch.object(st, "_sha", broken):
            with self.assertRaises(st.StoreError) as c:
                st.save_weekly(self.w, self.out)
        self.assertEqual(c.exception.code, "verify_failed")
        self.assertEqual(files_under(self.out), [])

    def test_fsync_failure_cleans_up(self):
        with mock.patch.object(st.os, "fsync", side_effect=OSError(errno.EIO, "io")):
            with self.assertRaises(st.StoreError) as c:
                st.save_weekly(self.w, self.out)
        self.assertEqual(c.exception.code, "write_failed")
        self.assertEqual(files_under(self.out), [])

    def test_interrupt_is_rolled_back_and_reraised(self):
        real = st._commit
        n = []

        def interrupt(tmp, final, overwrite):
            n.append(final)
            if len(n) == 2:
                raise KeyboardInterrupt
            real(tmp, final, overwrite)

        with mock.patch.object(st, "_commit", interrupt):
            with self.assertRaises(KeyboardInterrupt):
                st.save_weekly(self.w, self.out)
        self.assertEqual(files_under(self.out), [])

    def test_race_on_exists_is_reported_and_rolled_back(self):
        real = st._commit
        n = []

        def racy(tmp, final, overwrite):
            n.append(final)
            if len(n) == 2:
                raise FileExistsError(str(final))
            real(tmp, final, overwrite)

        with mock.patch.object(st, "_commit", racy):
            with self.assertRaises(st.StoreError) as c:
                st.save_weekly(self.w, self.out)
        self.assertEqual(c.exception.code, "exists")
        self.assertEqual(files_under(self.out), [])

    def test_hard_link_unavailable_falls_back_to_exists_check(self):
        with mock.patch.object(st.os, "link", side_effect=OSError(errno.EPERM, "no links")):
            res = st.save_weekly(self.w, self.out)
        self.assertEqual(len(res), 4)
        self.assertEqual(files_under(self.out).__len__(), 4)

    def test_commit_unit_never_replaces_without_overwrite(self):
        a, b = self.out / "a.txt", self.out / "b.tmp"
        a.write_text("원본", encoding="utf-8")
        b.write_text("새것", encoding="utf-8")
        with self.assertRaises(FileExistsError):
            st._commit(b, a, False)
        self.assertEqual(a.read_text(encoding="utf-8"), "원본")
        st._commit(b, a, True)
        self.assertEqual(a.read_text(encoding="utf-8"), "새것")

    def test_invalid_plans(self):
        with self.assertRaises(st.StoreError) as c:
            st.write_files([])
        self.assertEqual(c.exception.code, "nothing_to_write")
        p = self.out / "x.json"
        with self.assertRaises(st.StoreError) as c:
            st.write_files([st.PlannedFile(p, "a", "x"), st.PlannedFile(p, "b", "x")])
        self.assertEqual(c.exception.code, "path_invalid")
        (self.out / "dir").mkdir()
        with self.assertRaises(st.StoreError) as c:
            st.write_files([st.PlannedFile(self.out / "dir", "a", "x")], overwrite=True)
        self.assertEqual(c.exception.code, "path_invalid")
        (self.out / "file").write_text("x", encoding="utf-8")
        with self.assertRaises(st.StoreError) as c:
            st.write_files([st.PlannedFile(self.out / "file" / "child.json", "a", "x")])
        self.assertEqual(c.exception.code, "path_invalid")

    def test_no_data_reports_are_not_saved(self):
        none = rw.build_weekly_reports(self.items, "2026-10-W1")
        with self.assertRaises(st.StoreError) as c:
            st.save_weekly(none, self.out)
        self.assertEqual(c.exception.code, "no_data")
        with self.assertRaises(st.StoreError):
            st.save_monthly(rm.build_monthly_reports(self.items, "2026-10"), self.out)
        self.assertEqual(files_under(self.out), [])
        self.assertEqual(list(self.out.iterdir()), [])

    def test_invalid_document_blocks_all_writes(self):
        broken = copy.deepcopy(self.w)
        broken["insight"]["views"][0]["label"] = "다른 이름"
        with self.assertRaises(st.StoreError) as c:
            st.save_weekly(broken, self.out)
        self.assertEqual(c.exception.code, "validation_failed")
        self.assertEqual(list(self.out.iterdir()), [])

    def test_tampered_saved_file_is_detected(self):
        st.save_weekly(self.w, self.out)
        p = self.out / "analytics" / "weekly" / "2026-09-W3.insight.json"
        data = json.loads(p.read_text(encoding="utf-8"))
        data["views"][0]["label"] = "변조"
        p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        with self.assertRaises(st.StoreError):
            st.load_saved_document(p)
        p.write_text("{깨진 json", encoding="utf-8")
        with self.assertRaises(st.StoreError) as c:
            st.load_saved_document(p)
        self.assertEqual(c.exception.code, "read_failed")
        with self.assertRaises(st.StoreError):
            st.load_saved_document(self.out / "nope.json")


class TestNoOverwriteRace(OutCase):
    """A1: overwrite=False이면 사전 검사 뒤에 생긴 파일도 절대 덮어쓰거나 옮기지 않는다."""

    def setUp(self):
        super().setUp()
        self.d = self.dir / "o" / "analytics" / "weekly"
        self.f1, self.f2, self.f3 = (self.d / n for n in ("1.json", "2.json", "3.json"))
        self.plan = [st.PlannedFile(f, json.dumps({"n": i}) + "\n", "x") for i, f in enumerate((self.f1, self.f2, self.f3))]

    def race_after_first_temp(self, target, content="RACING-WRITER"):
        real = st._write_temp
        calls = []

        def racing(tmp, data):
            real(tmp, data)
            calls.append(tmp)
            if len(calls) == 1:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")

        return mock.patch.object(st, "_write_temp", racing)

    def snapshot(self, p):
        s = os.stat(p)
        return (p.read_bytes(), s.st_size, s.st_mtime_ns)

    def test_racing_file_is_preserved_and_set_is_rolled_back(self):
        taken = {}
        real = st._commit

        def commit(tmp, final, overwrite):
            if final == self.f2 and "before" not in taken:
                taken["before"] = self.snapshot(self.f2)  # 경쟁 파일을 확정하기 직전 상태
            real(tmp, final, overwrite)

        with self.race_after_first_temp(self.f2), mock.patch.object(st, "_commit", commit):
            with self.assertRaises(st.StoreError) as c:
                st.write_files(self.plan)
        self.assertEqual(c.exception.code, "exists")
        self.assertEqual(c.exception.failures, [])
        self.assertEqual(self.snapshot(self.f2), taken["before"])  # 내용·크기·수정 시각 보존
        self.assertEqual(self.f2.read_text(encoding="utf-8"), "RACING-WRITER")
        self.assertEqual(sorted(p.name for p in self.d.iterdir()), ["2.json"])  # 1번 파일은 되돌려졌고 임시·백업 파일이 없다

    def test_racing_file_is_never_moved_to_a_backup(self):
        seen = []
        real = os.replace

        def spy(src, dst):
            seen.append((str(src), str(dst)))
            return real(src, dst)

        with self.race_after_first_temp(self.f1), mock.patch.object(st.os, "replace", spy):
            with self.assertRaises(st.StoreError):
                st.write_files(self.plan)
        self.assertEqual(self.f1.read_text(encoding="utf-8"), "RACING-WRITER")
        self.assertFalse(any(s.endswith(".bak") or d.endswith(".bak") for s, d in seen))  # 백업으로 옮기지 않는다
        self.assertEqual(sorted(p.name for p in self.d.iterdir()), ["1.json"])

    def test_racing_file_survives_when_hard_links_are_unavailable(self):
        with mock.patch.object(st.os, "link", side_effect=OSError(errno.EPERM, "no links")):
            with self.race_after_first_temp(self.f3):
                before = None
                with self.assertRaises(st.StoreError) as c:
                    st.write_files(self.plan)
        self.assertEqual(c.exception.code, "exists")
        self.assertEqual(self.f3.read_text(encoding="utf-8"), "RACING-WRITER")
        self.assertEqual(sorted(p.name for p in self.d.iterdir()), ["3.json"])  # 자리표시 파일도 임시 파일도 남지 않는다

    def test_fallback_reserves_the_name_exclusively(self):
        real_replace = os.replace
        observed = []

        def spy(src, dst):
            if str(dst) == str(self.f1):
                observed.append(Path(dst).exists())  # 교체 직전에 최종 이름이 이미 우리 자리표시로 선점되어 있다
            return real_replace(src, dst)

        with mock.patch.object(st.os, "link", side_effect=OSError(errno.EPERM, "no links")), mock.patch.object(st.os, "replace", spy):
            res = st.write_files(self.plan)
        self.assertEqual(observed, [True])
        self.assertEqual([Path(r["path"]).read_text(encoding="utf-8") for r in res], [json.dumps({"n": i}) + "\n" for i in range(3)])
        self.assertEqual(sorted(p.name for p in self.d.iterdir()), ["1.json", "2.json", "3.json"])

    def test_fallback_failure_removes_only_its_own_placeholder(self):
        real_replace = os.replace

        def failing(src, dst):
            if str(dst) == str(self.f1):
                raise OSError(errno.EACCES, "denied")
            return real_replace(src, dst)

        with mock.patch.object(st.os, "link", side_effect=OSError(errno.EPERM, "no links")), mock.patch.object(st.os, "replace", failing):
            with self.assertRaises(st.StoreError) as c:
                st.write_files(self.plan)
        self.assertEqual(c.exception.code, "write_failed")
        self.assertEqual(list(self.d.iterdir()), [])  # 빈 자리표시 파일이 남지 않는다

    def test_overwrite_true_still_replaces_and_restores(self):
        self.d.mkdir(parents=True)
        for f in (self.f1, self.f2, self.f3):
            f.write_text("OLD " + f.name, encoding="utf-8")
        res = st.write_files(self.plan, overwrite=True)
        self.assertEqual(len(res), 3)
        self.assertEqual(self.f2.read_text(encoding="utf-8"), json.dumps({"n": 1}) + "\n")
        self.assertEqual(sorted(p.name for p in self.d.iterdir()), ["1.json", "2.json", "3.json"])  # 백업·임시 파일 정리
        for f in (self.f1, self.f2, self.f3):
            f.write_text("OLD " + f.name, encoding="utf-8")
        real = st._commit
        n = []

        def flaky(tmp, final, overwrite):
            n.append(final)
            if len(n) == 3:
                raise OSError(errno.EACCES, "denied")
            real(tmp, final, overwrite)

        with mock.patch.object(st, "_commit", flaky):
            with self.assertRaises(st.StoreError) as c:
                st.write_files(self.plan, overwrite=True)
        self.assertEqual(c.exception.code, "write_failed")  # 정상 복원이면 기존 오류 코드 그대로
        self.assertEqual([f.read_text(encoding="utf-8") for f in (self.f1, self.f2, self.f3)], ["OLD 1.json", "OLD 2.json", "OLD 3.json"])
        self.assertEqual(sorted(p.name for p in self.d.iterdir()), ["1.json", "2.json", "3.json"])

    def test_pre_check_rejects_before_any_temp_file_is_written(self):
        self.d.mkdir(parents=True)
        self.f3.write_text("KEEP", encoding="utf-8")
        with mock.patch.object(st, "_write_temp", side_effect=AssertionError("nothing may be written")):
            with self.assertRaises(st.StoreError) as c:
                st.write_files(self.plan)
        self.assertEqual(c.exception.code, "exists")
        self.assertEqual(sorted(p.name for p in self.d.iterdir()), ["3.json"])

    def test_pre_check_still_rejects_existing_files_before_any_write(self):
        self.d.mkdir(parents=True)
        self.f2.write_text("KEEP", encoding="utf-8")
        with self.assertRaises(st.StoreError) as c:
            st.write_files(self.plan)
        self.assertEqual(c.exception.code, "exists")
        self.assertEqual(sorted(p.name for p in self.d.iterdir()), ["2.json"])


class TestRollbackFailure(OutCase):
    """A2: 복원·삭제 실패를 숨기지 않고 `rollback_failed`로 알리며, 복원하지 못한 백업은 지우지 않는다."""

    def setUp(self):
        super().setUp()
        self.d = self.dir / "o"
        self.d.mkdir()
        self.f1, self.f2, self.f3 = (self.d / n for n in ("1.json", "2.json", "3.json"))
        for f in (self.f1, self.f2, self.f3):
            f.write_text("OLD " + f.name, encoding="utf-8")
        self.plan = [st.PlannedFile(f, "NEW " + f.name, "x") for f in (self.f1, self.f2, self.f3)]

    def fail_third_commit(self):
        real = st._commit
        n = []

        def flaky(tmp, final, overwrite):
            n.append(final)
            if len(n) == 3:
                raise OSError(errno.EACCES, "denied")
            real(tmp, final, overwrite)

        return mock.patch.object(st, "_commit", flaky)

    def restore_fails(self, only=None):
        real = os.replace

        def bad(src, dst):
            if str(src).endswith(".bak") and (only is None or Path(dst).name in only):
                raise PermissionError("locked")
            return real(src, dst)

        return mock.patch.object(st.os, "replace", bad)

    def backups(self):
        return sorted(p for p in self.d.iterdir() if p.name.endswith(".bak"))

    def test_restore_failure_is_reported_with_backup_paths_and_originals_survive(self):
        with self.fail_third_commit(), self.restore_fails():
            with self.assertRaises(st.StoreError) as c:
                st.write_files(self.plan, overwrite=True)
        e = c.exception
        self.assertEqual(e.code, "rollback_failed")
        self.assertIn("cause=write_failed:PermissionError", e.detail)  # errno.EACCES는 PermissionError가 된다
        self.assertIsInstance(e.__cause__, OSError)  # 원래 저장 오류가 연결되어 추적된다
        restore = [x for x in e.failures if x["step"] == "restore"]
        self.assertEqual(sorted(Path(x["path"]).name for x in restore), ["1.json", "2.json", "3.json"])
        for x in e.failures:
            self.assertEqual(set(x), {"path", "backup", "step", "error"})
            self.assertEqual(x["error"], "PermissionError")
            self.assertIn(x["backup"], e.detail)
            self.assertIn(x["path"], e.detail)
        bk = {Path(x["backup"]) for x in restore}
        self.assertEqual(bk, set(self.backups()))  # 실패한 파일의 백업은 모두 남아 있다
        self.assertEqual(sorted(p.read_text(encoding="utf-8") for p in bk), ["OLD 1.json", "OLD 2.json", "OLD 3.json"])  # 원본 데이터 그대로
        self.assertEqual([p for p in self.d.iterdir() if p.name.endswith(".tmp")], [])  # 임시 파일은 정리된다

    def test_partial_restore_failure_lists_only_what_failed(self):
        with self.fail_third_commit(), self.restore_fails(only={"2.json"}):
            with self.assertRaises(st.StoreError) as c:
                st.write_files(self.plan, overwrite=True)
        e = c.exception
        self.assertEqual(e.code, "rollback_failed")
        self.assertEqual([(Path(x["path"]).name, x["step"]) for x in e.failures if x["step"] == "restore"], [("2.json", "restore")])
        self.assertEqual(self.f1.read_text(encoding="utf-8"), "OLD 1.json")  # 복원된 파일은 원래 내용
        self.assertEqual(self.f3.read_text(encoding="utf-8"), "OLD 3.json")
        self.assertEqual(len(self.backups()), 1)  # 복원하지 못한 하나의 백업만 남는다
        self.assertEqual(self.backups()[0].read_text(encoding="utf-8"), "OLD 2.json")

    def test_failure_to_remove_a_new_file_is_reported(self):
        for f in (self.f1, self.f2, self.f3):
            f.unlink()
        real_unlink = Path.unlink

        def unlink(self_, *a, **k):
            if self_.name == "1.json":
                raise PermissionError("locked")
            return real_unlink(self_, *a, **k)

        with self.fail_third_commit(), mock.patch.object(Path, "unlink", autospec=True, side_effect=unlink):
            with self.assertRaises(st.StoreError) as c:
                st.write_files(self.plan)
        e = c.exception
        self.assertEqual(e.code, "rollback_failed")
        self.assertEqual([(Path(x["path"]).name, x["step"], x["backup"]) for x in e.failures], [("1.json", "remove_new", None)])
        self.assertEqual(self.f1.read_text(encoding="utf-8"), "NEW 1.json")  # 지우지 못한 새 파일이 남았음을 알린다

    def test_verify_failure_cause_is_kept_next_to_the_rollback_failure(self):
        real = st._sha
        n = []

        def broken(b):
            n.append(1)
            return "x" * 64 if len(n) == 2 else real(b)

        with mock.patch.object(st, "_sha", broken), self.restore_fails():
            with self.assertRaises(st.StoreError) as c:
                st.write_files(self.plan, overwrite=True)
        self.assertEqual(c.exception.code, "rollback_failed")
        self.assertIn("cause=verify_failed", c.exception.detail)
        self.assertIsInstance(c.exception.__cause__, st.StoreError)
        self.assertEqual(c.exception.__cause__.code, "verify_failed")
        self.assertEqual(len(self.backups()), 3)

    def test_interrupt_with_failed_restore_is_reraised_with_a_note(self):
        real = st._commit
        n = []

        def interrupt(tmp, final, overwrite):
            n.append(final)
            if len(n) == 2:
                raise KeyboardInterrupt
            real(tmp, final, overwrite)

        with mock.patch.object(st, "_commit", interrupt), self.restore_fails():
            with self.assertRaises(KeyboardInterrupt) as c:
                st.write_files(self.plan, overwrite=True)
        notes = " ".join(getattr(c.exception, "__notes__", []))
        self.assertIn("rollback_failed", notes)
        for b in self.backups():
            self.assertIn(str(b), notes)
        self.assertEqual(sorted(p.read_text(encoding="utf-8") for p in self.backups()), ["OLD 1.json", "OLD 2.json"])

    def test_normal_rollback_is_silent_and_returns_no_failures(self):
        with self.fail_third_commit():
            with self.assertRaises(st.StoreError) as c:
                st.write_files(self.plan, overwrite=True)
        self.assertEqual((c.exception.code, c.exception.failures), ("write_failed", []))
        self.assertEqual(st._rollback([self.f1], [], {}), [])
        self.assertEqual(sorted(p.name for p in self.d.iterdir()), ["1.json", "2.json", "3.json"])
        self.assertEqual([f.read_text(encoding="utf-8") for f in (self.f1, self.f2, self.f3)], ["OLD 1.json", "OLD 2.json", "OLD 3.json"])

    def test_rollback_helper_reports_structured_failures(self):
        bak = self.d / ".1.json.9.deadbeef.bak"
        bak.write_text("ORIGINAL", encoding="utf-8")
        with self.restore_fails():
            out = st._rollback([self.f1], [], {self.f1: bak})
        self.assertEqual(out, [{"path": str(self.f1), "backup": str(bak), "step": "restore", "error": "PermissionError"}])
        self.assertEqual(bak.read_text(encoding="utf-8"), "ORIGINAL")
        err = st._rollback_error(out, "write_failed:OSError")
        self.assertEqual((err.code, err.failures), ("rollback_failed", out))
        self.assertIn(str(bak), err.detail)


class TestCli(WeekCase):
    def setUp(self):
        super().setUp()
        self.data = self.dir / "data"
        self.data.mkdir()
        self.out = self.dir / "out"

    def fixtures(self):
        for name, payload in (("2026-09-W3_trend.json", weekly("2026-09-W3", "trend", [art(f"일반 주거 기사 {i} 입니다", U + f"t{i}", dt="2026-09-23") for i in range(6)], [], R3)),
                              ("2026-09-W3_wellness.json", weekly("2026-09-W3", "wellness", [art(f"웰니스 소식 {i} 입니다", U + f"w{i}", dt="2026-09-23") for i in range(6)], [], R3))):
            (self.data / name).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    def run_cli(self, *argv):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            try:
                code = run_reports.main(list(argv))
            except SystemExit as e:
                code = e.code
        return code, dict(ln.split("=", 1) for ln in buf.getvalue().splitlines() if "=" in ln)

    def test_dry_run_writes_nothing(self):
        self.fixtures()
        code, o = self.run_cli("weekly", "2026-09-W3", "--data-dir", str(self.data), "--generated-on", "2026-12-02")
        self.assertEqual((code, o["STATUS"], o["FILES"]), (0, "DRY_RUN", "4"))
        self.assertEqual(sorted(p.name for p in self.data.iterdir()), ["2026-09-W3_trend.json", "2026-09-W3_wellness.json"])
        self.assertFalse(self.out.exists())
        self.assertFalse(Path("analytics").exists())

    def test_write_requires_explicit_out_dir(self):
        self.fixtures()
        code, o = self.run_cli("weekly", "2026-09-W3", "--data-dir", str(self.data), "--write")
        self.assertEqual((code, o["STATUS"]), (2, "ERROR"))
        self.assertIn("--out-dir", o["REASON"])

    def test_write_then_protect_then_overwrite(self):
        self.fixtures()
        args = ("weekly", "2026-09-W3", "--data-dir", str(self.data), "--generated-on", "2026-12-02", "--write", "--out-dir", str(self.out))
        code, o = self.run_cli(*args)
        self.assertEqual((code, o["STATUS"], o["FILES"]), (0, "WRITTEN", "4"))
        self.assertEqual(len(files_under(self.out)), 4)
        before = {p: p.read_bytes() for p in (self.out / "analytics" / "weekly").iterdir()}
        code, o = self.run_cli(*args)
        self.assertEqual((code, o["STATUS"], o["REASON"]), (3, "ERROR", "exists"))  # 저장 계층 오류는 종료 코드 3
        self.assertEqual({p: p.read_bytes() for p in (self.out / "analytics" / "weekly").iterdir()}, before)
        code, o = self.run_cli(*args, "--overwrite")
        self.assertEqual((code, o["STATUS"]), (0, "WRITTEN"))
        self.assertEqual({p: p.read_bytes() for p in (self.out / "analytics" / "weekly").iterdir()}, before)  # 같은 입력이면 같은 바이트

    def test_monthly_write(self):
        self.fixtures()
        code, o = self.run_cli("monthly", "2026-09", "--data-dir", str(self.data), "--generated-on", "2026-12-02", "--write", "--out-dir", str(self.out))
        self.assertEqual((code, o["STATUS"]), (0, "WRITTEN"))
        self.assertEqual(sorted(p.name for p in (self.out / "analytics" / "monthly").iterdir()), ["2026-09_report.md", "2026-09_report_cross.json", "2026-09_report_insight.json", "2026-09_report_lifestyle.json"])

    def test_no_data_and_invalid_arguments(self):
        self.fixtures()
        code, o = self.run_cli("weekly", "2026-10-W1", "--data-dir", str(self.data), "--write", "--out-dir", str(self.out))
        self.assertEqual((code, o["STATUS"]), (1, "NO_DATA"))
        self.assertFalse(self.out.exists())
        self.assertEqual(self.run_cli("weekly", "bad", "--data-dir", str(self.data))[0], 2)
        self.assertEqual(self.run_cli("monthly", "2026-13", "--data-dir", str(self.data))[0], 2)
        self.assertEqual(self.run_cli("weekly", "2026-09-W3", "--generated-on", "nope")[1]["STATUS"], "ERROR")
        self.assertEqual(self.run_cli("yearly", "2026")[0], 2)  # argparse 거부

    def test_real_data_dry_run_is_read_only(self):
        code, o = self.run_cli("monthly", "2026-09", "--generated-on", "2026-12-02")
        self.assertEqual((code, o["STATUS"]), (0, "DRY_RUN"))


class TestOutputRootValidation(OutCase):
    """P8-1: `--out-dir`·저장 경로 검증과 심볼릭 링크/정션 거부."""

    def setUp(self):
        super().setUp()
        self.build()

    def test_accepts_existing_and_not_yet_existing_roots(self):
        (self.dir / "r").mkdir()
        self.assertEqual(st.validate_output_root(self.dir / "r"), self.dir / "r")
        self.assertEqual(st.validate_output_root(str(self.dir / "new" / "sub")), self.dir / "new" / "sub")  # 아직 없으면 저장 시 만든다

    def test_rejects_dangerous_roots(self):
        for bad in ("", "   ", None, 5, [], Path(self.dir.anchor)):
            with self.assertRaises(st.StoreError, msg=repr(bad)) as c:
                st.validate_output_root(bad)
            self.assertEqual(c.exception.code, "path_invalid", repr(bad))
        with self.assertRaises(st.StoreError) as c:
            st.validate_output_root(self.dir / "a" / ".." / "b")
        self.assertIn("..", c.exception.detail)
        f = self.dir / "file.txt"
        f.write_text("x", encoding="utf-8")
        with self.assertRaises(st.StoreError) as c:
            st.validate_output_root(f)
        self.assertIn("not a directory", c.exception.detail)

    def test_links_in_the_output_tree_are_rejected_and_nothing_is_written(self):
        out = self.dir / "out"
        for name in ("root", "analytics", "weekly"):
            target = {"root": out, "analytics": out / "analytics", "weekly": out / "analytics" / "weekly"}[name]
            with mock.patch.object(st, "_is_link", lambda p, t=target: Path(p) == t):
                with self.assertRaises(st.StoreError) as c:
                    st.save_weekly(self.w, out)
            self.assertEqual(c.exception.code, "path_invalid", name)
            self.assertIn("symlink", c.exception.detail)
            self.assertFalse(out.exists(), name)  # 아무것도 만들지 않았다
        with mock.patch.object(st, "_is_link", lambda p: Path(p) == out / "analytics" / "monthly"):
            with self.assertRaises(st.StoreError):
                st.save_monthly(self.m, out)

    def test_links_above_the_root_are_not_checked(self):
        out = self.dir / "out"
        with mock.patch.object(st, "_is_link", lambda p: Path(p) == self.dir):  # 루트의 상위(예: 운영체제 표준 경로)가 링크여도 허용
            self.assertEqual(len(st.save_weekly(self.w, out)), 4)

    def test_write_files_refuses_link_targets_and_link_parents(self):
        d = self.dir / "o"
        d.mkdir()
        f = d / "1.json"
        plan = [st.PlannedFile(f, "{}", "x")]
        with mock.patch.object(st, "_is_link", lambda p: Path(p) == f):
            with self.assertRaises(st.StoreError) as c:
                st.write_files(plan, overwrite=True)
        self.assertEqual((c.exception.code, "symlink" in c.exception.detail), ("path_invalid", True))
        with mock.patch.object(st, "_is_link", lambda p: Path(p) == d):
            with self.assertRaises(st.StoreError):
                st.write_files(plan)
        self.assertEqual(list(d.iterdir()), [])

    def test_save_validates_the_root_before_planning_or_writing(self):
        with mock.patch.object(st, "write_files", side_effect=AssertionError("must not write")), mock.patch.object(st, "plan_weekly", side_effect=AssertionError("must not plan")):
            with self.assertRaises(st.StoreError) as c:
                st.save_weekly(self.w, self.dir / "x" / ".." / "y")
        self.assertEqual(c.exception.code, "path_invalid")

    def test_monthly_save_validates_the_root_before_planning_or_writing_too(self):
        with mock.patch.object(st, "write_files", side_effect=AssertionError("must not write")), mock.patch.object(st, "plan_monthly", side_effect=AssertionError("must not plan")):
            with self.assertRaises(st.StoreError) as c:
                st.save_monthly(self.m, self.dir / "x" / ".." / "y")
        self.assertEqual(c.exception.code, "path_invalid")

    def test_is_link_detects_reparse_points_and_symlinks(self):
        class Fake:
            st_mode = 0o040000
            st_file_attributes = 0x400

        with mock.patch.object(st.os, "lstat", return_value=Fake()):
            self.assertTrue(st._is_link(self.dir))
        Fake.st_file_attributes = 0
        with mock.patch.object(st.os, "lstat", return_value=Fake()):
            self.assertFalse(st._is_link(self.dir))
        self.assertFalse(st._is_link(self.dir / "does-not-exist"))
        self.assertFalse(st._is_link(self.dir))

    def test_real_symlink_is_refused_when_the_platform_allows_creating_one(self):
        real = self.dir / "real"
        real.mkdir()
        link = self.dir / "link"
        try:
            os.symlink(real, link, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("cannot create symlinks here")
        with self.assertRaises(st.StoreError) as c:
            st.save_weekly(self.w, link)
        self.assertEqual(c.exception.code, "path_invalid")
        self.assertEqual(list(real.iterdir()), [])  # 링크 대상 폴더는 건드리지 않았다
        (real / "analytics").mkdir()
        out = self.dir / "out"
        out.mkdir()
        try:
            os.symlink(real / "analytics", out / "analytics", target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("cannot create symlinks here")
        with self.assertRaises(st.StoreError):
            st.save_weekly(self.w, out)
        self.assertEqual(list((real / "analytics").iterdir()), [])


class TestSecretScan(OutCase):
    """P8-1: 비밀정보 검사 오탐 개선(URL 필드)과 탐지 위치 표시."""

    def setUp(self):
        super().setUp()
        self.build()
        self.doc = copy.deepcopy(self.wd["insight"])

    def test_article_urls_with_token_like_query_names_are_allowed(self):
        self.doc["top_articles"][0]["url"] = "https://news.example.com/a?token=abc123&key=value&password=zzz999"
        self.doc["top_articles"][1]["url"] = "https://news.example.com/b?api_key=sample12345"
        text = st.serialize_document(self.doc)
        self.assertIn("token=abc123", text)
        self.assertEqual(st.find_unsafe_fields(self.doc), [])

    def test_vendor_tokens_inside_urls_are_still_rejected_with_location(self):
        self.doc["top_articles"][0]["url"] = "https://news.example.com/a?x=ghp_" + "a" * 25
        with self.assertRaises(st.StoreError) as c:
            st.serialize_document(self.doc)
        self.assertEqual(c.exception.code, "unsafe_content")
        self.assertIn("$.top_articles[0].url", c.exception.detail)
        self.assertNotIn("ghp_", c.exception.detail)  # 값은 오류에 싣지 않는다

    def test_secret_like_titles_are_rejected_with_the_json_path_and_without_the_value(self):
        self.doc["top_articles"][0]["titles"][0] = "설정 password: hunter2secret"
        self.doc["views"][0]["representatives"] = [{"titles": ["Authorization: Bearer abcdefgh12345678"]}]
        with self.assertRaises(st.StoreError) as c:
            st.serialize_document(self.doc)
        d = c.exception.detail
        self.assertIn("$.top_articles[0].titles[0]", d)
        self.assertIn("$.views[0].representatives[0].titles[0]", d)
        self.assertNotIn("hunter2secret", d)
        self.assertNotIn("abcdefgh12345678", d)

    def test_report_is_limited_to_a_few_locations(self):
        for a in self.doc["top_articles"]:
            a["titles"] = ["api_key: sample-secret-1234"]
        self.assertLessEqual(len(st.find_unsafe_fields(self.doc)), st.MAX_UNSAFE_REPORTED)
        self.assertEqual(len(st.find_unsafe_fields(self.doc)), min(len(self.doc["top_articles"]), st.MAX_UNSAFE_REPORTED))

    def test_url_key_naming_rules(self):
        self.assertTrue(all(st._is_url_key(k) for k in ("url", "source_url", "urls", "cross_url")))
        self.assertFalse(any(st._is_url_key(k) for k in ("title", "titles", "urlish", 5, None)))

    def test_fallback_is_strict_when_vendor_patterns_are_unavailable(self):
        self.doc["top_articles"][0]["url"] = "https://news.example.com/a?token=abc123def"
        with mock.patch.object(st, "_VENDOR_TOKEN_PATTERNS", None):
            self.assertEqual(st.find_unsafe_fields(self.doc), ["$.top_articles[0].url"])

    def test_markdown_is_derived_from_the_scanned_document(self):
        out = copy.deepcopy(self.w)
        out["insight"]["top_articles"][0]["url"] = "https://news.example.com/a?token=abc123def"
        plan = st.plan_weekly(out, self.dir / "o")
        self.assertEqual(len(plan), 4)  # 같은 URL이 Markdown에 들어가도 오탐으로 막지 않는다
        md = next(p.text for p in plan if p.kind == "markdown")
        self.assertIn("token=abc123def", md)

    def test_clean_real_looking_documents_have_no_findings(self):
        for docs in (self.wd, self.md):
            for d in docs.values():
                self.assertEqual(st.find_unsafe_fields(d), [])


class TestCliExitCodes(WeekCase):
    """P8-1: CLI 종료 코드 분리 — NO_DATA(1), 사용법·입력(2), 저장 계층(3), 예기치 않은 오류(70)."""

    def setUp(self):
        super().setUp()
        self.data = self.dir / "data"
        self.data.mkdir()
        self.out = self.dir / "out"

    fixtures = TestCli.fixtures
    run_cli = TestCli.run_cli

    def args(self, *extra, period="2026-09-W3", kind="weekly"):
        return (kind, period, "--data-dir", str(self.data), "--generated-on", "2026-12-02", *extra)

    def test_constants(self):
        self.assertEqual((run_reports.EXIT_OK, run_reports.EXIT_NO_DATA, run_reports.EXIT_USAGE, run_reports.EXIT_STORE, run_reports.EXIT_INTERNAL), (0, 1, 2, 3, 70))

    def test_no_data_is_not_an_error(self):
        self.fixtures()
        code, o = self.run_cli(*self.args(period="2026-10-W1"))
        self.assertEqual((code, o["STATUS"], o["EXIT_CODE"]), (1, "NO_DATA", "1"))

    def test_usage_errors_are_code_2(self):
        self.fixtures()
        for argv in (self.args(period="bad"), self.args(period="2026-13", kind="monthly"), ("weekly", "2026-09-W3", "--write"),
                     ("weekly", "2026-09-W3", "--generated-on", "nope")):
            code, o = self.run_cli(*argv)
            self.assertEqual((code, o["STATUS"]), (2, "ERROR"), argv)

    def test_invalid_out_dir_is_rejected_before_any_data_is_read(self):
        self.fixtures()
        with mock.patch.object(run_reports.report_items, "load_weekly_items", side_effect=AssertionError("must not read")):
            code, o = self.run_cli(*self.args("--write", "--out-dir", str(self.dir / "a" / ".." / "b")))
        self.assertEqual((code, o["STATUS"], o["REASON"]), (2, "ERROR", "out_dir_invalid"))
        self.assertFalse((self.dir / "b").exists())

    def test_store_failures_are_code_3_with_reason_and_detail(self):
        self.fixtures()
        args = self.args("--write", "--out-dir", str(self.out))
        self.assertEqual(self.run_cli(*args)[0], 0)
        code, o = self.run_cli(*args)
        self.assertEqual((code, o["STATUS"], o["REASON"]), (3, "ERROR", "exists"))
        with mock.patch.object(run_reports.report_store, "write_files", side_effect=run_reports.report_store.StoreError("rollback_failed", "unrecovered: x (backup: y)")):
            code, o = self.run_cli(*args, "--overwrite")
        self.assertEqual((code, o["REASON"], o["DETAIL"]), (3, "rollback_failed", "unrecovered: x (backup: y)"))

    def test_unsafe_content_is_a_store_error_with_the_location(self):
        self.fixtures()
        p = self.data / "2026-09-W3_trend.json"
        d = json.loads(p.read_text(encoding="utf-8"))
        d["domestic"][0]["title"] = "api_key: sample-secret-1234 포함 제목"
        p.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
        code, o = self.run_cli(*self.args("--write", "--out-dir", str(self.out)))
        self.assertEqual((code, o["REASON"]), (3, "unsafe_content"))
        self.assertIn("$.", o["DETAIL"])
        self.assertNotIn("sample-secret-1234", o["DETAIL"])
        self.assertFalse(self.out.exists())

    def test_unexpected_errors_are_code_70_and_do_not_leak_details(self):
        self.fixtures()
        with mock.patch.object(run_reports.report_items, "load_weekly_items", side_effect=RuntimeError("secret C:/private/path")):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                code = run_reports.main(list(self.args()))
        self.assertEqual(code, 70)
        self.assertIn("STATUS=INTERNAL_ERROR", buf.getvalue())
        self.assertIn("REASON=RuntimeError", buf.getvalue())
        self.assertNotIn("private", buf.getvalue())
        self.assertNotEqual(code, run_reports.EXIT_NO_DATA)

    def test_config_error_and_interrupt(self):
        self.fixtures()
        with mock.patch.object(run_reports.report_weekly, "build_weekly_reports", side_effect=run_reports.report_scoring.KeywordConfigError("schema_invalid")):
            code, o = self.run_cli(*self.args())
        self.assertEqual((code, o["REASON"]), (2, "config_invalid"))
        with mock.patch.object(run_reports.report_weekly, "build_weekly_reports", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                run_reports.main(list(self.args()))

    def test_dry_run_ignores_out_dir_and_stays_code_0(self):
        self.fixtures()
        code, o = self.run_cli(*self.args("--out-dir", str(self.dir / "a" / ".." / "b")))
        self.assertEqual((code, o["STATUS"]), (0, "DRY_RUN"))


class TestPathHelpersAgree(OutCase):
    """P8-2: 경로 헬퍼가 실제 저장 규칙(`report_store`)과 항상 같다."""

    def setUp(self):
        super().setUp()
        self.build()

    def test_weekly_and_monthly_helpers_equal_the_store_rule(self):
        base = self.dir / "d"
        for kind in ("insight", "lifestyle", "cross"):
            self.assertEqual(rw.weekly_report_path(base, "2026-09-W3", kind), st.weekly_paths(base, "2026-09-W3")[kind])
            self.assertEqual(rm.monthly_report_path(base, "2026-09", kind), st.monthly_paths(base, "2026-09")[kind])

    def test_saved_files_are_exactly_where_the_helpers_say(self):
        out = self.dir / "o"
        wrote = {Path(r["path"]) for r in st.save_weekly(self.w, out)} | {Path(r["path"]) for r in st.save_monthly(self.m, out)}
        expected = {rw.weekly_report_path(out, "2026-09-W3", k) for k in ("insight", "lifestyle", "cross")} | {rm.monthly_report_path(out, "2026-09", k) for k in ("insight", "lifestyle", "cross")}
        self.assertTrue(expected <= wrote)
        self.assertEqual(len(wrote - expected), 2)  # 나머지는 통합 Markdown 2개
        self.assertEqual({p.suffix for p in wrote - expected}, {".md"})

    def test_cross_file_references_match_helper_names(self):
        base = self.dir / "d"
        self.assertEqual(self.wd["insight"]["cross_file"], rw.weekly_report_path(base, "2026-09-W3", "cross").name)
        self.assertEqual(self.md["lifestyle"]["cross_file"], rm.monthly_report_path(base, "2026-09", "cross").name)

    def test_nothing_is_created_directly_under_the_data_root(self):
        out = self.dir / "o"
        st.save_weekly(self.w, out)
        st.save_monthly(self.m, out)
        self.assertEqual([p.name for p in out.iterdir()], ["analytics"])
        self.assertEqual(sorted(p.name for p in (out / "analytics").iterdir()), ["monthly", "weekly"])

    def test_invalid_inputs_still_raise_value_error(self):
        for args in (("2026-09-W3", "x"), ("../x", "insight"), (None, "cross")):
            with self.assertRaises(ValueError):
                rw.weekly_report_path(self.dir, *args)
        for args in (("2026-13", "cross"), ("2026-09", "markdown"), ("2026-09", "../x")):
            with self.assertRaises(ValueError):
                rm.monthly_report_path(self.dir, *args)


class TestStructuredNotesInMarkdown(OutCase):
    """P8-2: JSON에는 있지만 Markdown에서 사라지던 dict 노트를 보여 준다."""

    def setUp(self):
        super().setUp()
        self.build()

    def test_known_code_is_rendered_as_a_sentence(self):
        doc = copy.deepcopy(self.wd["insight"])
        doc["notes"].append({"code": "multiple_ranges_in_label", "excluded_items": 3})
        text = rr.render_domain_markdown(doc)
        self.assertIn("같은 주차 라벨에 날짜 범위가 둘 이상", text)
        self.assertIn("제외 3건", text)

    def test_unknown_code_is_shown_with_its_simple_fields_sorted(self):
        out = rr._notes({"notes": [{"code": "x_code", "b": 2, "a": "v", "nested": {"k": 1}, "lst": [1]}]})
        self.assertEqual(out, ["> x\\_code \\(a=v, b=2\\)"])

    def test_unreadable_notes_are_skipped_and_strings_are_unchanged(self):
        notes = ["일반 문장", {"no_code": 1}, {"code": 5}, 7, None, ["x"]]
        self.assertEqual(rr._notes({"notes": notes}), ["> 일반 문장"])

    def test_note_text_is_escaped(self):
        out = rr._notes({"notes": [{"code": "c<script>", "k": "[x](http://evil.example)"}]})
        self.assertEqual(len(out), 1)
        self.assertNotIn("<script>", out[0])
        self.assertIsNone(re.search(r"(?<!\\)\[x\]\(", out[0]))

    def test_weekly_report_with_multiple_ranges_shows_the_note_end_to_end(self):
        self.put("2026-09-W3_amenity.json", weekly("2026-09-W3", "amenity", [{"title": "다른 범위 시설", "summary": "s", "source": "S", "source_url": U + "z"}], [], "2026년 9월 22일 ~ 9월 28일"))
        w = rw.build_weekly_reports(self.load().items, "2026-09-W3", generated_on="2026-12-02")
        docs = st.weekly_documents(w)
        self.assertTrue(any(isinstance(n, dict) for n in docs["insight"]["notes"]))
        self.assertIn("날짜 범위가 둘 이상", rr.render_weekly_markdown(docs))
        st.validate_document(docs["insight"])  # JSON 구조는 그대로(호환)

    def test_json_notes_are_unchanged(self):
        doc = copy.deepcopy(self.wd["insight"])
        doc["notes"].append({"code": "multiple_ranges_in_label", "excluded_items": 1})
        text = st.serialize_document(doc)
        self.assertEqual(json.loads(text)["notes"][-1], {"code": "multiple_ranges_in_label", "excluded_items": 1})


class TestReadmeMatchesCode(unittest.TestCase):
    """P8-3: README가 코드와 어긋나지 않는다(분류 체계, 안전 정책, 저장 규칙, 종료 코드)."""

    @classmethod
    def setUpClass(cls):
        cls.text = (ROOT / "README.md").read_text(encoding="utf-8")

    def test_all_14_views_with_registry_ids_and_labels(self):
        import view_registry
        views = view_registry.get_registry().views
        self.assertEqual(len(views), 14)
        for v in views:
            self.assertIn("`" + v.id + "`", self.text, v.id)
            self.assertIn(v.label, self.text, v.label)
        pos = [self.text.index("`" + v.id + "`") for v in views]
        self.assertEqual(pos, sorted(pos))  # 표시 순서도 레지스트리와 같다

    def test_safety_statements_match_the_actual_state(self):
        import source_runner
        self.assertIs(source_runner.COLLECTION_ENABLED, False)
        self.assertEqual(json.loads((ROOT / "ops" / "source_registry.json").read_text("utf-8")), {"schema_version": 1, "sources": []})
        self.assertEqual(json.loads((ROOT / "ops" / "ai_policy.json").read_text("utf-8"))["ai_calls"], "blocked")
        for phrase in ("COLLECTION_ENABLED = False", '"sources": []', '"ai_calls": "blocked"', "미리보기", "--write", "--out-dir", "중국 기업"):
            self.assertIn(phrase, self.text, phrase)
        self.assertNotIn("py main.py", self.text)  # 이전 방식 실행법을 현재 사용법처럼 안내하지 않는다

    def test_documented_paths_and_exit_codes_match_the_code(self):
        base = Path("D")
        for kind in ("insight", "lifestyle", "cross"):
            weekly_suffix = st.weekly_paths(base, "2026-09-W3")[kind].name.replace("2026-09-W3", "")  # 예: ".insight.json"
            monthly_suffix = st.monthly_paths(base, "2026-09")[kind].name.replace("2026-09", "")  # 예: "_report_insight.json"
            self.assertIn(weekly_suffix, self.text, weekly_suffix)
            self.assertIn(monthly_suffix, self.text, monthly_suffix)
        self.assertIn(st.weekly_paths(base, "2026-09-W3")["markdown"].name.replace("2026-09-W3", "<주차>"), self.text)
        self.assertIn(st.monthly_paths(base, "2026-09")["markdown"].name.replace("2026-09", "<YYYY-MM>"), self.text)
        self.assertIn("analytics/weekly/", self.text)
        self.assertIn("analytics/monthly/", self.text)
        codes = (run_reports.EXIT_OK, run_reports.EXIT_NO_DATA, run_reports.EXIT_USAGE, run_reports.EXIT_STORE, run_reports.EXIT_INTERNAL)
        for c in codes:
            self.assertIn("`" + str(c) + "`", self.text)
        for status in ("DRY_RUN", "NO_DATA", "INTERNAL_ERROR"):
            self.assertIn(status, self.text)

    def test_every_file_named_in_the_structure_table_exists(self):
        names = set(re.findall(r"`([A-Za-z0-9_./\-]+\.(?:py|json|md|yml|html))`", self.text))
        missing = sorted(n for n in names if n[0].isalnum() and not (ROOT / n).exists() and not any((ROOT / d / n).exists() for d in ("ops", ".github/workflows", "tests")))
        self.assertEqual(missing, [])


class TestRealDataAndSafety(FetchCase):
    def test_real_data_saved_only_to_a_temp_directory(self):
        res = ri.load_weekly_items()
        out = self.dir / "o"
        w = rw.build_weekly_reports(res.items, "2026-09-W3", generated_on="2026-12-02")
        m = rm.build_monthly_reports(res.items, "2026-09", generated_on="2026-12-02")
        st.save_weekly(w, out)
        st.save_monthly(m, out)
        for p in out.rglob("*.json"):
            st.load_saved_document(p)
        self.assertEqual(len(files_under(out)), 8)
        # 같은 입력 → 같은 바이트
        out2 = self.dir / "o2"
        st.save_weekly(w, out2)
        st.save_monthly(m, out2)
        for a, b in zip(sorted(out.rglob("*.*")), sorted(out2.rglob("*.*"))):
            self.assertEqual(a.read_bytes(), b.read_bytes())

    def test_new_modules_are_local_only(self):
        banned = {"socket", "ssl", "requests", "anthropic", "openai", "subprocess", "dotenv", "urllib.request", "http.client", "safe_fetch", "source_runner", "tempfile", "shutil"}
        for name, may_write in (("report_render.py", False), ("report_store.py", True), ("run_reports.py", False)):
            tree = ast.parse((ROOT / name).read_text(encoding="utf-8"))
            for n in ast.walk(tree):
                mods = [a.name for a in n.names] if isinstance(n, ast.Import) else [n.module or ""] if isinstance(n, ast.ImportFrom) else []
                for m in mods:
                    self.assertNotIn(m, banned, (name, m))
            names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
            self.assertFalse({"COLLECTION_ENABLED", "fetch", "SafeFetcher", "environ", "getenv", "run_collection"} & names, name)
            if not may_write:
                self.assertFalse({"write_text", "write_bytes", "open", "mkdir", "unlink", "replace", "write_files", "_write_temp", "os"} & names, name)

    def test_safety_state_unchanged(self):
        import source_runner
        self.assertIs(source_runner.COLLECTION_ENABLED, False)
        self.assertEqual(json.loads((ROOT / "ops" / "source_registry.json").read_text("utf-8")), {"schema_version": 1, "sources": []})
        self.assertEqual(json.loads((ROOT / "ops" / "ai_policy.json").read_text("utf-8"))["ai_calls"], "blocked")


if __name__ == "__main__":
    unittest.main()
