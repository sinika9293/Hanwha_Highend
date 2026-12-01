"""P6 View Registry·분류·파싱 기반 테스트. 외부 네트워크·AI 호출 없음(FetchCase가 소켓 등을 차단하고 data/ops/api 해시를 비교)."""

import copy
import json
import unittest
from pathlib import Path

import source_registry
import source_runner
import view_pipeline as vp
import view_registry as vr
from lifestyle_schema import LIFESTYLE_CATEGORIES, LIFESTYLE_KEYS
from schema import SECTION_KEYS
from tests.test_safe_fetch import HOST, OTHER, OFF, FetchCase

ROOT = Path(__file__).resolve().parent.parent
RAW = json.loads((ROOT / "ops" / "view_registry.json").read_text(encoding="utf-8"))

LIFE_LABELS = ["Lifestyle 분석", "주거와 건축", "장인과 철학", "미식과 요리", "프라이빗 여행",
               "수집과 문화생활", "나만의 수집품", "숨겨진 고급", "건강 관리", "명품 생활용품"]


def bad(mutator):
    data = copy.deepcopy(RAW)
    mutator(data)
    return data


class TestRegistryContent(unittest.TestCase):
    def setUp(self):
        self.reg = vr.load_view_registry()

    def test_exactly_14_views(self):
        self.assertEqual(len(self.reg.views), 14)
        self.assertEqual(len(self.reg.domain_views("housing")), 4)
        self.assertEqual(len(self.reg.domain_views("lifestyle")), 10)

    def test_housing_four(self):
        got = [(v.id, v.label) for v in self.reg.views if v.domain == "housing"]
        self.assertEqual(got, [("trend", "트렌드"), ("amenity", "어메니티"), ("facility", "부대시설"), ("global_case", "개발 사례")])
        self.assertEqual(tuple(i for i, _ in got), SECTION_KEYS)

    def test_lifestyle_ten_names_and_keys_unchanged(self):
        life = [v for v in self.reg.views if v.domain == "lifestyle"]
        self.assertEqual([v.label for v in life], LIFE_LABELS)
        self.assertEqual([v.id for v in life], list(LIFESTYLE_KEYS))
        self.assertEqual({v.id: v.label for v in life}, dict(LIFESTYLE_CATEGORIES))

    def test_lifestyle_meaning_preserved(self):
        d = {v.id: v.description for v in self.reg.views}
        for key, words in {"lifestyle_trend": "VVIP", "architecture": "건축", "artisan": "공예", "gastronomy": "다이닝",
                           "private_travel": "여행", "culture": "미술품", "personal_collection": "수집", "hidden_luxury": "회원제",
                           "wellness": "웰니스", "luxury_goods": "가전"}.items():
            self.assertIn(words, d[key])

    def test_housing_descriptions(self):
        d = {v.id: v.description for v in self.reg.views}
        self.assertEqual(d["trend"], "주거시장·수요·상품·정책 변화")
        self.assertEqual(d["amenity"], "차별화 서비스·운영·호스피탈리티")
        self.assertEqual(d["facility"], "커뮤니티·레저·웰니스 등 공간 및 시설")
        self.assertEqual(d["global_case"], "국내외 실제 프로젝트·개발 계획·상품 기획")

    def test_all_active_with_keywords_and_tags(self):
        for v in self.reg.views:
            self.assertTrue(v.active)
            self.assertTrue(v.keywords)
            self.assertTrue(v.tags)
            self.assertTrue(set(v.tags) <= set(self.reg.tag_ids()))

    def test_every_common_tag_is_used_and_spans_domains(self):
        used = {t for v in self.reg.views for t in v.tags}
        self.assertEqual(used, set(self.reg.tag_ids()))
        shared = {t for t in used
                  if {v.domain for v in self.reg.views if t in v.tags} == set(vr.DOMAINS)}
        self.assertTrue({"luxury_premium", "wellness_health", "design_architecture"} <= shared)

    def test_ai_and_chinese_ai_terms_absent(self):
        text = (ROOT / "ops" / "view_registry.json").read_text(encoding="utf-8").lower()
        for w in ("qwen", "deepseek", "anthropic", "openai"):
            self.assertNotIn(w, text)

    def test_cached_getter(self):
        self.assertIs(vr.get_registry(), vr.get_registry())


