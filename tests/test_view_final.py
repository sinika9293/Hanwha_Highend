"""P6.2 최종 결함 수정 테스트: Markdown 이스케이프, 일반 뉴스 오분류 방지, 이용 범위별 중복 판정(M3).

외부 네트워크·AI 호출 없음. 파이프라인 테스트는 P5의 FetchCase(소켓/DNS/subprocess 차단 + data·ops·api 해시 비교)를 재사용한다.
"""

import re
import string
import unittest
from unittest import mock

import view_output as vo
import view_pipeline as vp
import view_registry as vr
from tests.test_safe_fetch import HOST, FetchCase
from tests.test_source_registry import reg, src

BS = chr(92)
SPECIALS = BS + "`*_{}[]()#+!|~<>&@"
UNESCAPE = re.compile(re.escape(BS) + "([" + re.escape(string.punctuation) + "])")


def unescape(s):
    """Markdown 렌더러가 하는 일: 역슬래시 + ASCII 구두점 → 그 구두점."""
    return UNESCAPE.sub(lambda m: m.group(1), s)


def collapse(s):
    return re.sub("[\r\n]+", " ", s).strip()


class TestMarkdownEscape(unittest.TestCase):
    def test_each_special_character_is_escaped_and_preserved(self):
        for ch in SPECIALS:
            out = vo.to_markdown("a" + ch + "b")
            self.assertEqual(out, "a" + BS + ch + "b", repr(ch))
            self.assertEqual(unescape(out), "a" + ch + "b")

    def test_no_literal_group_reference_and_no_character_loss(self):
        out = vo.to_markdown("![i](x)")
        self.assertEqual(out, BS + "!" + BS + "[i" + BS + "]" + BS + "(x" + BS + ")")
        self.assertNotIn(BS + "1", out)
        for ch in "!i[]()x":
            self.assertIn(ch, out)

    def test_backslash_is_escaped_and_literal_backslash_one_survives(self):
        self.assertEqual(vo.to_markdown("a" + BS + "b"), "a" + BS + BS + "b")
        text = "경로 C:" + BS + "dir" + BS + "1 and " + BS + BS
        out = vo.to_markdown(text)
        self.assertEqual(unescape(out), text)

    def test_ampersand_and_entities_cannot_become_html(self):
        out = vo.to_markdown("a & b &lt;script&gt; &#60;")
        self.assertEqual(out, "a " + BS + "& b " + BS + "&lt;script" + BS + "&gt; " + BS + "&" + BS + "#60;")
        self.assertNotIn("<", vo.to_markdown("<b>x</b>").replace(BS + "<", ""))

    def test_line_start_markers(self):
        self.assertEqual(vo.to_markdown("- item"), BS + "- item")
        self.assertEqual(vo.to_markdown("---"), BS + "---")
        self.assertEqual(vo.to_markdown("1. first"), "1" + BS + ". first")
        self.assertEqual(vo.to_markdown("12. twelfth"), "12" + BS + ". twelfth")
        self.assertEqual(vo.to_markdown("3) third"), "3" + BS + ") third")
        self.assertEqual(vo.to_markdown("> quote"), BS + "> quote")
        self.assertEqual(vo.to_markdown("+ plus"), BS + "+ plus")
        self.assertEqual(vo.to_markdown("# head"), BS + "# head")
        self.assertEqual(vo.to_markdown("  - indented"), BS + "- indented")  # 앞 공백은 지워진 뒤 처리된다
        # 줄 중간의 하이픈·마침표는 그대로 둔다(글자 손실 없음, 과한 이스케이프 없음)
        self.assertEqual(vo.to_markdown("2026-11-20 v1.2 a - b"), "2026-11-20 v1.2 a - b")

    def test_autolinks_are_neutralised(self):
        out = vo.to_markdown("see https://evil.example/a?x=1 and http://x.example and www.evil.com or mail me@x.com")
        self.assertIsNone(re.search("(?<!" + re.escape(BS) + ")://", out))  # 이스케이프되지 않은 `://`가 없다
        self.assertNotIn("www.", out)
        self.assertIsNone(re.search("(?<!" + re.escape(BS) + ")@", out))
        self.assertEqual(unescape(out), "see https://evil.example/a?x=1 and http://x.example and www.evil.com or mail me@x.com")

    def test_every_special_in_output_is_escaped(self):
        samples = ["`code` *b* _i_ ~s~ #h +p !x [a](b) {c} |t| <e> &amp; @u", "mixed 한글 *강조* [링크](http://a.b) 끝", BS + "*" + BS]
        for s in samples:
            out = vo.to_markdown(s)
            i = 0
            while i < len(out):
                if out[i] == BS:
                    i += 2
                    continue
                self.assertNotIn(out[i], SPECIALS, (s, out))
                i += 1

    def test_round_trip_preserves_every_character(self):
        samples = ["평범한 한글 문장입니다.", "A & B | C <D> [E](F) `G` *H* _I_ ~J~", "- 항목 1. 하나 2) 둘", "https://a.example/p?q=1&r=2#frag",
                   "mixed " + BS + "n " + BS + "1 " + BS + BS + " end", "100% {x} +y !z #w @v", "2026년 11월 — 제목: 부제 (괄호)", ""]
        for s in samples:
            self.assertEqual(unescape(vo.to_markdown(s)), collapse(s), s)

    def test_newlines_become_one_space_and_non_str_is_empty(self):
        self.assertEqual(vo.to_markdown("a" + chr(10) + "b" + chr(13) + chr(10) + "c" + chr(0x2028) + "d"), "a b c d")
        self.assertEqual(vo.to_markdown("  x  "), "x")
        for bad in (None, 5, b"x", ["a"]):
            self.assertEqual(vo.to_markdown(bad), "")

    def test_html_and_markdown_responsibilities_are_distinct(self):
        self.assertEqual(vo.to_html("a & <b> \"q\" 'r'"), "a &amp; &lt;b&gt; &quot;q&quot; &#x27;r&#x27;")
        self.assertEqual(vo.to_html("*a* [b](c)"), "*a* [b](c)")  # HTML 이스케이프는 Markdown 문자를 건드리지 않는다
        self.assertEqual(vo.to_markdown("a & <b>"), "a " + BS + "& " + BS + "<b" + BS + ">")  # Markdown 이스케이프는 HTML 따옴표를 만들지 않는다
        self.assertNotIn("&amp;", vo.to_markdown("a & b"))
        self.assertNotEqual(vo.to_html("a & b"), vo.to_markdown("a & b"))


