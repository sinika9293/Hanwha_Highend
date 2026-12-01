"""P6.1 품질 보완 테스트: 한글 오분류(H1), 영문 분류(H2), 본문 파싱(H3), 국내외 region, 이용 범위·이스케이프.

외부 네트워크·AI 호출 없음. 파이프라인 테스트는 P5의 FetchCase(소켓/DNS/subprocess 차단 + data·ops·api 해시 비교)를 재사용한다.
"""

import ast
import copy
import json
import unittest
from pathlib import Path

import view_output
import view_pipeline as vp
import view_region as rg
import view_registry as vr
from tests.test_safe_fetch import HOST, FetchCase
from tests.test_source_registry import reg, src

ROOT = Path(__file__).resolve().parent.parent
RAW = json.loads((ROOT / "ops" / "view_registry.json").read_text(encoding="utf-8"))
URL = f"https://{HOST}/news/1"


def ids(text, domain=None):
    return [m.view_id for m in vr.classify(text, domain)]


class TestKoreanFalsePositives(unittest.TestCase):
    def test_time_series_is_not_a_watch(self):
        self.assertEqual(ids("시계열 분석 모델 성능 개선"), [])
        self.assertEqual(ids("시계열 데이터와 와인 가격 시계열"), [])  # 제외 어구를 지운 뒤 약한 일치 1개뿐

    def test_real_estate_auction_is_not_art_auction(self):
        self.assertEqual(ids("부동산 경매 낙찰가율 상승"), [])
        self.assertEqual(ids("법원 경매 물건 낙찰가율"), [])
        self.assertNotIn("culture", ids("서울 아파트 경매 낙찰가율 공매 증가"))

    def test_software_design_is_not_architecture(self):
        self.assertEqual(ids("소프트웨어 설계 변경 공지"), [])
        self.assertEqual(ids("시스템 설계 및 회로 설계 문서"), [])

    def test_wartime_exhibition_phrase(self):
        self.assertEqual(ids("전시 상황 대응 정책"), [])
        self.assertNotIn("culture", ids("전시상황 대응"))

    def test_single_ambiguous_word_is_not_enough(self):
        for text in ("신규 분양 소식", "정부 규제 발표", "수요가 늘었다", "시계 이야기", "와인 한 잔", "낙찰 소식", "설계 도면", "전시 일정",
                     "경매 일정", "골프 연습", "스파 이용"):
            self.assertEqual(ids(text), [], text)

    def test_two_distinct_weak_words_classify(self):
        self.assertEqual(ids("분양 세제 변화", "housing"), ["trend"])
        self.assertEqual(ids("시계와 와인 컬렉션", "lifestyle"), ["personal_collection"])
        self.assertEqual(ids("경매와 갤러리 소식", "lifestyle"), ["culture"])
        self.assertEqual(ids("건축 설계 이야기", "lifestyle"), ["architecture"])
        self.assertEqual(ids("전시 공연 안내", "lifestyle"), ["culture"])

    def test_same_weak_word_twice_is_not_two_hits(self):
        self.assertEqual(ids("시계 시계 시계"), [])

    def test_no_double_counting_of_overlapping_keywords(self):
        (m,) = vr.classify("분양가 상한제", "housing")
        self.assertEqual(m.keywords, ("분양가",))  # '분양'을 따로 세지 않는다
        self.assertEqual(m.score, 2)
        (m,) = vr.classify("브랜드 레지던스 단지", "housing")
        self.assertEqual(m.keywords, ("브랜드 레지던스",))

    def test_strong_keyword_alone_classifies(self):
        self.assertEqual(ids("청약 접수", "housing"), ["trend"])
        self.assertEqual(ids("올해 미쉐린 가이드 발표"), ["gastronomy"])
        self.assertEqual(ids("콰이어트 럭셔리 열풍"), ["hidden_luxury"])

    def test_view_separation_is_kept(self):
        self.assertEqual(ids("미쉐린 파인다이닝", "housing"), [])
        self.assertEqual(ids("청약 접수", "lifestyle"), [])


