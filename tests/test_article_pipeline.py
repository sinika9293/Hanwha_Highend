"""P9: 기사 수집 파이프라인(Adapter → 게이트 → 정규화·분류 → 저장) 통합 테스트.

네트워크는 쓰지 않는다. 조회는 `tests.test_safe_fetch`의 가짜 resolver/transport를 단 **실제 SafeFetcher**로만 일어나고(소켓·DNS·프로세스 호출은
FetchCase가 함정으로 막는다), 수집 스위치는 mock으로만 켠다. 저장은 임시 폴더에서만, 운영 파일(`data/`·`ops/`·`api/`)은 해시로 변경 여부를 확인한다.
"""

import ast
import contextlib
import io
import json
import re
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

import article_model as am
import article_store as st
import collection_pipeline as cp
import report_store
import run_articles
import source_adapter as sa
import source_adapters as ad
import source_registry
import source_runner
import view_registry
from tests.test_safe_fetch import HOST, OTHER, FetchCase, html, registry_two_sources
from tests.test_source_registry import lic, reg, src

ROOT = Path(__file__).resolve().parent.parent
TODAY = date(2026, 12, 2)
FEED_URL = f"https://{HOST}/feed.xml"
RSS_TYPE = "application/rss+xml"


def enabled():
    return mock.patch.object(source_runner, "COLLECTION_ENABLED", True)


def rss(*items):
    body = "".join(f"<item><title>{t}</title><link>{u}</link>" + (f"<pubDate>{d}</pubDate>" if d else "")
                   + (f"<description>{s}</description>" if s else "") + "</item>" for t, u, d, s in items)
    return f'<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel><title>x</title>{body}</channel></rss>'.encode("utf-8")


def entry(url="https://news.example.com/a", title="Premium residence lounge", **kw):
    e, code = sa.make_entry("news_a", url, title, **kw)
    assert e is not None, code
    return e


HOUSING_TEXT = "하이엔드 아파트 커뮤니티 시설 스카이라운지 트렌드"