NEGATIVE_CORPUS = [
    # 정치·사회·경제 일반
    "여야 공방 가열 속 국정감사", "국회 법안 공방과 정책 규제 논의", "한국은행 기준금리 동결, 정책 금리와 수요 둔화 우려",
    "보험 청약 철회 기간 안내", "법원 경매 부동산 낙찰가율", "시계열 분석 모델 성능 개선", "소프트웨어 설계 변경 공지",
    "전시 상황 대응 정책", "장수 기업 인터뷰 특집", "장수군 지역 축제 개최",
    # 도시·시설·개발 일반
    "신규 개발 도구 출시 안내", "서울시 도로 개발 계획 발표", "수영장 안전사고 주의", "랜드마크 빌딩 화재 발생",
    "시청 도서관 운영 시간 변경", "구립 헬스장 휴관 안내",
    # 스포츠·날씨·IT
    "축구 대표팀 경기 결과", "삼성전자 신제품 발표", "코스피 하락 마감", "내일 전국 비 소식",
    # 영문 일반
    "Software development project launch next week", "Central bank policy and consumer demand with pricing pressure",
    "Hospital clinic opens medical and healthcare center", "gym and library hours", "design and interior of the office",
    "The project master plan for software", "The new development framework launch and project roadmap",
    "Quarterly earnings, policy outlook and demand forecast", "Medical clinic expands healthcare services",
    "City council project launch delayed by regulation",
]

POSITIVE = [
    ("주택 정책과 주택 수요 변화", "trend"), ("Housing policy and home prices rise", "trend"), ("강남 신규 분양 청약 경쟁률", "trend"),
    ("residential development project in Dubai", "global_case"), ("랜드마크 개발 계획 신규 개발 소식", "global_case"),
    ("private cinema and residents gym", "facility"), ("수영장 스파 라운지 신설", "facility"), ("커뮤니티 시설 피트니스", "facility"),
    ("longevity clinic opens", "wellness"), ("장수 검진 프로그램과 안티에이징", "wellness"), ("웰니스 리조트", "wellness"),
    ("공방 장인 수공예 전시", "artisan"), ("아티장 공방과 공예 이야기", "artisan"),
    ("Interior design and residential design of the facade", "architecture"), ("건축가 프리츠커 수상", "architecture"),
    ("컨시어지 서비스", "amenity"), ("미쉐린 셰프 오마카세", "gastronomy"), ("VVIP 자산가 소비 패턴", "lifestyle_trend"),
    ("루이비통 리빙 컬렉션", "luxury_goods"), ("전용기 프라이빗 요트", "private_travel"), ("미술품 아트페어", "culture"),
    ("리미티드 에디션 컬렉터", "personal_collection"), ("콰이어트 럭셔리 비공개 클럽", "hidden_luxury"),
]