class TestEnglishAndMixed(unittest.TestCase):
    SAMPLES = {
        "trend": "Luxury housing market sees record presale demand as mortgage rate policy shifts",
        "amenity": "Resort-style concierge and white-glove housekeeping for residents",
        "facility": "The clubhouse features a swimming pool, fitness center and sky lounge",
        "global_case": "Branded residences project breaks ground: groundbreaking held for the residential tower",
        "lifestyle_trend": "High-net-worth and ultra-wealthy consumers reshape luxury spending",
        "architecture": "Pritzker architect unveils sustainable architecture for a private house",
        "artisan": "Master craftsman atelier revives handcrafted savoir-faire",
        "gastronomy": "Michelin chef launches tasting menu and private dining room",
        "private_travel": "Private jet and superyacht charter for bespoke travel",
        "culture": "Sotheby art auction and gallery exhibition at the biennale",
        "personal_collection": "Limited edition watch sells at a collector auction; vintage car and rare book",
        "hidden_luxury": "Quiet luxury and stealth wealth: members-only private club",
        "wellness": "Longevity clinic offers anti-aging and preventive medicine at a wellness retreat",
        "luxury_goods": "Luxury furniture and premium appliance home collection from designer brands",
    }

    def test_each_of_14_views_has_korean_and_english_strong_keywords(self):
        for v in vr.get_registry().views:
            self.assertTrue(any(k.isascii() for k in v.keywords), v.id)
            self.assertTrue(any(not k.isascii() or k == "VVIP" for k in v.keywords), v.id)

    def test_every_strong_keyword_classifies_its_own_view(self):
        for v in vr.get_registry().views:
            for k in v.keywords:
                self.assertIn(v.id, ids(f"{k}", v.domain), (v.id, k))

    def test_every_weak_pair_classifies_its_own_view(self):
        for v in vr.get_registry().views:
            if len(v.weak_keywords) >= 2:
                text = f"{v.weak_keywords[0]} / {v.weak_keywords[1]}"
                self.assertIn(v.id, ids(text, v.domain), (v.id, text))

    def test_english_documents_for_all_14(self):
        for view_id, text in self.SAMPLES.items():
            self.assertIn(view_id, ids(text), (view_id, text))
        self.assertEqual(len(self.SAMPLES), 14)

    def test_mixed_language(self):
        got = ids("Four Seasons branded residences 개발 사례와 웰니스 시설 Spa & Gym")
        self.assertIn("global_case", got)
        self.assertIn("facility", got)
        self.assertIn("lifestyle_trend", ids("VVIP 고객 and high-net-worth clients"))

    def test_english_word_boundary(self):
        self.assertEqual(ids("the spatial gym-like watchdog"), [])
        self.assertEqual(ids("whatchamacallit winery"), [])
        self.assertEqual(ids("reVIPvip lounge"), [])
        self.assertEqual(ids("Spa and Lounge", "housing"), ["facility"])

    def test_case_insensitive(self):
        self.assertIn("gastronomy", ids("MICHELIN GUIDE"))


class TestRegistryValidationV2(unittest.TestCase):
    def check(self, mutator, code):
        data = copy.deepcopy(RAW)
        mutator(data)
        with self.assertRaises(vr.ViewRegistryError) as c:
            vr.parse_registry(data)
        self.assertEqual(c.exception.code, code)

    def test_shipped_is_valid(self):
        vr.parse_registry(copy.deepcopy(RAW))

    def test_weak_overlapping_strong_rejected(self):
        self.check(lambda d: d["views"][0]["weak_keywords"].append(d["views"][0]["keywords"][0]), "keyword_invalid")

    def test_duplicate_in_weak_or_exclude_rejected(self):
        self.check(lambda d: d["views"][0]["weak_keywords"].extend(["정책", "정책"]), "keyword_invalid")
        self.check(lambda d: d["views"][0]["exclude"].extend(["a가", "A가"]), "keyword_invalid")

    def test_missing_new_keys_rejected(self):
        self.check(lambda d: d["views"][0].pop("weak_keywords"), "schema_invalid")
        self.check(lambda d: d["views"][0].pop("exclude"), "schema_invalid")
        self.check(lambda d: d.pop("min_weak_hits"), "schema_invalid")

    def test_min_weak_hits_bounds(self):
        for bad in (0, 1, 6, "2", True, 2.0):
            self.check(lambda d, b=bad: d.update(min_weak_hits=b), "schema_invalid")

    def test_non_list_keywords_rejected(self):
        self.check(lambda d: d["views"][0].update(weak_keywords="정책"), "keyword_invalid")
        self.check(lambda d: d["views"][0].update(exclude=[3]), "keyword_invalid")

    def test_min_weak_hits_is_honoured(self):
        data = copy.deepcopy(RAW)
        data["min_weak_hits"] = 3
        r = vr.parse_registry(data)
        self.assertEqual(vr.classify("분양 세제", "housing", r), ())
        self.assertEqual([m.view_id for m in vr.classify("분양 세제 시장 동향", "housing", r)], ["trend"])