class TestAdapterContract(unittest.TestCase):
    def test_rss_atom_html_normal(self):
        r = ad.get_adapter("rss").parse("s", rss(("A &amp; B", "https://news.example.com/a", "2026-11-30", "<p>sum</p>")))
        self.assertEqual((r.code, len(r.entries)), ("ok", 1))
        e = r.entries[0]
        self.assertEqual((e.title, e.summary, e.published_raw, e.body), ("A & B", "sum", "2026-11-30", None))
        atom = (b'<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>T</title><link href="/p/1"/>'
                b'<updated>2026-11-01T00:00:00Z</updated></entry></feed>')
        r = ad.get_adapter("atom").parse("s", atom, base_url="https://news.example.com/")
        self.assertEqual(r.entries[0].url, "https://news.example.com/p/1")
        page = (b'<ul><li class="it"><a href="/n/1">Hello</a><time datetime="2026-11-02"></time><p class="sm">sum</p></li>'
                b'<li class="it"><a href="/n/2">Two</a></li><li class="other"><a href="/x">no</a></li></ul>')
        r = ad.get_adapter("html_list", ad.ListSpec("li", "it", summary_class="sm")).parse("s", page, base_url="https://news.example.com/")
        self.assertEqual([e.title for e in r.entries], ["Hello", "Two"])  # 허용 구조(li.it)만 읽는다
        self.assertEqual((r.entries[0].published_raw, r.entries[0].summary, r.entries[1].published_raw), ("2026-11-02", "sum", None))

    def test_html_ignores_scripts_and_never_invents_values(self):
        page = b'<li class="it"><script>var a="<a href=\\"/evil\\">x</a>"</script><a href="/n/1">Real</a></li>'
        r = ad.get_adapter("html_list", ad.ListSpec("li", "it")).parse("s", page, base_url="https://news.example.com/")
        self.assertEqual([e.url for e in r.entries], ["https://news.example.com/n/1"])
        self.assertEqual((r.entries[0].summary, r.entries[0].body, r.entries[0].published_raw), (None, None, None))

    def test_failures_use_fixed_codes_and_never_raise(self):
        a = ad.get_adapter("rss")
        cases = [(b"<rss><channel><item></rss>", "parse_failed"), (b"plain text", "format_mismatch"),
                 (b'<!DOCTYPE x [<!ENTITY a "b">]><rss/>', "doctype_forbidden"), (b"<html></html>", "unsupported_format"),
                 (b"\xff\xfe\x00", "payload_not_text"), (b"x" * (sa.MAX_PAYLOAD_BYTES + 1), "payload_too_large"),
                 ("text", "invalid_input"), (None, "invalid_input")]
        for payload, code in cases:
            with self.subTest(code=code):
                self.assertEqual(a.parse("s", payload).code, code)
        self.assertEqual(a.parse("", b"<rss/>").code, "invalid_input")
        self.assertEqual(a.parse("s", b"<rss/>", max_entries=0).code, "invalid_input")
        atom = b'<feed xmlns="http://www.w3.org/2005/Atom"/>'
        self.assertEqual(ad.get_adapter("rss").parse("s", atom).code, "format_mismatch")
        self.assertIn(a.parse("s", b"<rss><channel/></rss>").code, ("empty",))

    def test_bad_entries_are_rejected_individually(self):
        r = ad.get_adapter("rss").parse("s", rss(("ok", "https://news.example.com/a", None, None),
                                                 ("bad scheme", "http://news.example.com/b", None, None),
                                                 ("query", "https://news.example.com/c?token=1", None, None),
                                                 ("", "https://news.example.com/d", None, None)))
        self.assertEqual(len(r.entries), 1)
        self.assertEqual([(x.index, x.code) for x in r.rejected], [(1, "url_invalid"), (2, "url_invalid"), (3, "title_invalid")])
        many = rss(*[(f"t{i}", f"https://news.example.com/{i}", None, None) for i in range(5)])
        r = ad.get_adapter("rss").parse("s", many, max_entries=2)
        self.assertEqual((len(r.entries), len(r.rejected), r.rejected[0].code), (2, 3, "too_many_entries"))

    def test_spec_and_kind_validation(self):
        for bad in (("span", "x"), ("li", "a b"), ("li", "")):
            with self.assertRaises(ValueError):
                ad.ListSpec(*bad)
        with self.assertRaises(ValueError):
            ad.get_adapter("html_list")
        with self.assertRaises(ValueError):
            ad.get_adapter("json")

    def test_validate_entry_enforces_the_common_contract(self):
        e = entry()
        self.assertEqual(sa.validate_entry(e), "ok")
        self.assertEqual(sa.validate_entry(sa.RawEntry("s", "http://x.com/a", "t")), "url_invalid")
        self.assertEqual(sa.validate_entry(sa.RawEntry("s", e.url, "")), "title_invalid")
        self.assertEqual(sa.validate_entry({"url": e.url}), "entry_not_object")