class TestNegativeCorpus(unittest.TestCase):
    def test_general_news_is_not_classified(self):
        for text in NEGATIVE_CORPUS:
            self.assertEqual([(m.view_id, m.keywords) for m in vr.classify(text)], [], text)

    def test_listed_generic_keywords_alone_never_classify(self):
        for word in ("공방", "장수", "랜드마크", "개발 계획", "신규 개발", "수영장", "development", "project", "launch", "policy",
                     "demand", "pricing", "medical", "clinic"):
            self.assertEqual(vr.classify(word), (), word)

    def test_listed_generic_keywords_are_weak_or_removed_from_strong(self):
        strong = {k for v in vr.get_registry().views for k in v.keywords}
        for word in ("공방", "장수", "랜드마크", "개발 계획", "신규 개발", "수영장", "development", "project", "launch", "policy",
                     "demand", "pricing", "medical", "clinic"):
            self.assertNotIn(word, strong, word)

    def test_generic_english_words_in_any_combination_do_not_classify(self):
        words = ["development", "project", "launch", "policy", "demand", "pricing", "medical", "clinic"]
        for i in range(len(words)):
            for j in range(i + 1, len(words)):
                text = f"{words[i]} {words[j]} " + " ".join(words)
                self.assertEqual(vr.classify(text), (), text)

    def test_normal_classifications_are_kept(self):
        for text, view in POSITIVE:
            self.assertIn(view, [m.view_id for m in vr.classify(text)], text)


def page(title, body_html):
    return f"<html><head><title>{title} - Site</title><meta property='og:title' content='{title}'></head><body>{body_html}</body></html>"


URL1 = f"https://{HOST}/news/1"
URL2 = f"https://{HOST}/news/2"
BODY = "<article><p>청약 서울 안내문의 본문 문장입니다.</p></article>"