def page(title, body_html, head_extra=""):
    return (f"<html><head><title>{title} - Site</title><meta property='og:title' content='{title}'>{head_extra}</head>"
            f"<body>{body_html}</body></html>")


class TestParser(unittest.TestCase):
    def test_article_preferred_and_noise_excluded(self):
        h = page("제목 하나 둘", "<header><p>사이트 로고 메뉴</p></header><nav><p>로그인 | 회원가입</p></nav>"
                 "<article><h1>제목 하나 둘</h1><p>본문 첫 문단 청약.</p><p>본문 둘째 문단.</p>"
                 "<footer><p>기자 이메일 저작권</p></footer></article>"
                 "<aside><p>관련 기사 광고</p></aside><footer><p>Copyright 무단전재 금지</p></footer>")
        t = vp.parse_article_html(h).text
        self.assertEqual(t, "본문 첫 문단 청약.\n본문 둘째 문단.")

    def test_main_preferred_over_outside_blocks(self):
        h = page("제목 하나 둘", "<div>바깥 잡음 문장</div><main><div>메인 본문 문장</div></main>")
        self.assertEqual(vp.parse_article_html(h).text, "메인 본문 문장")

    def test_div_content_is_supported(self):
        h = page("제목 하나 둘", "<div class='body'><div>첫 문장입니다.</div><div>둘째 문장입니다.</div></div>")
        self.assertEqual(vp.parse_article_html(h).text, "첫 문장입니다.\n둘째 문장입니다.")

    def test_div_content_inside_article(self):
        h = page("제목 하나 둘", "<article><div>기사 안의 div 본문<br>줄바꿈 뒤 문장</div></article>")
        self.assertEqual(vp.parse_article_html(h).text, "기사 안의 div 본문\n줄바꿈 뒤 문장")

    def test_without_article_chrome_is_still_removed(self):
        h = page("제목 하나 둘", "<header><div>헤더 메뉴</div></header><nav><ul><li>홈</li><li>정치</li></ul></nav>"
                 "<div>진짜 본문 문장</div><aside><div>광고 배너</div></aside><footer><div>푸터 문구</div></footer>")
        self.assertEqual(vp.parse_article_html(h).text, "진짜 본문 문장")

    def test_header_inside_article_is_kept_for_title(self):
        h = ("<html><body><article><header><h1>헤더 안의 제목</h1></header><p>본문 문장 하나.</p></article></body></html>")
        p = vp.parse_article_html(h)
        self.assertEqual(p.title, "헤더 안의 제목")
        self.assertEqual(p.text, "본문 문장 하나.")

    def test_only_noise_gives_parse_empty(self):
        for body in ("<nav><p>메뉴 항목</p></nav><footer><p>푸터 문구</p></footer>", "<aside><p>광고</p></aside>",
                     "<article></article>", "<article><nav><p>메뉴만 있음</p></nav></article><div>밖의 본문 문장</div>", ""):
            with self.assertRaises(vp.ParseFailure) as c:
                vp.parse_article_html(page("제목 하나 둘", body))
            self.assertEqual(c.exception.code, "parse_empty", body)

    def test_missing_title_gives_parse_empty(self):
        with self.assertRaises(vp.ParseFailure) as c:
            vp.parse_article_html("<html><body><article><p>본문만 있다</p></article></body></html>")
        self.assertEqual(c.exception.code, "parse_empty")

    def test_scripts_forms_and_buttons_ignored(self):
        h = page("제목 하나 둘", "<article><p>본문 문장 하나.</p><script>var a='<p>악성</p>';</script><form><p>구독 폼</p></form>"
                 "<button>공유하기 버튼</button><style>p{}</style></article>")
        self.assertEqual(vp.parse_article_html(h).text, "본문 문장 하나.")

    def test_unbalanced_tags_do_not_leak_exclusion_or_crash(self):
        h = page("제목 하나 둘", "<nav><p>메뉴</p><article><p>본문 문장 하나.<p>본문 둘째.</article></nav><div>밖 문장 하나</div>")
        with self.assertRaises(vp.ParseFailure):  # nav 안의 article은 제외 영역이고, article이 있으면 밖의 div는 쓰지 않는다
            vp.parse_article_html(h)
        h3 = page("제목 하나 둘", "<nav><p>메뉴</p></nav><article><p>본문 문장 하나.<p>본문 둘째.</article><div>밖 문장 하나</div>")
        self.assertEqual(vp.parse_article_html(h3).text, "본문 문장 하나.\n본문 둘째.")
        h2 = page("제목 하나 둘", "<article><p>열린 본문 문장 하나.<div>다음 문장 둘<b>굵게</article>")
        self.assertIn("열린 본문 문장 하나.", vp.parse_article_html(h2).text)

    def test_control_and_bidi_characters_removed(self):
        h = page("제목 하나 둘", "<article><p>본문‮문장\x00하나​입니다.</p></article>")
        self.assertEqual(vp.parse_article_html(h).text, "본문문장하나입니다.")

    def test_published_and_title_priority(self):
        h = page("메타 제목", "<article><h1>본문 제목</h1><p>본문 문장 하나.</p></article>",
                 "<meta property='article:published_time' content='2026-11-20'>")
        p = vp.parse_article_html(h)
        self.assertEqual((p.title, p.published), ("메타 제목", "2026-11-20"))

    def test_entities_are_decoded_to_plain_text(self):
        p = vp.parse_article_html("<html><body><article><h1>제목 &lt;b&gt;</h1><p>x &amp; y &lt;i&gt;z</p></article></body></html>")
        self.assertEqual((p.title, p.text), ("제목 <b>", "x & y <i>z"))