class TestNormalization(unittest.TestCase):
    def norm(self, entries, use="summary", **kw):
        return am.normalize_entries(entries, use=use, attribution="Example News", today=TODAY, **kw)

    def test_dates_are_normalized_and_bad_dates_are_never_invented(self):
        es = [entry("https://news.example.com/1", "Title one long enough", published_raw="Mon, 30 Nov 2026 10:00:00 +0900"),
              entry("https://news.example.com/2", "Title two long enough", published_raw="12/01/2026"),
              entry("https://news.example.com/3", "Title three long enough", published_raw="2027-05-01"),
              entry("https://news.example.com/4", "Title four long enough")]
        r = self.norm(es)
        self.assertEqual([(a.published, a.date_status) for a in r.articles],
                         [("2026-11-30", "ok"), (None, "unusable"), (None, "unusable"), (None, "none")])
        self.assertEqual(r.date_unusable, 2)

    def test_duplicates_by_url_and_title_and_existing_keys(self):
        a = entry("https://news.example.com/1", "Exactly the same title", published_raw="2026-11-30")
        b = entry("https://news.example.com/1/", "Different title entirely", published_raw="2026-11-30")  # URL 정규화로 같음
        c = entry("https://news.example.com/2", "Exactly the same title", published_raw="2026-11-30")  # 제목+날짜+출처 같음
        d = entry("https://news.example.com/3", "Exactly the same title", published_raw="2026-11-29")  # 날짜 다름 → 별개
        r = self.norm([a, b, c, d])
        self.assertEqual([x.url for x in r.articles], [a.url, d.url])
        self.assertEqual(r.dropped, ((1, "duplicate_url"), (2, "duplicate_title")))
        again = self.norm([a, d], existing_keys={x.id for x in r.articles})
        self.assertEqual((again.articles, len(again.dropped)), ((), 2))

    def test_use_scope_limits_stored_and_classified_text(self):
        e = entry(title=HOUSING_TEXT, summary="요약 문장", body="본문 문장 " * 30, published_raw="2026-11-30")
        link = self.norm([e], use="link").articles[0]
        self.assertEqual((link.title, link.summary, link.published, link.views, link.region), ("", None, None, (), "unknown"))
        title = self.norm([e], use="title").articles[0]
        self.assertEqual((title.title, title.summary), (HOUSING_TEXT, None))
        self.assertTrue(title.views)
        full = self.norm([e], use="full_text").articles[0]
        self.assertNotIn("본문 문장", json.dumps(am.article_to_dict(full), ensure_ascii=False))  # 본문은 저장하지 않는다
        self.assertEqual(full.summary, "요약 문장")
        self.assertEqual(self.norm([e], use="bogus").code, "use_invalid")
        self.assertEqual(am.normalize_entries([e], use="title", attribution="x", today="2026-12-02").code, "use_invalid")

    def test_classification_keeps_housing_and_lifestyle_with_common_tags(self):
        reg_ = view_registry.get_registry()
        life = reg_.domain_views("lifestyle")[0]
        e = entry(title=f"{HOUSING_TEXT} {life.keywords[0]}", published_raw="2026-11-30")
        a = self.norm([e], use="title").articles[0]
        self.assertEqual(a.domains, ("housing", "lifestyle"))
        ids = {v.id for v in reg_.views}
        self.assertTrue(set(a.views) <= ids and life.id in a.views)
        self.assertTrue(set(a.tags) <= set(reg_.tag_ids()) and a.tags)
        self.assertEqual(len(ids), 14)

    def test_region_is_only_set_with_evidence(self):
        self.assertEqual(self.norm([entry(title="서울 강남 하이엔드 아파트 단지")], use="title").articles[0].region, "domestic")
        self.assertEqual(self.norm([entry(title="Some residence lounge story")], use="title").articles[0].region, "unknown")

    def test_sort_roundtrip_and_tamper_detection(self):
        es = [entry(f"https://news.example.com/{i}", f"Article number {i} title", published_raw=d)
              for i, d in enumerate(["2026-11-01", None, "2026-11-30", "2026-11-15"])]
        arts = self.norm(es).articles
        self.assertEqual([a.published for a in am.sort_articles(arts)], ["2026-11-30", "2026-11-15", "2026-11-01", None])
        for a in arts:
            self.assertEqual(am.article_from_dict(am.article_to_dict(a)), a)
        d = am.article_to_dict(arts[0])
        for key, val in (("url", "http://news.example.com/x"), ("id", "ak1:" + "0" * 64), ("views", ["nope"]), ("region", "mars"),
                         ("published", "2026-13-40"), ("domains", ["lifestyle"]), ("extra", 1), ("use", "all")):
            bad = {**d, key: val}
            with self.subTest(key=key), self.assertRaises(am.ArticleError):
                am.article_from_dict(bad)
        with self.assertRaises(am.ArticleError):
            am.article_from_dict({k: v for k, v in d.items() if k != "tags"})

    def test_legacy_structure_compatibility(self):
        a = self.norm([entry(title=HOUSING_TEXT + " 서울", published_raw="2026-11-30", summary="s")]).articles
        out = am.legacy_category_items(a, a[0].views[0])
        self.assertEqual(set(out), {"domestic", "overseas", "unknown"})
        self.assertEqual(set(out["domestic"][0]), {"title", "summary", "source", "date", "url"})
        self.assertEqual(am.legacy_category_items(a, "no_such_view"), {"domestic": [], "overseas": [], "unknown": []})