class TestRegistryValidation(unittest.TestCase):
    def check(self, mutator, code):
        with self.assertRaises(vr.ViewRegistryError) as c:
            vr.parse_registry(bad(mutator))
        self.assertEqual(c.exception.code, code)

    def test_valid_passes(self):
        vr.parse_registry(copy.deepcopy(RAW))

    def test_duplicate_id(self):
        self.check(lambda d: d["views"][1].update(id="trend"), "duplicate_id")

    def test_duplicate_label(self):
        self.check(lambda d: d["views"][1].update(label="트렌드"), "duplicate_id")

    def test_missing_view(self):
        self.check(lambda d: d["views"].pop(), "count_mismatch")

    def test_extra_view(self):
        def m(d):
            v = copy.deepcopy(d["views"][-1])
            v.update(id="extra_view", label="추가")
            d["views"].append(v)
        self.check(m, "count_mismatch")

    def test_bad_domain(self):
        self.check(lambda d: d["views"][0].update(domain="finance"), "domain_invalid")

    def test_domain_swap_detected(self):
        def m(d):
            d["views"][0]["domain"] = "lifestyle"
            d["views"][4]["domain"] = "housing"
        self.check(m, "legacy_mismatch")

    def test_renamed_lifestyle_label_rejected(self):
        self.check(lambda d: d["views"][5].update(label="건축과 주거"), "legacy_mismatch")

    def test_changed_key_rejected(self):
        self.check(lambda d: d["views"][5].update(id="architecture2"), "legacy_mismatch")

    def test_reordered_rejected(self):
        def m(d):
            d["views"][4], d["views"][5] = d["views"][5], d["views"][4]
        self.check(m, "legacy_mismatch")

    def test_unknown_tag(self):
        self.check(lambda d: d["views"][0].update(tags=["nope"]), "tag_unknown")

    def test_empty_or_duplicate_keywords(self):
        self.check(lambda d: d["views"][0].update(keywords=[]), "keyword_invalid")
        self.check(lambda d: d["views"][0].update(keywords=["청약", "청약"]), "keyword_invalid")
        self.check(lambda d: d["views"][0].update(keywords=[1]), "keyword_invalid")

    def test_schema_errors(self):
        self.check(lambda d: d.update(extra=1), "schema_invalid")
        self.check(lambda d: d.update(schema_version=2), "schema_invalid")
        self.check(lambda d: d["views"][0].update(active="yes"), "schema_invalid")
        self.check(lambda d: d["views"][0].pop("tags"), "schema_invalid")
        self.check(lambda d: d["views"][0].update(unknown=1), "schema_invalid")
        self.check(lambda d: d["views"][0].update(id="Bad-ID"), "schema_invalid")
        self.check(lambda d: d.update(common_tags={}), "schema_invalid")

    def test_non_dict(self):
        for x in (None, [], "x", 1):
            with self.assertRaises(vr.ViewRegistryError):
                vr.parse_registry(x)


class TestClassify(unittest.TestCase):
    def test_housing_only_domain(self):
        m = vr.classify("압구정 신규 분양 청약 경쟁률과 커뮤니티 시설 스파", domain="housing")
        self.assertTrue(m)
        self.assertTrue(all(x.domain == "housing" for x in m))
        self.assertEqual({x.view_id for x in m}, {"trend", "facility"})

    def test_domains_do_not_mix(self):
        text = "미쉐린 파인다이닝 셰프 프라이빗 다이닝"
        self.assertEqual(vr.classify(text, domain="housing"), ())
        self.assertEqual([x.view_id for x in vr.classify(text, domain="lifestyle")], ["gastronomy"])

    def test_multi_classification_across_domains(self):
        m = vr.classify("웰니스 스파가 있는 커뮤니티 시설과 안티에이징 헬스케어")
        self.assertEqual({x.domain for x in m}, {"housing", "lifestyle"})
        tags = vr.tags_for(m)
        self.assertIn("wellness_health", tags)

    def test_ascii_keyword_word_boundary(self):
        self.assertEqual(vr.classify("revipvip lounge", domain="lifestyle"), ())
        self.assertTrue(vr.classify("a VVIP event", domain="lifestyle"))

    def test_edge_inputs(self):
        for x in (None, "", 5, b"x"):
            self.assertEqual(vr.classify(x), ())
        self.assertEqual(vr.classify("청약", domain="other"), ())

    def test_inactive_view_excluded(self):
        data = bad(lambda d: d["views"][0].update(active=False))
        reg = vr.parse_registry(data)
        self.assertEqual(vr.classify("청약 분양", domain="housing", registry=reg), ())
        self.assertEqual(len(reg.domain_views("housing")), 3)
        self.assertEqual(len(reg.domain_views("housing", active_only=False)), 4)

    def test_cross_tag_counts(self):
        r = vr.cross_tag_counts({"housing": ["스파 커뮤니티 시설 신규 분양"], "lifestyle": ["웰니스 리조트 안티에이징"]})
        self.assertIn("wellness_health", r["shared"])
        self.assertEqual(r["counts"]["wellness_health"]["housing"], 1)
        self.assertEqual(r["counts"]["wellness_health"]["lifestyle"], 1)
        self.assertEqual(vr.cross_tag_counts({"bogus": ["청약"]})["shared"], ())