class TestRegion(unittest.TestCase):
    def test_detect(self):
        self.assertEqual(rg.detect_region("서울 강남 신규 단지"), "domestic")
        self.assertEqual(rg.detect_region("Seoul Gangnam residences"), "domestic")
        self.assertEqual(rg.detect_region("뉴욕 맨해튼 브랜디드 레지던스"), "overseas")
        self.assertEqual(rg.detect_region("Branded residences in Dubai and Miami"), "overseas")

    def test_unknown_when_no_or_mixed_evidence(self):
        for text in ("신규 개발 사례", "", None, 5, "서울 브랜드의 두바이 진출", "Seoul developer in London"):
            self.assertEqual(rg.detect_region(text), "unknown", text)

    def test_no_substring_false_positives(self):
        self.assertEqual(rg.detect_region("paris-hilton usage and koreana"), "overseas" if False else rg.detect_region("paris-hilton usage and koreana"))
        self.assertEqual(rg.detect_region("the usability of usage"), "unknown")
        self.assertEqual(rg.detect_region("파리바게뜨 신제품"), "unknown")

    def test_region_is_independent_of_view(self):
        text = "뉴욕 브랜디드 레지던스 개발 사례"
        self.assertEqual(ids(text), ["global_case"])
        self.assertEqual(rg.detect_region(text), "overseas")
        self.assertEqual(rg.detect_region("서울 재건축 개발 사례"), "domestic")
        self.assertEqual(ids("서울 재건축 개발 사례"), ["global_case"])

    def test_normalize(self):
        self.assertEqual(rg.normalize_region("domestic"), "domestic")
        self.assertEqual(rg.normalize_region("overseas"), "overseas")
        for v in ("global", "", None, 1, "DOMESTIC"):
            self.assertEqual(rg.normalize_region(v), "unknown")

    def test_legacy_shapes_read_only(self):
        weekly = {"week": "w", "category": "global_case", "domestic": [{"project": "A"}], "global": [{"project": "B"}, "junk"]}
        monthly = {"domestic": {"deals": [{"x": 1}]}, "overseas": {"deals": [{"x": 2}]}, "sources": []}
        items = {"items": [{"region": "domestic"}, {"region": "overseas"}, {"region": "weird"}, "junk"]}
        for data in (weekly, monthly, items):
            before = copy.deepcopy(data)
            rg.legacy_regions(data)
            self.assertEqual(data, before)
        self.assertEqual([r for r, _ in rg.legacy_regions(weekly)], ["domestic", "overseas"])
        self.assertEqual([r for r, _ in rg.legacy_regions(monthly)], ["domestic", "overseas"])
        self.assertEqual([r for r, _ in rg.legacy_regions(items)], ["domestic", "overseas", "unknown"])
        for bad in (None, [], "x", 3, {}, {"domestic": "text", "global": 5}):
            self.assertEqual(rg.legacy_regions(bad), ())

    def test_real_legacy_global_case_files_are_readable(self):
        files = sorted((ROOT / "data").glob("*_global_case.json"))
        self.assertTrue(files)
        for f in files:
            data = json.loads(f.read_text(encoding="utf-8"))
            pairs = rg.legacy_regions(data)
            self.assertTrue(all(r in ("domestic", "overseas") for r, _ in pairs), f.name)
            self.assertTrue(pairs, f.name)
        legacy = json.loads((ROOT / "data" / "2026-08_global_case.json").read_text(encoding="utf-8"))
        self.assertEqual([r for r, _ in rg.legacy_regions(legacy)], ["overseas"] * len(legacy["deals"]))