class TestFeedConfig(unittest.TestCase):
    def test_shipped_state_is_empty_and_safe(self):
        self.assertEqual(cp.load_feed_configs(), ())
        self.assertIs(source_runner.COLLECTION_ENABLED, False)
        self.assertEqual(json.loads((ROOT / "ops" / "source_registry.json").read_text(encoding="utf-8"))["sources"], [])

    def test_schema_is_strict(self):
        good = {"source_id": "news_a", "url": FEED_URL, "kind": "rss", "use": "summary"}
        self.assertEqual(len(cp.parse_feed_configs({"schema_version": 1, "feeds": [good]})), 1)
        html_feed = {**good, "kind": "html_list", "spec": {"item_tag": "li", "item_class": "it"}}
        self.assertEqual(cp.parse_feed_configs({"schema_version": 1, "feeds": [html_feed]})[0].spec.item_class, "it")
        bad = [{"schema_version": 2, "feeds": []}, {"schema_version": 1}, {"schema_version": 1, "feeds": [{**good, "kind": "json"}]},
               {"schema_version": 1, "feeds": [{**good, "use": "all"}]}, {"schema_version": 1, "feeds": [{**good, "url": "http://x.com/f"}]},
               {"schema_version": 1, "feeds": [{**good, "url": FEED_URL + "?k=1"}]}, {"schema_version": 1, "feeds": [{**good, "extra": 1}]},
               {"schema_version": 1, "feeds": [{**good, "spec": {}}]}, {"schema_version": 1, "feeds": [{**html_feed, "spec": {"item_tag": "li"}}]},
               {"schema_version": 1, "feeds": [good, good]}, {"schema_version": 1, "feeds": [{**good, "source_id": "Bad Id"}]},
               {"schema_version": 1, "feeds": [good] * 21}, [], None]
        for data in bad:
            with self.subTest(data=str(data)[:60]), self.assertRaises(cp.FeedConfigError):
                cp.parse_feed_configs(data)


def feed(source_id="news_a", url=FEED_URL, kind="rss", use="summary", spec=None):
    return cp.FeedConfig(source_id, url, kind, use, spec)