class TestUseScopeDuplicates(FetchCase):
    def setUp(self):
        super().setUp()
        self.use_registry(reg(src(permitted_use=["link", "title", "summary", "excerpt", "full_text"])))

    def doc(self, url=URL1, title="서울 청약 일정 안내문", body=BODY, ctype="text/html"):
        return vp.Document("news_a", url, ctype, page(title, body))

    def raw(self, url=URL1, body="", ctype="text/html"):
        return vp.Document("news_a", url, ctype, body)

    def run_docs(self, docs, use):
        return [r.code for r in vp.process_documents(docs, use).results]

    # -- link -------------------------------------------------------------
    def test_link_ignores_body_entirely(self):
        with mock.patch.object(vp, "parse_article_html", side_effect=AssertionError("parsed body")), \
                mock.patch.object(vp, "parse_title_html", side_effect=AssertionError("parsed title")), \
                mock.patch.object(vp, "_body_hash", side_effect=AssertionError("hashed body")):
            for body, ctype in (("", "text/html"), ("<html></html>", "text/html"), ("garbage" * 10, "application/pdf"),
                                ("x" * (vp.MAX_BODY_BYTES + 10), "image/png")):
                (r,) = vp.process_documents([self.raw(body=body, ctype=ctype)], "link").results
                self.assertTrue(r.ok, (body[:10], r.code))
                self.assertEqual((r.title, r.summary, r.text, r.published, r.views, r.tags, r.region), ("", "", "", "", (), (), "unknown"))
                self.assertEqual(r.attribution, "Example News")

    def test_link_still_requires_url_decision(self):
        bad = vp.Document("news_a", f"https://other.example.org/x", "text/html", "")
        (r,) = vp.process_documents([bad], "link").results
        self.assertFalse(r.ok)
        (r,) = vp.process_documents([vp.Document("nope", URL1, "text/html", "")], "link").results
        self.assertEqual(r.code, "source_unregistered")

    def test_link_dedup_uses_url_key_only(self):
        self.assertEqual(self.run_docs([self.raw(URL1), self.raw(URL1)], "link"), ["ok", "duplicate"])
        # 본문이 같아도 URL이 다르면 서로 다른 항목이다
        same_body = self.doc(URL1)
        also_same_body = self.doc(URL2)
        self.assertEqual(self.run_docs([same_body, also_same_body], "link"), ["ok", "ok"])

    # -- title ------------------------------------------------------------
    def test_title_reads_metadata_only_and_never_the_body(self):
        with mock.patch.object(vp, "parse_article_html", side_effect=AssertionError("parsed body")), \
                mock.patch.object(vp, "_body_hash", side_effect=AssertionError("hashed body")):
            (r,) = vp.process_documents([self.doc()], "title").results
        self.assertTrue(r.ok, r.code)
        self.assertEqual((r.title, r.summary, r.text), ("서울 청약 일정 안내문", "", ""))
        self.assertNotIn("본문 문장", repr(r))

    def test_title_info_has_no_body_fields(self):
        info = vp.parse_title_html(self.doc().body)
        self.assertEqual(set(vars(info)), {"title", "published"})

    def test_title_dedup_is_url_plus_title_key_not_body(self):
        a = self.doc(URL1, "서울 청약 일정 안내문", "<article><p>첫 번째 본문입니다.</p></article>")
        b = self.doc(URL2, "서울 청약 일정 안내문", "<article><p>전혀 다른 두 번째 본문입니다.</p></article>")  # 제목이 같다 → 중복
        self.assertEqual(self.run_docs([a, b], "title"), ["ok", "duplicate"])
        c = self.doc(URL1, "서울 청약 일정 안내문 하나", BODY)
        d = self.doc(URL2, "부산 분양 일정 안내문 둘", BODY)  # 본문은 같지만 제목이 다르다 → 둘 다 허용
        self.assertEqual(self.run_docs([c, d], "title"), ["ok", "ok"])
        self.assertEqual(self.run_docs([self.doc(URL1), self.doc(URL1, "다른 제목의 안내문 입니다")], "title"), ["ok", "duplicate"])  # 같은 URL

    def test_title_key_ignores_short_titles(self):
        self.assertEqual(self.run_docs([self.doc(URL1, "짧은 제목"), self.doc(URL2, "짧은 제목")], "title"), ["ok", "ok"])

    def test_title_requires_html_and_a_title(self):
        self.assertEqual(self.run_docs([self.raw(body=page("제목 하나 둘", ""), ctype="application/pdf")], "title"), ["content_type_unsupported"])
        self.assertEqual(self.run_docs([self.raw(body="<html><body><p>제목 없음</p></body></html>")], "title"), ["parse_empty"])
        self.assertEqual(self.run_docs([self.raw(body="<html><body><nav><h1>메뉴 제목</h1></nav></body></html>")], "title"), ["parse_empty"])

    def test_title_ignores_headings_in_scripts_and_chrome_but_keeps_article_header(self):
        h = ("<html><body><script>var a='<h1>가짜</h1>'</script><header><h1>사이트 이름</h1></header>"
             "<article><header><h1>기사 제목입니다</h1></header><p>본문</p></article></body></html>")
        self.assertEqual(vp.parse_title_html(h).title, "기사 제목입니다")
        self.assertEqual(vp.parse_title_html("<html><head><title>문서 제목</title></head></html>").title, "문서 제목")

    # -- summary 이상 --------------------------------------------------------
    def test_summary_and_above_use_body_hash(self):
        for use in ("summary", "excerpt", "full_text"):
            a = self.doc(URL1, "서울 청약 일정 안내문 하나", BODY)
            b = self.doc(URL2, "서울 청약 일정 안내문 둘째", BODY)  # 본문이 같다 → 중복
            self.assertEqual(self.run_docs([a, b], use), ["ok", "duplicate"], use)
            c = self.doc(URL2, "서울 청약 일정 안내문 하나", "<article><p>다른 본문 문장입니다.</p></article>")  # 제목은 같고 본문이 다르다 → 허용
            self.assertEqual(self.run_docs([a, c], use), ["ok", "ok"], use)

    def test_summary_still_fails_on_empty_body(self):
        self.assertEqual(self.run_docs([self.doc(body="")], "summary"), ["parse_empty"])
        self.assertEqual(self.run_docs([self.doc(body="<nav><p>메뉴</p></nav>")], "full_text"), ["parse_empty"])

    def test_pipeline_modules_still_have_no_network_or_p5_switch(self):
        import ast
        import pathlib
        tree = ast.parse((pathlib.Path(vp.__file__)).read_text(encoding="utf-8"))
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        self.assertFalse({"COLLECTION_ENABLED", "fetch", "SafeFetcher", "run_collection", "environ"} & names)


if __name__ == "__main__":
    unittest.main()