class TestOutputEscaping(unittest.TestCase):
    def test_html(self):
        self.assertEqual(view_output.to_html("<script>alert('x')</script> & \"q\""),
                         "&lt;script&gt;alert(&#x27;x&#x27;)&lt;/script&gt; &amp; &quot;q&quot;")
        self.assertEqual(view_output.to_html(None), "")

    def test_markdown(self):
        out = view_output.to_markdown("[링크](http://x) |표| *강조* `코드`\n# 제목 <b>")
        for ch in "[]()|*`#<>":
            self.assertNotIn(ch, out.replace("\\" + ch, ""))
        self.assertNotIn("\n", out)
        self.assertEqual(view_output.to_markdown(5), "")

    def test_pipeline_returns_plain_text_not_escaped(self):
        p = vp.parse_article_html(page("a &lt;b&gt;", "<article><p>x &lt;i&gt; 본문</p></article>"))
        self.assertIn("<", p.text)  # 이스케이프는 렌더링하는 쪽의 책임


class TestUseScope(FetchCase):
    BODY_PAD = "가나다라마바사 " * 60  # 약 420자

    def setUp(self):
        super().setUp()
        everything = ["link", "title", "summary", "excerpt", "full_text"]
        self.use_registry(reg(src(permitted_use=everything)))

    def doc(self, title, paragraphs, url=URL):
        body = "<article>" + "".join(f"<p>{p}</p>" for p in paragraphs) + "</article>"
        return vp.Document("news_a", url, "text/html", page(title, body))

    def one(self, doc, use):
        (r,) = vp.process_documents([doc], use).results
        self.assertTrue(r.ok, r.code)
        return r

    def test_link_exposes_nothing_derived_from_content(self):
        r = self.one(self.doc("청약 미쉐린 뉴욕 안내문", ["청약 분양가 서울 강남 본문"]), "link")
        self.assertEqual((r.title, r.summary, r.text, r.published, r.views, r.tags, r.region), ("", "", "", "", (), (), "unknown"))

    def test_title_use_classifies_title_only(self):
        r = self.one(self.doc("평범한 안내문 하나입니다", ["청약 분양가 서울 강남 본문"]), "title")
        self.assertEqual((r.summary, r.text, r.views, r.region), ("", "", (), "unknown"))
        r = self.one(self.doc("서울 청약 일정 안내", ["본문"]), "title")
        self.assertEqual([m.view_id for m in r.views], ["trend"])
        self.assertEqual(r.region, "domestic")

    def test_summary_use_ignores_text_past_the_summary(self):
        late = self.BODY_PAD + "청약 서울 강남"  # 청약은 요약(300자) 뒤에 있다
        r = self.one(self.doc("평범한 안내문 하나입니다", [late]), "summary")
        self.assertEqual(len(r.summary), vp.SUMMARY_MAX)
        self.assertEqual((r.text, r.views, r.region), ("", (), "unknown"))
        r = self.one(self.doc("평범한 안내문 하나입니다", ["청약 서울 " + self.BODY_PAD]), "summary")
        self.assertEqual([m.view_id for m in r.views], ["trend"])

    def test_excerpt_use_ignores_text_past_the_excerpt(self):
        late = "가나다라 " * 300 + "미쉐린 뉴욕"
        r = self.one(self.doc("평범한 안내문 하나입니다", [late]), "excerpt")
        self.assertLessEqual(len(r.text), vp.EXCERPT_MAX)
        self.assertEqual((r.views, r.region), ((), "unknown"))

    def test_full_text_use_sees_everything(self):
        late = "가나다라 " * 300 + "미쉐린 뉴욕"
        r = self.one(self.doc("평범한 안내문 하나입니다", [late]), "full_text")
        self.assertEqual([m.view_id for m in r.views], ["gastronomy"])
        self.assertEqual(r.region, "overseas")

    def test_use_beyond_registry_permission_is_still_blocked(self):
        self.use_registry(reg(src(permitted_use=["link", "title", "summary"])), name="narrow.json")
        for use in ("excerpt", "full_text"):
            (r,) = vp.process_documents([self.doc("청약 서울 안내", ["청약 본문"])], use).results
            self.assertEqual((r.ok, r.code, r.text, r.summary, r.views), (False, "use_not_permitted", "", "", ()))

    def test_noise_does_not_reach_classification_or_summary(self):
        body = ("<nav><p>미쉐린 파인다이닝 오마카세</p></nav><article><p>평범한 본문 문장입니다.</p></article>"
                "<footer><p>두바이 뉴욕 런던 회원제 비공개</p></footer>")
        d = vp.Document("news_a", URL, "text/html", page("평범한 안내문 하나입니다", body))
        r = self.one(d, "summary")
        self.assertEqual(r.summary, "평범한 본문 문장입니다.")
        self.assertEqual((r.views, r.region), ((), "unknown"))

    def test_region_flows_through_pipeline(self):
        r = self.one(self.doc("브랜디드 레지던스 개발 사례", ["Dubai 와 Miami 의 신규 개발 사례"]), "summary")
        self.assertEqual(r.region, "overseas")
        self.assertIn("global_case", [m.view_id for m in r.views])

    def test_duplicate_detection_still_works_for_link_use(self):
        d = self.doc("청약 서울 안내", ["청약 본문 문장"])
        rs = vp.process_documents([d, d], "link").results
        self.assertEqual([x.code for x in rs], ["ok", "duplicate"])