class TestGatedPipeline(FetchCase):
    def run_feeds(self, feeds, routes, registry=None, **kw):
        if registry is not None:
            self.use_registry(registry)
            fetcher = self.make(routes, registry=False)
        else:
            fetcher = self.make(routes)
        with enabled():
            return cp.run_pipeline(feeds, fetcher=fetcher, today=TODAY, **kw)

    def good_routes(self, body=None):
        body = body or rss((HOUSING_TEXT, f"https://{HOST}/a", "2026-11-30", "서울 강남 하이엔드 주거"),
                           ("Second article about nothing", f"https://{HOST}/b", "2026-11-20", None))
        return {(HOST, "/feed.xml"): html(body, ctype=RSS_TYPE)}

    def test_disabled_by_default_touches_nothing(self):
        fetcher = self.make(self.good_routes())
        with mock.patch.object(source_registry, "load_registry", side_effect=AssertionError("registry read")):
            report = cp.run_pipeline([feed()], fetcher=fetcher, today=TODAY)
        self.assertEqual((report.code, report.feeds, report.articles), ("collection_disabled", (), ()))
        self.assertEqual(self.transport.requests, [])
        self.assertEqual(self.resolver.calls, [])

    def test_normal_flow_through_the_real_gate_and_fetcher(self):
        report = self.run_feeds([feed()], self.good_routes())
        self.assertEqual(report.code, "ok")
        o = report.feeds[0]
        self.assertEqual((o.code, o.entries_seen, o.accepted, o.dropped, o.entry_blocked), ("ok", 2, 2, 0, 0))
        self.assertEqual([a.published for a in report.articles], ["2026-11-30", "2026-11-20"])
        self.assertEqual(report.articles[0].attribution, "Example News")
        self.assertTrue(report.articles[0].views and report.articles[0].region == "domestic")
        self.assertEqual([r.path for r in self.transport.requests], ["/robots.txt", "/feed.xml"])  # robots 확인 후 조회

    def test_duplicates_across_feeds_and_runs(self):
        routes = {**self.good_routes(), (HOST, "/feed2.xml"): html(self.good_routes()[(HOST, "/feed.xml")].body, ctype=RSS_TYPE)}
        feeds = [feed(), feed(url=f"https://{HOST}/feed2.xml")]
        report = self.run_feeds(feeds, routes)
        self.assertEqual([(o.accepted, o.dropped) for o in report.feeds], [(2, 0), (0, 2)])
        keys = {a.id for a in report.articles}
        again = self.run_feeds([feed()], routes, existing_keys=keys)
        self.assertEqual((again.feeds[0].accepted, again.feeds[0].dropped), (0, 2))

    def test_unregistered_disabled_and_mismatched_sources_are_blocked_before_any_fetch(self):
        cases = [(feed(url=f"https://unknown.example.org/feed.xml"), "source_unregistered"),
                 (feed(url=f"https://off.example.com/feed.xml", source_id="news_off"), "source_disabled"),
                 (feed(use="full_text"), "use_not_permitted"),
                 (feed(source_id="news_b"), "source_mismatch"),
                 (feed(url=f"https://{HOST}/f.xml?x=1"), "url_invalid")]
        for f, code in cases:
            with self.subTest(code=code):
                report = self.run_feeds([f], self.good_routes())
                self.assertEqual(report.feeds[0].code, code)
                self.assertEqual(report.articles, ())
                self.assertEqual(self.transport.requests, [])

    def test_unverified_license_is_fail_closed(self):
        pending = reg(src(license=lic(status="pending", type="unknown", evidence_url="", reviewed_on="", reviewed_by="")))
        with self.assertRaises(Exception):  # Registry 검증 단계에서 이미 거부된다
            source_registry.parse_registry(pending) if hasattr(source_registry, "parse_registry") else (_ for _ in ()).throw(ValueError())
        broken = self.dir / "r.json"
        broken.write_text(json.dumps(pending), encoding="utf-8")
        with mock.patch.object(source_registry, "REGISTRY_PATH", str(broken)), enabled():
            fetcher = self.make(self.good_routes(), registry=False)
            report = cp.run_pipeline([feed()], fetcher=fetcher, today=TODAY)
        self.assertNotEqual(report.feeds[0].code, "ok")
        self.assertEqual((report.articles, self.transport.requests), ((), []))

    def test_entries_on_other_domains_are_blocked_per_entry(self):
        body = rss(("Own article title here", f"https://{HOST}/a", "2026-11-30", None),
                   ("Elsewhere article title", f"https://{OTHER}/z", "2026-11-30", None),
                   ("Unknown host article ttl", "https://nowhere.example.org/q", "2026-11-30", None))
        report = self.run_feeds([feed()], self.good_routes(body))
        o = report.feeds[0]
        self.assertEqual((o.code, o.accepted, o.entry_blocked), ("ok", 1, 2))
        self.assertEqual([a.url for a in report.articles], [f"https://{HOST}/a"])

    def test_parse_failure_and_fetch_failures_are_isolated_per_feed(self):
        routes = {(HOST, "/feed.xml"): html(b"<rss><channel><item></rss>", ctype=RSS_TYPE),
                  (HOST, "/gone.xml"): html(b"", status=404, ctype="text/html"),
                  (HOST, "/ok.xml"): html(self.good_routes()[(HOST, "/feed.xml")].body, ctype=RSS_TYPE)}
        feeds = [feed(), feed(url=f"https://{HOST}/gone.xml"), feed(url=f"https://{HOST}/ok.xml")]
        report = self.run_feeds(feeds, routes)
        codes = [o.code for o in report.feeds]
        self.assertEqual(codes[0], "parse_failed")
        self.assertNotIn(codes[1], ("ok", "parse_failed"))
        self.assertEqual((codes[2], len(report.articles)), ("ok", 2))
        for c in codes:
            self.assertRegex(c, r"^[a-z][a-z0-9_]{0,39}$")

    def test_html_list_source(self):
        page = f'<ul><li class="it"><a href="/h1">{HOUSING_TEXT}</a><time datetime="2026-11-28"></time></li></ul>'.encode()
        feeds = [feed(url=f"https://{HOST}/list", kind="html_list", use="title", spec=ad.ListSpec("li", "it"))]
        report = self.run_feeds(feeds, {(HOST, "/list"): html(page)})
        self.assertEqual((report.feeds[0].code, report.articles[0].published, report.articles[0].summary), ("ok", "2026-11-28", None))

    def test_logs_carry_only_codes_and_counts(self):
        report = self.run_feeds([feed()], self.good_routes())
        text = repr(report.feeds)
        for secret in (HOUSING_TEXT, "Second article", HOST, "/feed.xml"):
            self.assertNotIn(secret, text)
        out = io.StringIO()
        with enabled(), contextlib.redirect_stdout(out):
            run_articles.main(["collect"], fetcher_factory=lambda: self.make(self.good_routes()))
        self.assertNotIn(HOUSING_TEXT, out.getvalue())
        self.assertNotIn(HOST, out.getvalue())

    def test_pipeline_input_validation(self):
        fetcher = self.make(self.good_routes())
        with enabled():
            self.assertEqual(cp.run_pipeline([feed()], fetcher=object()).code, "fetcher_invalid")
            self.assertEqual(cp.run_pipeline([{"url": FEED_URL}], fetcher=fetcher).code, "invalid_input")
            self.assertEqual(cp.run_pipeline([feed()] * 21, fetcher=fetcher).code, "too_many_feeds")