def page(title, paras, published="2026-11-20"):
    body = "".join(f"<p>{p}</p>" for p in paras)
    return (f"<html><head><title>{title} - Site</title><meta property='og:title' content='{title}'>"
            f"<meta property='article:published_time' content='{published}'><script>var x='<p>no</p>';</script></head>"
            f"<body><h1>{title}</h1>{body}<style>p{{}}</style></body></html>")


A_URL = f"https://{HOST}/news/1"
B_URL = f"https://{HOST}/news/2"
TEXT = ["강남 신규 분양 단지가 컨시어지 서비스와 스파 커뮤니티 시설을 도입했다.", "청약 경쟁률이 높았다."]


class TestParser(unittest.TestCase):
    def test_parse(self):
        p = vp.parse_article_html(page("제목 하나", TEXT))
        self.assertEqual(p.title, "제목 하나")
        self.assertIn("컨시어지", p.text)
        self.assertNotIn("no", p.text.split())
        self.assertEqual(p.published, "2026-11-20")

    def test_empty_and_invalid(self):
        for h in ("", "<html></html>", "<h1>t</h1>", "<p>only body</p>"):
            with self.assertRaises(vp.ParseFailure) as c:
                vp.parse_article_html(h)
            self.assertEqual(c.exception.code, "parse_empty")
        with self.assertRaises(vp.ParseFailure) as c:
            vp.parse_article_html(None)
        self.assertEqual(c.exception.code, "parse_invalid")

    def test_malformed_html_does_not_crash(self):
        p = vp.parse_article_html("<h1>제목<p>본문 <b>굵게</h1></p><p>둘째")
        self.assertTrue(p.title)