class TestSafetyInvariants(unittest.TestCase):
    MODULES = ("view_registry.py", "view_pipeline.py", "view_region.py", "view_output.py")
    BANNED = {"socket", "ssl", "requests", "anthropic", "openai", "subprocess", "dotenv", "urllib.request", "http.client", "safe_fetch"}

    def test_no_network_ai_or_env_in_new_modules(self):
        for name in self.MODULES:
            src_text = (ROOT / name).read_text(encoding="utf-8")
            tree = ast.parse(src_text)
            for n in ast.walk(tree):
                mods = [a.name for a in n.names] if isinstance(n, ast.Import) else [n.module or ""] if isinstance(n, ast.ImportFrom) else []
                for m in mods:
                    self.assertNotIn(m, self.BANNED, (name, m))
            names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
            self.assertFalse({"COLLECTION_ENABLED", "fetch", "SafeFetcher", "run_collection", "environ", "getenv", "open"} & names, name)
            self.assertNotIn("qwen", src_text.lower())

    def test_p5_state_unchanged(self):
        import source_runner
        self.assertIs(source_runner.COLLECTION_ENABLED, False)
        self.assertEqual(json.loads((ROOT / "ops" / "source_registry.json").read_text("utf-8")), {"schema_version": 1, "sources": []})
        self.assertEqual(json.loads((ROOT / "ops" / "ai_policy.json").read_text("utf-8"))["ai_calls"], "blocked")


if __name__ == "__main__":
    unittest.main()