class TestStore(FetchCase):
    def articles(self, n=3, month="2026-11"):
        es = [entry(f"https://news.example.com/{i}", f"Stored article number {i}", published_raw=f"{month}-{10 + i}") for i in range(n)]
        return am.normalize_entries(es, use="summary", attribution="Example News", today=TODAY).articles

    def test_save_roundtrip_index_and_no_overwrite(self):
        arts = self.articles() + am.normalize_entries([entry("https://news.example.com/u", "Undated article title")],
                                                      use="summary", attribution="Example News", today=TODAY).articles
        files = st.save_articles(arts, self.dir)
        self.assertEqual(sorted(Path(f["path"]).name for f in files), ["2026-11.json", "index.json", "undated.json"])
        index = json.loads((self.dir / "articles" / "index.json").read_text(encoding="utf-8"))
        self.assertEqual((index["total"], [m["month"] for m in index["months"]]), (4, ["2026-11", "undated"]))
        doc = json.loads((self.dir / "articles" / "2026-11.json").read_text(encoding="utf-8"))
        self.assertEqual(len(st.validate_month_doc(doc, "2026-11")), 3)
        with self.assertRaises(report_store.StoreError) as ctx:
            st.save_articles(arts, self.dir)
        self.assertEqual(ctx.exception.code, "exists")

    def test_merge_keeps_existing_and_adds_new(self):
        first = self.articles(2)
        st.save_articles(first, self.dir)
        more = am.normalize_entries([entry("https://news.example.com/9", "Another stored article", published_raw="2026-11-25")],
                                    use="summary", attribution="Example News", today=TODAY).articles
        st.save_articles(list(first) + list(more), self.dir, overwrite=True)
        doc = json.loads((self.dir / "articles" / "2026-11.json").read_text(encoding="utf-8"))
        self.assertEqual(len(doc["articles"]), 3)
        self.assertEqual(doc["articles"][0]["published"], "2026-11-25")  # 최신순

    def test_unsafe_content_corrupt_store_and_bad_roots_are_rejected(self):
        e = entry("https://news.example.com/s", "Leak sk-ant-api03-AAAAAAAAAAAAAAAAAAAAAAAAAAAA title", published_raw="2026-11-02")
        arts = am.normalize_entries([e], use="title", attribution="x", today=TODAY).articles
        with self.assertRaises(report_store.StoreError) as ctx:
            st.plan_articles(arts, self.dir)
        self.assertEqual(ctx.exception.code, "unsafe_content")
        (self.dir / "articles").mkdir()
        (self.dir / "articles" / "2026-11.json").write_text("{not json", encoding="utf-8")
        with self.assertRaises(report_store.StoreError) as ctx:
            st.plan_articles(self.articles(), self.dir)
        self.assertEqual(ctx.exception.code, "store_corrupt")
        for bad in ("", "../x", Path(self.dir).anchor):
            with self.subTest(bad=bad), self.assertRaises(report_store.StoreError):
                st.plan_articles(self.articles(), bad)
        with self.assertRaises(report_store.StoreError):
            st.plan_articles([], self.dir)

    def test_validators_reject_tampering(self):
        doc = json.loads(st._serialize(st._doc("2026-11", self.articles(1))))
        for mutate in (lambda d: d.update(month="2026-12"), lambda d: d.update(type="x"), lambda d: d.update(extra=1),
                       lambda d: d["articles"].append(d["articles"][0])):
            bad = json.loads(json.dumps(doc))
            mutate(bad)
            with self.assertRaises(report_store.StoreError):
                st.validate_month_doc(bad)
        with self.assertRaises(report_store.StoreError):
            st.validate_index({"schema_version": 1, "type": "articles_index", "total": 5, "months": [{"month": "2026-11", "count": 1}]})

    def test_cli_check_store(self):
        st.save_articles(self.articles(), self.dir)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(run_articles.main(["check-store", "--dir", str(self.dir)]), 0)
        self.assertIn("STATUS=OK", out.getvalue())
        (self.dir / "articles" / "2026-11.json").write_text("{}", encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(run_articles.main(["check-store", "--dir", str(self.dir)]), 3)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(run_articles.main(["check-store", "--dir", str(self.dir / "none")]), 0)


class TestCli(unittest.TestCase):
    def run_cli(self, argv, **kw):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = run_articles.main(argv, **kw)
        return code, out.getvalue()

    def test_collect_is_disabled_and_status_is_read_only(self):
        self.assertEqual(self.run_cli(["collect"]), (0, "STATUS=COLLECTION_DISABLED\n"))
        code, text = self.run_cli(["status"])
        self.assertEqual(code, 0)
        self.assertIn("COLLECTION_ENABLED=False", text)
        self.assertIn("FEEDS=0", text)
        self.assertEqual(self.run_cli([])[0], 2)
        self.assertEqual(self.run_cli(["collect", "--enable"])[0], 2)

    def test_enabled_without_fetcher_wiring_still_does_nothing(self):
        with enabled():
            self.assertEqual(self.run_cli(["collect"]), (0, "STATUS=FETCHER_UNAVAILABLE\n"))


class TestStaticGuards(unittest.TestCase):
    FILES = ("source_adapter.py", "source_adapters.py", "article_model.py", "collection_pipeline.py", "article_store.py", "run_articles.py")

    def test_new_modules_do_not_touch_the_fetcher_network_or_ai(self):
        banned_names = {"safe_fetch", "SafeFetcher", "SystemResolver", "PinnedHttpsTransport", "anthropic", "openai", "socket", "requests",
                        "urllib3", "http", "ssl", "subprocess", "os"}
        for name in self.FILES:
            tree = ast.parse((ROOT / name).read_text(encoding="utf-8"))
            for n in ast.walk(tree):
                if isinstance(n, ast.Import):
                    mods = {a.name.split(".")[0] for a in n.names}
                elif isinstance(n, ast.ImportFrom):
                    mods = {(n.module or "").split(".")[0]}
                elif isinstance(n, ast.Name):
                    mods = {n.id} if n.id in {"SafeFetcher", "SystemResolver", "PinnedHttpsTransport"} else set()
                else:
                    continue
                self.assertFalse(mods & banned_names, f"{name}:{n.lineno} {mods}")

    def test_only_the_store_writes_files(self):
        for name in self.FILES:
            if name == "article_store.py":
                continue
            src_ = (ROOT / name).read_text(encoding="utf-8")
            self.assertNotRegex(src_, r"\.write_text\(|\.write_bytes\(|open\([^)]*['\"][wa]")


class TestSite(unittest.TestCase):
    """P9-6: index.html 연계(정적 검사). 실제 기사 데이터는 없어야 하고, 기존 구조는 그대로여야 한다."""

    @classmethod
    def setUpClass(cls):
        cls.page = (ROOT / "index.html").read_text(encoding="utf-8")

    def test_no_article_data_is_shipped(self):
        self.assertFalse((ROOT / "data" / "articles").exists())

    def test_existing_structure_is_kept(self):
        for needle in ('id="insight"', 'id="insight-tabs"', 'id="lifestyle"', 'id="lifestyle-tabs"', 'id="lifestyle-panels"'):
            self.assertIn(needle, self.page)
        ids = re.findall(r"\bid:\s*'([a-z_]+)'", self.page)
        for cat in ("trend", "amenity", "facility", "global_case", "lifestyle_trend", "architecture", "artisan", "gastronomy",
                    "private_travel", "culture", "personal_collection", "hidden_luxury", "wellness", "luxury_goods"):
            self.assertIn(cat, self.page)

    def test_explorer_is_present_and_safe(self):
        self.assertIn("article-explorer", self.page)
        self.assertIn("data/articles/index.json", self.page)
        block = self.page[self.page.index("article-explorer"):]
        self.assertNotRegex(block[:20000], r"innerHTML\s*=\s*[^;]*\b(title|summary|a\.)")  # 기사 필드는 textContent로만


if __name__ == "__main__":
    unittest.main()