class TestPipeline(FetchCase):
    def doc(self, url=A_URL, sid="news_a", html=None, ctype="text/html; charset=utf-8"):
        return vp.Document(sid, url, ctype, html if html is not None else page("신규 분양 소식", TEXT))

    def setUp(self):
        super().setUp()
        self.use_registry()
        reg = json.loads(Path(source_registry.REGISTRY_PATH).read_text(encoding="utf-8"))
        self.sid = reg["sources"][0]["id"]

    def run_docs(self, docs, use="summary"):
        return vp.process_documents(docs, use).results

    def test_real_registry_blocks_everything(self):
        import unittest.mock as m
        with m.patch.object(source_registry, "REGISTRY_PATH", str(ROOT / "ops" / "source_registry.json")):
            r = self.run_docs([self.doc(sid=self.sid)])
        self.assertFalse(r[0].ok)
        self.assertEqual(r[0].code, "source_unregistered")

    def test_allowed_item_classified_and_tagged(self):
        r = self.run_docs([self.doc(sid=self.sid)])[0]
        self.assertTrue(r.ok, r.code)
        self.assertEqual({m.view_id for m in r.views if m.domain == "housing"} >= {"trend"}, True)
        self.assertIn("luxury_premium", r.tags)
        self.assertEqual(r.text, "")
        self.assertTrue(r.summary)

    def test_use_limits_output(self):
        link = self.run_docs([self.doc(sid=self.sid)], use="link")
        self.assertTrue(link[0].ok)
        self.assertEqual((link[0].title, link[0].summary, link[0].text), ("", "", ""))
        title = self.run_docs([self.doc(sid=self.sid)], use="title")[0]
        self.assertTrue(title.title)
        self.assertEqual(title.summary, "")

    def test_rich_use_not_permitted_for_terms_permit(self):
        for use in ("excerpt", "full_text"):
            r = self.run_docs([self.doc(sid=self.sid)], use=use)[0]
            self.assertFalse(r.ok)
            self.assertEqual(r.code, "use_not_permitted")

    def test_unregistered_disabled_and_mismatch(self):
        self.assertEqual(self.run_docs([self.doc(sid="nope")])[0].code, "source_unregistered")
        self.assertFalse(self.run_docs([self.doc(url=f"https://{OFF}/x", sid="news_off")])[0].ok)
        self.assertEqual(self.run_docs([self.doc(url=f"https://{OTHER}/x", sid=self.sid)])[0].code, "source_mismatch")
        self.assertFalse(self.run_docs([self.doc(url=f"http://{HOST}/x", sid=self.sid)])[0].ok)
        self.assertFalse(self.run_docs([self.doc(url=f"https://unknown.example.org/x", sid=self.sid)])[0].ok)

    def test_failures_are_isolated(self):
        docs = [self.doc(sid=self.sid, ctype="application/pdf"), self.doc(url=B_URL, sid=self.sid, html="<html></html>"),
                self.doc(sid=self.sid), "garbage", None]
        r = self.run_docs(docs)
        self.assertEqual([x.code for x in r][:2], ["content_type_unsupported", "parse_empty"])
        self.assertTrue(r[2].ok)
        self.assertEqual([x.code for x in r][3:], ["invalid_input", "invalid_input"])

    def test_too_large(self):
        big = page("제목 크게", ["가" * (vp.MAX_BODY_BYTES // 3 + 10)])
        self.assertEqual(self.run_docs([self.doc(sid=self.sid, html=big)])[0].code, "too_large")

    def test_duplicates(self):
        d1 = self.doc(sid=self.sid)
        same_url = self.doc(sid=self.sid)
        copy_other_url = self.doc(url=B_URL, sid=self.sid)  # 같은 본문, 다른 URL
        r = self.run_docs([d1, same_url, copy_other_url])
        self.assertEqual([x.code for x in r], ["ok", "duplicate", "duplicate"])

    def test_distinct_articles_kept(self):
        d2 = self.doc(url=B_URL, sid=self.sid, html=page("다른 기사 제목", ["전혀 다른 본문 내용 청약 정책."]))
        r = self.run_docs([self.doc(sid=self.sid), d2])
        self.assertEqual([x.code for x in r], ["ok", "ok"])

    def test_invalid_inputs(self):
        self.assertEqual(vp.process_documents([], "nope").code, "invalid_input")
        self.assertEqual(vp.process_documents("x", "link").code, "invalid_input")
        self.assertEqual(vp.process_documents([None] * (vp.MAX_DOCUMENTS + 1), "link").code, "too_many_documents")

    def test_discover_targets(self):
        listing = (f"<a href='/news/1'>a</a><a href='https://{OTHER}/z'>x</a><a href='/news/1#top'>dup</a>"
                   f"<a href='http://{HOST}/insecure'>i</a><a href='/news/2?utm=1'>b</a><a href='javascript:x'>j</a>")
        t = vp.discover_targets(self.sid, f"https://{HOST}/list", listing)
        self.assertEqual([x.url for x in t], [A_URL])
        self.assertTrue(all(isinstance(x, source_runner.Target) and x.source_id == self.sid for x in t))
        self.assertTrue(all(HOST in x.url and x.url.startswith("https://") for x in t))
        self.assertEqual(vp.discover_targets("nope", f"https://{HOST}/list", listing), ())
        self.assertEqual(vp.discover_targets(self.sid, f"https://{OTHER}/list", listing), ())
        self.assertEqual(vp.discover_targets(self.sid, None, listing), ())


class TestSafetyInvariants(unittest.TestCase):
    def test_p5_switches_unchanged(self):
        self.assertIs(source_runner.COLLECTION_ENABLED, False)
        self.assertEqual(json.loads((ROOT / "ops" / "source_registry.json").read_text("utf-8")),
                         {"schema_version": 1, "sources": []})
        self.assertEqual(json.loads((ROOT / "ops" / "ai_policy.json").read_text("utf-8")),
                         {"schema_version": 1, "ai_calls": "blocked", "approved_providers": []})

    def test_new_modules_have_no_network_or_ai_imports(self):
        import ast
        banned = {"socket", "http", "urllib.request", "ssl", "requests", "anthropic", "openai", "subprocess", "dotenv", "os.environ"}
        for name in ("view_registry.py", "view_pipeline.py"):
            tree = ast.parse((ROOT / name).read_text(encoding="utf-8"))
            for n in ast.walk(tree):
                if isinstance(n, ast.Import):
                    mods = [a.name for a in n.names]
                elif isinstance(n, ast.ImportFrom):
                    mods = [n.module or ""]
                else:
                    continue
                for m in mods:
                    self.assertNotIn(m, banned, name)
                    self.assertFalse(m.startswith("http.client") or m == "safe_fetch", (name, m))
            self.assertNotIn("environ", (ROOT / name).read_text(encoding="utf-8"))

    def test_p5_files_untouched_by_p6(self):
        # P6는 신규 파일만 추가한다: 신규 모듈이 P5 모듈을 수정하는 코드를 갖지 않는다
        src = (ROOT / "view_pipeline.py").read_text(encoding="utf-8")
        import ast
        tree = ast.parse(src)
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        self.assertFalse({"COLLECTION_ENABLED", "fetch", "SafeFetcher", "run_collection"} & names)


if __name__ == "__main__":
    unittest.main()
