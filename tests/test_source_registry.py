"""출처 Registry(P5-3): 기본 차단, 라이선스·이용 범위·출처 표시 검증, 공개 링크 검사, 데이터 무결성.

실제 Registry 파일은 읽기만 하고, 허용 경로는 임시 파일 + `REGISTRY_PATH` mock으로만 검증한다.
네트워크·환경변수·쓰기 호출이 일어나면 실패한다.
"""

import ast
import contextlib
import copy
import hashlib
import io
import json
import os
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

import content_quality as cq
import source_registry as sr
from dates import WeekPeriod
from tests.fetch_stubs import StubStatus
from source_registry import Decision, RegistryError

ROOT = Path(__file__).resolve().parent.parent
SECRET = "sk-ant-" + "z" * 30
PERIOD = WeekPeriod(year=2026, week_label="2026-09-W3", start=date(2026, 9, 21), end=date(2026, 9, 27))


def lic(**over):
    base = {"status": "approved", "type": "open_license", "evidence_url": "https://news.example.com/terms",
            "reviewed_on": "2026-09-01", "reviewed_by": "PR-12"}
    base.update(over)
    return base


def src(**over):
    base = {"id": "news_a", "name": "Example News", "enabled": True, "domains": ["news.example.com"],
            "license": lic(), "permitted_use": ["link", "title", "summary"],
            "attribution": {"required": True, "text": "Example News"}}
    base.update(over)
    return base


def reg(*sources, version=1):
    return {"schema_version": version, "sources": list(sources)}


def disabled_pending(**over):
    base = src(enabled=False, license=lic(status="pending", type="unknown", evidence_url="", reviewed_on="", reviewed_by=""),
               permitted_use=[], attribution={"required": False, "text": ""})
    base.update(over)
    return base


class RegistryCase(unittest.TestCase):
    TRAP_PROCESS = True  # subprocess로 깨끗한 인터프리터를 띄우는 테스트만 False

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        trips = []

        def trip(*a, **k):
            trips.append(a[:1])
            raise AssertionError("network/process call attempted")

        targets = ["socket.socket.connect", "socket.create_connection", "socket.getaddrinfo", "urllib.request.urlopen"]
        if self.TRAP_PROCESS:
            targets.append("subprocess.Popen")
        for target in targets:
            p = mock.patch(target, side_effect=trip)
            p.start()
            self.addCleanup(p.stop)
        self.trips = trips

    def tearDown(self):
        self.assertEqual(self.trips, [])

    def use(self, data=None, text=None, raw=None, name="r.json"):
        p = self.dir / name
        if raw is not None:
            p.write_bytes(raw)
        else:
            p.write_text(text if text is not None else json.dumps(data), encoding="utf-8")
        patcher = mock.patch.object(sr, "REGISTRY_PATH", str(p))
        patcher.start()
        self.addCleanup(patcher.stop)
        return p

    def assertSchemaError(self, data):
        with self.assertRaises(RegistryError) as cm:
            sr.parse_registry(data)
        self.assertEqual(cm.exception.code, "registry_schema")
        self.assertIsNone(cm.exception.__cause__)
        return cm.exception


class TestShippedRegistry(RegistryCase):
    def test_file_starts_empty(self):
        data = json.loads((ROOT / "ops" / "source_registry.json").read_text(encoding="utf-8"))
        self.assertEqual(data, {"schema_version": 1, "sources": []})
        self.assertEqual(sr.load_registry().sources, ())

    def test_every_source_in_the_shipped_registry_is_disabled(self):
        # 활성화는 승인된 PR이 이 테스트까지 함께 바꿀 때만 가능하다.
        self.assertTrue(all(not s.enabled for s in sr.load_registry().sources))

    def test_default_path_points_to_ops(self):
        self.assertEqual(Path(sr.REGISTRY_PATH), ROOT / "ops" / "source_registry.json")

    def test_everything_is_blocked_by_default(self):
        for sid in ("news_a", "anything", "a", "x" * 40):
            self.assertEqual(sr.decide_source(sid), Decision(False, "source_unregistered"))
            self.assertFalse(sr.is_source_enabled(sid))
        for url in ("https://news.example.com/a", "https://a.com/x", "https://www.chosun.com/a/b/"):
            self.assertEqual(sr.decide_url(url), Decision(False, "source_unregistered"))

    def test_invalid_inputs_are_blocked_with_specific_codes(self):
        for sid in ("", "Bad-ID", None, 5, b"x", ["a"], "a" * 41, " a", "a b"):
            self.assertEqual(sr.decide_source(sid), Decision(False, "source_invalid"), repr(sid))
        for url in ("", None, 5, "http://a.com/x", "https://a.com/x?y=1", "https://a.com/x#f", "https://127.0.0.1/x",
                    "https://user@a.com/x", "https://A.com/x", "javascript:alert(1)", "https://localhost/x",
                    "https://example.com/" + "a" * 300):
            self.assertEqual(sr.decide_url(url), Decision(False, "url_invalid"), repr(url)[:50])
        for use in ("video", "", None, 5, "FULL_TEXT"):
            self.assertEqual(sr.decide_source("news_a", use), Decision(False, "use_not_permitted"))
            self.assertEqual(sr.decide_url("https://a.com/x", use), Decision(False, "use_not_permitted"))


class TestFailClosedFiles(RegistryCase):
    def assertBlocked(self, code):
        with self.assertRaises(RegistryError) as cm:
            sr.load_registry()
        self.assertEqual(cm.exception.code, code)
        self.assertIsNone(cm.exception.__cause__)
        self.assertIsNone(cm.exception.__context__)
        self.assertEqual(sr.decide_source("news_a"), Decision(False, code))
        self.assertEqual(sr.decide_url("https://news.example.com/a"), Decision(False, code))
        self.assertFalse(sr.is_source_enabled("news_a"))

    def test_missing_file_and_directory(self):
        patcher = mock.patch.object(sr, "REGISTRY_PATH", str(self.dir / "none.json"))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.assertBlocked("registry_missing")
        patcher.stop()
        patcher2 = mock.patch.object(sr, "REGISTRY_PATH", str(self.dir))
        patcher2.start()
        self.addCleanup(patcher2.stop)
        self.assertBlocked("registry_missing")

    def test_corrupt_files(self):
        for i, raw in enumerate((b"", b"{", b"not json", b"[]", b"null", b'{"a":1,}',
                                 b'{"schema_version":1,"schema_version":1,"sources":[]}',
                                 b'{"schema_version":NaN,"sources":[]}',
                                 b"\xef\xbb\xbf" + b'{"schema_version":1,"sources":[]}',
                                 b"\xff\xfe{}", b" " * (1024 * 1024 + 1))):
            with self.subTest(i=i):
                with contextlib.ExitStack() as st:
                    p = self.dir / f"c{i}.json"
                    p.write_bytes(raw)
                    st.enter_context(mock.patch.object(sr, "REGISTRY_PATH", str(p)))
                    self.assertBlocked("registry_corrupt")

    def test_duplicate_keys_inside_a_source_are_corrupt(self):
        text = ('{"schema_version":1,"sources":[{"id":"a","id":"b","name":"n","enabled":false,"domains":["a.com"],'
                '"license":{"status":"pending","type":"unknown","evidence_url":"","reviewed_on":"","reviewed_by":""},'
                '"permitted_use":[],"attribution":{"required":false,"text":""}}]}')
        self.use(text=text)
        self.assertBlocked("registry_corrupt")

    def test_schema_errors_block_everything_even_valid_sources(self):
        self.use(reg(src(), src(id="news_b", domains=["b.example.com"], enabled="yes")))
        self.assertBlocked("registry_schema")

    def test_unexpected_exception_is_normalized(self):
        self.use(reg())
        with mock.patch.object(sr, "_read", side_effect=RuntimeError(SECRET)):
            with self.assertRaises(RegistryError) as cm:
                sr.load_registry()
            self.assertEqual(cm.exception.code, "registry_error")
            self.assertNotIn("SECRET", repr(cm.exception) + str(cm.exception))
            self.assertNotIn("zzzz", repr(cm.exception))
            self.assertIsNone(cm.exception.__cause__)
            self.assertIsNone(cm.exception.__context__)
            self.assertEqual(sr.decide_source("news_a"), Decision(False, "registry_error"))
        with mock.patch.object(sr, "_read", side_effect=RegistryError(SECRET)):
            with self.assertRaises(RegistryError) as cm:
                sr.load_registry()
            self.assertEqual(cm.exception.code, "registry_error")  # 알 수 없는 코드는 정규화한다

    def test_errors_never_contain_input_values(self):
        data = reg(src(name=SECRET, domains=[SECRET]))
        err = self.assertSchemaError(data)
        self.assertNotIn("zzzz", repr(err) + str(err) + repr(err.args))

    def test_load_has_no_path_parameter(self):
        import inspect
        self.assertEqual(list(inspect.signature(sr.load_registry).parameters), [])
        for fn in (sr.decide_source, sr.decide_url):
            self.assertEqual(list(inspect.signature(fn).parameters)[1:], ["use"])


class TestSchemaValidation(RegistryCase):
    def test_valid_sources_parse(self):
        r = sr.parse_registry(reg(src(), disabled_pending(id="news_b", domains=["b.example.com"])))
        self.assertEqual([s.id for s in r.sources], ["news_a", "news_b"])
        a = r.by_id("news_a")
        self.assertEqual((a.enabled, a.license_status, a.license_type), (True, "approved", "open_license"))
        self.assertEqual(a.domains, ("news.example.com",))
        self.assertEqual(a.permitted_use, ("link", "title", "summary"))
        self.assertIs(r.by_domain("news.example.com"), a)
        self.assertIsNone(r.by_domain("www.news.example.com"))
        self.assertIsNone(r.by_id("nope"))
        with self.assertRaises(Exception):
            a.enabled = False  # frozen

    def test_all_license_types_and_statuses_parse_when_consistent(self):
        for t in ("public_domain", "open_license", "contract", "terms_permit"):
            sr.parse_registry(reg(src(license=lic(type=t), permitted_use=["link"])))
        for status in ("pending", "denied", "unknown"):
            sr.parse_registry(reg(src(enabled=False, license=lic(status=status, type="unknown", evidence_url="",
                                                                  reviewed_on="", reviewed_by=""),
                                      permitted_use=[], attribution={"required": False, "text": ""})))
        sr.parse_registry(reg(src(enabled=False, license=lic(status="pending"), permitted_use=["link"])))

    def test_invalid_scalar_fields(self):
        bad = {
            "id upper": src(id="News"), "id dash": src(id="bad-id"), "id empty": src(id=""), "id long": src(id="a" * 41),
            "id none": src(id=None), "id int": src(id=5),
            "name url": src(name="https://x.com/a"), "name empty": src(name=""), "name long": src(name="x" * 81),
            "name int": src(name=5), "name secret": src(name=SECRET),
            "enabled int": src(enabled=1), "enabled str": src(enabled="true"), "enabled none": src(enabled=None),
        }
        for label, s in bad.items():
            with self.subTest(label):
                self.assertSchemaError(reg(s))

    def test_invalid_domains(self):
        bad = {
            "empty list": [], "string": "x.com", "non-string": [5], "ip": ["127.0.0.1"], "localhost": ["localhost"],
            "uppercase": ["EXAMPLE.com"], "wildcard": ["*.example.com"], "port": ["example.com:8443"],
            "scheme": ["https://example.com"], "path": ["example.com/a"], "trailing dot": ["example.com."],
            "internal": ["metadata.google.internal"], "single label": ["intranet"], "unicode": ["예시.com"],
            "duplicate in source": ["a.com", "a.com"], "too many": [f"d{i}.example.com" for i in range(11)],
            "ipv6": ["[::1]"], "empty string": [""], "none": None,
        }
        for label, d in bad.items():
            with self.subTest(label):
                self.assertSchemaError(reg(src(domains=d)))

    def test_invalid_license_fields(self):
        bad = {
            "status case": lic(status="APPROVED"), "status unknown value": lic(status="maybe"),
            "status none": lic(status=None), "type unknown value": lic(type="cc"), "type case": lic(type="UNKNOWN"),
            "evidence http": lic(evidence_url="http://news.example.com/terms"),
            "evidence query": lic(evidence_url="https://news.example.com/terms?v=1"),
            "evidence fragment": lic(evidence_url="https://news.example.com/terms#a"),
            "evidence ip": lic(evidence_url="https://127.0.0.1/terms"),
            "evidence port": lic(evidence_url="https://news.example.com:8443/terms"),
            "evidence int": lic(evidence_url=5), "evidence none": lic(evidence_url=None),
            "date bad month": lic(reviewed_on="2026-13-01"), "date unpadded": lic(reviewed_on="2026-9-1"),
            "date text": lic(reviewed_on="yesterday"), "date int": lic(reviewed_on=20260901),
            "reviewer secret": lic(reviewed_by=SECRET), "reviewer spaces": lic(reviewed_by="a b"),
            "reviewer int": lic(reviewed_by=5),
            "extra key": {**lic(), "note": "x"}, "missing key": {k: v for k, v in lic().items() if k != "type"},
            "not an object": [],
        }
        for label, l in bad.items():
            with self.subTest(label):
                self.assertSchemaError(reg(src(license=l)))

    def test_license_cross_rules(self):
        bad = {
            "approved with unknown type": src(license=lic(type="unknown")),
            "approved with unknown type (disabled source)": src(enabled=False, license=lic(type="unknown"),
                                                                permitted_use=["link"]),
            "approved without evidence": src(license=lic(evidence_url="")),
            "approved without review date": src(license=lic(reviewed_on="")),
            "approved without reviewer": src(license=lic(reviewed_by="")),
            "enabled but pending": src(license=lic(status="pending")),
            "enabled but denied": src(license=lic(status="denied")),
            "enabled but unknown status": src(license=lic(status="unknown", type="unknown")),
            "enabled with empty permitted use": src(permitted_use=[]),
            "excerpt with terms_permit": src(license=lic(type="terms_permit"), permitted_use=["link", "excerpt"]),
            "full_text with terms_permit": src(license=lic(type="terms_permit"), permitted_use=["full_text"]),
            "full_text disabled source still validated": src(enabled=False, license=lic(type="terms_permit"),
                                                             permitted_use=["full_text"]),
        }
        for label, s in bad.items():
            with self.subTest(label):
                self.assertSchemaError(reg(s))
        for t in ("public_domain", "open_license", "contract"):
            sr.parse_registry(reg(src(license=lic(type=t), permitted_use=["link", "excerpt", "full_text"])))

    def test_permitted_use_validation(self):
        bad = {"duplicate": ["link", "link"], "unknown": ["video"], "string": "link", "non-string": [5],
               "case": ["Link"], "none": None, "too many": ["link", "title", "summary", "excerpt", "full_text", "link"]}
        for label, uses in bad.items():
            with self.subTest(label):
                self.assertSchemaError(reg(src(permitted_use=uses)))

    def test_attribution_validation(self):
        bad = {
            "required but empty": {"required": True, "text": ""},
            "required not bool": {"required": "yes", "text": "x"},
            "required int": {"required": 1, "text": "x"},
            "url in text": {"required": True, "text": "see https://example.com/a"},
            "secret in text": {"required": True, "text": SECRET},
            "text too long": {"required": True, "text": "x" * 161},
            "extra key": {"required": True, "text": "x", "link": "y"},
            "missing key": {"required": True},
            "not an object": "Example News",
        }
        for label, a in bad.items():
            with self.subTest(label):
                self.assertSchemaError(reg(src(attribution=a)))
        sr.parse_registry(reg(src(attribution={"required": False, "text": ""})))
        sr.parse_registry(reg(src(attribution={"required": False, "text": "Example News"})))

    def test_unknown_and_missing_source_fields(self):
        for key in ("id", "name", "enabled", "domains", "license", "permitted_use", "attribution"):
            with self.subTest(missing=key):
                s = src()
                del s[key]
                self.assertSchemaError(reg(s))
        self.assertSchemaError(reg({**src(), "extra": 1}))
        self.assertSchemaError(reg({**src(), "Id": "x"}))

    def test_registry_level_rules(self):
        self.assertSchemaError(reg(src(), src()))  # 같은 ID와 같은 도메인
        self.assertSchemaError(reg(src(), src(domains=["other.example.com"])))  # 같은 ID, 다른 도메인
        self.assertSchemaError(reg(src(), src(id="news_b")))  # 같은 도메인
        self.assertSchemaError(reg(src(), src(id="news_b", domains=["x.example.com", "news.example.com"])))
        for version in (2, 0, "1", True, 1.0, None):
            self.assertSchemaError(reg(version=version))
        for data in ([], None, "x", 5, {"schema_version": 1}, {"sources": []},
                     {"schema_version": 1, "sources": [], "extra": 1}, {"schema_version": 1, "sources": {}},
                     {"schema_version": 1, "sources": "x"}, {"schema_version": 1, "sources": [5]},
                     {"schema_version": 1, "sources": [None]}):
            with self.subTest(data=repr(data)[:40]):
                self.assertSchemaError(data)
        many = [disabled_pending(id=f"s{i}", domains=[f"s{i}.example.com"]) for i in range(sr.MAX_SOURCES)]
        self.assertEqual(len(sr.parse_registry(reg(*many)).sources), sr.MAX_SOURCES)
        self.assertSchemaError(reg(*many, disabled_pending(id="over", domains=["over.example.com"])))

    def test_one_bad_source_rejects_the_whole_registry(self):
        self.assertSchemaError(reg(src(), disabled_pending(id="news_b", domains=["b.example.com"], name="")))


class TestDecisions(RegistryCase):
    def test_enabled_approved_source_is_allowed_for_permitted_uses_only(self):
        self.use(reg(src()))
        self.assertEqual(sr.decide_source("news_a"), Decision(True, "ok", "news_a", "Example News"))
        self.assertTrue(sr.is_source_enabled("news_a"))
        self.assertTrue(sr.decide_source("news_a", "title").allowed)
        self.assertTrue(sr.decide_source("news_a", "summary").allowed)
        for use in ("excerpt", "full_text"):
            self.assertEqual(sr.decide_source("news_a", use), Decision(False, "use_not_permitted", "news_a"))
        self.assertEqual(sr.decide_source("news_b"), Decision(False, "source_unregistered"))

    def test_attribution_is_returned_only_when_required(self):
        self.use(reg(src(attribution={"required": False, "text": "Example News"})))
        self.assertEqual(sr.decide_source("news_a").attribution, "")
        self.use(reg(src()), name="r2.json")
        self.assertEqual(sr.decide_source("news_a").attribution, "Example News")

    def test_disabled_and_unverified_sources_are_blocked(self):
        self.use(reg(src(enabled=False),
                     disabled_pending(id="news_p", domains=["p.example.com"]),
                     src(id="news_d", domains=["d.example.com"], enabled=False, license=lic(status="denied"),
                         permitted_use=["link"]),
                     src(id="news_u", domains=["u.example.com"], enabled=False,
                         license=lic(status="unknown", type="unknown", evidence_url="", reviewed_on="", reviewed_by=""),
                         permitted_use=[])))
        for sid in ("news_a", "news_p", "news_d", "news_u"):
            self.assertEqual(sr.decide_source(sid), Decision(False, "source_disabled", sid))
            self.assertFalse(sr.is_source_enabled(sid))
        for host in ("news.example.com", "p.example.com", "d.example.com", "u.example.com"):
            d = sr.decide_url(f"https://{host}/a")
            self.assertFalse(d.allowed)
            self.assertEqual(d.code, "source_disabled")

    def test_defensive_license_check_blocks_even_if_a_source_is_built_by_hand(self):
        r = sr.parse_registry(reg(src()))
        s = r.by_id("news_a")
        for status, ltype in (("pending", "open_license"), ("denied", "open_license"), ("unknown", "unknown"),
                              ("approved", "unknown")):
            forged = sr.Source(**{**s.__dict__, "license_status": status, "license_type": ltype})
            self.assertEqual(sr._decide(r, forged, "link"), Decision(False, "license_unverified", "news_a"))

    def test_url_decision_matches_hosts_exactly(self):
        self.use(reg(src(domains=["news.example.com", "m.news.example.com"])))
        for url in ("https://news.example.com/a", "https://news.example.com/", "https://m.news.example.com/x/y",
                    "https://news.example.com:443/a"):
            self.assertEqual(sr.decide_url(url), Decision(True, "ok", "news_a", "Example News"), url)
        for url in ("https://www.news.example.com/a", "https://example.com/a", "https://evil-news.example.com/a",
                    "https://news.example.com.evil.com/a", "https://xnews.example.com/a"):
            self.assertEqual(sr.decide_url(url), Decision(False, "source_unregistered"), url)
        for url in ("http://news.example.com/a", "https://news.example.com/a?x=1", "https://NEWS.example.com/a",
                    "https://user@news.example.com/a", "https://news.example.com:8443/a", "https://news.example.com./a",
                    "ftp://news.example.com/a", "https://news.example.com/%00"):
            self.assertEqual(sr.decide_url(url), Decision(False, "url_invalid"), url)

    def test_url_decision_respects_permitted_use(self):
        self.use(reg(src()))
        self.assertTrue(sr.decide_url("https://news.example.com/a", "summary").allowed)
        self.assertEqual(sr.decide_url("https://news.example.com/a", "full_text"),
                         Decision(False, "use_not_permitted", "news_a"))

    def test_decisions_do_not_depend_on_the_environment(self):
        self.use(reg(src(enabled=False)))
        env = {"SOURCE_REGISTRY": "allow", "ENABLE_SOURCES": "1", "AI_POLICY": "allowed", "SOURCES_ENABLED": "news_a"}
        with mock.patch.dict(os.environ, env):
            self.assertEqual(sr.decide_source("news_a"), Decision(False, "source_disabled", "news_a"))
            self.assertFalse(sr.is_source_enabled("news_a"))

    def test_registry_is_reread_on_every_decision(self):
        p = self.use(reg())
        self.assertEqual(sr.decide_source("news_a").code, "source_unregistered")
        p.write_text(json.dumps(reg(src())), encoding="utf-8")
        self.assertTrue(sr.decide_source("news_a").allowed)
        p.write_text("{", encoding="utf-8")
        self.assertEqual(sr.decide_source("news_a"), Decision(False, "registry_corrupt"))
        p.unlink()
        self.assertEqual(sr.decide_source("news_a"), Decision(False, "registry_missing"))

    def test_decision_objects_are_immutable(self):
        d = sr.decide_source("news_a")
        with self.assertRaises(Exception):
            d.allowed = True


class TestPublicLink(RegistryCase):
    def test_valid_urls_are_kept_unchanged(self):
        for url in ("https://a.com/x", "https://www.chosun.com/economy/2026/09/23/ABCDEF/",
                    "https://news.example.co.kr/a_b-c.html", "https://example.com:443/news/1",
                    "https://example.com/%ED%95%9C%EA%B8%80", "https://xn--e1afmkfd.xn--p1ai/"):
            with self.subTest(url=url):
                self.assertEqual(sr.check_public_link(url), (url, "ok"))
                self.assertEqual(sr.public_link(url), url)

    def test_unsafe_urls_are_removed_with_a_reason_code(self):
        cases = {
            "http://a.com/x": "scheme", "ftp://a.com/x": "scheme", "javascript:alert(1)": "scheme", "file:///etc/passwd": "scheme",
            "https://a.com/x?y=1": "query", "https://a.com/x#f": "fragment", "https://user:pw@a.com/x": "userinfo",
            "https://a.com:8443/x": "port", "https://127.0.0.1/x": "tld", "https://169.254.169.254/latest": "tld",
            "https://[::1]/x": "ip_literal", "https://localhost/x": "single_label", "https://A.com/x": "uppercase",
            "https://a.com./x": "trailing_dot", "https://a.com/한글": "non_ascii", "https://a.com/%00": "control_escape",
            "https://metadata.google.internal/x": "internal_domain",
        }
        for url, code in cases.items():
            with self.subTest(url=url):
                self.assertEqual(sr.check_public_link(url), ("", f"public_url:{code}"))
                self.assertEqual(sr.public_link(url), "")
        self.assertEqual(sr.check_public_link("https://a.com/" + "a" * 300), ("", "public_url:too_long"))

    def test_empty_and_non_string_inputs(self):
        self.assertEqual(sr.check_public_link(""), ("", "empty"))
        self.assertEqual(sr.check_public_link(None), ("", "empty"))
        for bad in (5, b"https://a.com", ["https://a.com"], object()):
            with self.subTest(bad=type(bad).__name__):
                self.assertEqual(sr.check_public_link(bad)[0], "")
                self.assertTrue(sr.check_public_link(bad)[1].startswith("public_url:"))

    def test_reasons_never_echo_the_input(self):
        url = "https://a.com/" + SECRET
        clean, reason = sr.check_public_link(url)
        self.assertEqual(clean, "")
        self.assertNotIn("zzzz", reason)
        self.assertNotIn("a.com", reason)


class TestFilterItemsPublicLinks(RegistryCase):
    def item(self, title="가나다 라마바 사아자", url="https://a.com/x", d="2026-09-23"):
        return {"title": title, "summary": "s", "source": "m", "source_url": url, "date": d}

    def filter(self, items, index=None, **kw):
        log = []
        calls = []
        kept = cq.filter_items(items, PERIOD, [] if index is None else index, "k", "domestic", log,
                               fetch=kw.pop("fetch", StubStatus(lambda u: calls.append(u) or 200)), **kw)
        return kept, log, calls

    def test_unsafe_url_is_dropped_from_the_link_but_the_item_is_preserved(self):
        for url, code in (("http://a.com/x", "scheme"), ("https://a.com/x?id=1", "query"),
                          ("https://127.0.0.1/x", "tld"), ("https://a.com/한글", "non_ascii")):
            with self.subTest(url=url):
                kept, log, calls = self.filter([self.item(url=url)])
                self.assertEqual(len(kept), 1)
                self.assertEqual(kept[0]["source_url"], "")
                self.assertEqual(kept[0]["title"], "가나다 라마바 사아자")
                self.assertEqual(kept[0]["summary"], "s")
                self.assertEqual(calls, [])  # 부적합 URL에는 확인 요청도 하지 않는다
                rows = [r for r in log if r.get("action") == "url_check"]
                self.assertEqual([(r["url_status"], r["detail"]) for r in rows], [("invalid", f"public_url:{code}")])

    def test_valid_urls_are_kept_and_checked_once(self):
        kept, log, calls = self.filter([self.item(url="https://a.com/x")])
        self.assertEqual(kept[0]["source_url"], "https://a.com/x")
        self.assertEqual(calls, ["https://a.com/x"])
        self.assertEqual(log, [])

    def test_validation_applies_even_when_url_verification_is_off(self):
        kept, log, calls = self.filter([self.item(url="https://a.com/x?y=1")], verify_urls=False)
        self.assertEqual(kept[0]["source_url"], "")
        self.assertEqual(calls, [])
        self.assertEqual([r["detail"] for r in log if r.get("action") == "url_check"], ["public_url:query"])

    def test_items_without_a_url_are_unchanged(self):
        kept, log, calls = self.filter([self.item(url="")])
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0]["source_url"], "")
        self.assertEqual((log, calls), ([], []))

    def test_duplicate_detection_still_uses_the_original_url(self):
        unsafe = "https://a.com/x?id=1"
        index = []
        kept1, _, _ = self.filter([self.item(title="완전히 다른 첫번째 제목입니다", url=unsafe)], index=index)
        self.assertEqual(kept1[0]["source_url"], "")
        kept2, log2, _ = self.filter([self.item(title="전혀 상관없는 두번째 기사입니다", url=unsafe)], index=index)
        self.assertEqual(kept2, [])  # 같은 원본 URL은 링크가 비워졌어도 중복으로 판정한다
        self.assertTrue([r for r in log2 if r.get("action") == "excluded"])

    def test_legacy_data_is_not_modified_by_merging(self):
        legacy = {"week": "2026-09-W2", "category": "k", "range_label": "r",
                  "domestic": [{"title": "옛 기사", "summary": "s", "source": "m",
                                "source_url": "http://old.example.com/a?x=1", "date": "2026-09-10"}],
                  "global": []}
        path = self.dir / "2026-09-W2_k.json"
        original = json.dumps(legacy, ensure_ascii=False, indent=2)
        path.write_text(original, encoding="utf-8")
        # 새 항목이 없으면 파일을 다시 쓰지 않는다
        cq.merge_category_file(path, "2026-09-W2", "k", "r", [], [])
        self.assertEqual(path.read_text(encoding="utf-8"), original)
        # 새 항목이 있으면 기존 항목은 그대로 두고 뒤에 추가한다
        new_item = {"title": "새 기사", "summary": "s", "source": "m", "source_url": "", "date": "2026-09-23"}
        data = cq.merge_category_file(path, "2026-09-W2", "k", "r", [new_item], [])
        self.assertEqual(data["domestic"][0], legacy["domestic"][0])
        self.assertEqual(len(data["domestic"]), 2)

    def test_real_repository_data_is_not_touched(self):
        before = snapshot()
        self.filter([self.item(url="https://a.com/x?y=1")])
        sr.decide_source("news_a")
        sr.decide_url("https://a.com/x")
        self.assertEqual(snapshot(), before)


def snapshot():
    files = []
    for d in ("data", "ops", "api"):
        base = ROOT / d
        if base.exists():
            files += sorted(p for p in base.rglob("*") if p.is_file())
    return {str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest() for p in files}


class TestModuleIntegrity(RegistryCase):
    TRAP_PROCESS = False

    def source_tree(self):
        return ast.parse((ROOT / "source_registry.py").read_text(encoding="utf-8"))

    def test_imports_are_limited_to_stdlib_and_p5_1_modules(self):
        mods = set()
        for n in ast.walk(self.source_tree()):
            if isinstance(n, ast.Import):
                mods |= {a.name.split(".")[0] for a in n.names}
            elif isinstance(n, ast.ImportFrom):
                mods.add((n.module or "").split(".")[0])
        self.assertEqual(mods, {"__future__", "functools", "os", "dataclasses", "urllib", "strict_json", "public_validation"})

    def test_module_does_not_write_read_env_or_use_the_network(self):
        tree = self.source_tree()
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
        attrs = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        for forbidden in ("open", "eval", "exec", "__import__", "getattr", "setattr"):
            self.assertNotIn(forbidden, names)
        for forbidden in ("environ", "getenv", "write_text", "write_bytes", "write", "unlink", "remove", "rename",
                          "replace", "mkdir", "makedirs", "rmdir", "system", "popen", "urlopen"):
            self.assertNotIn(forbidden, attrs)

    def import_in_subprocess(self):
        import subprocess
        import sys
        watched = ("anthropic", "backends", "ai_policy", "ops_state", "collect", "dotenv", "openpyxl", "requests")
        code = chr(10).join((
            "import sys",
            "sys.path.insert(0, %r)" % str(ROOT),
            "before = set(sys.modules)",
            "import source_registry",
            "print(sorted(m for m in set(sys.modules) - before if m.split('.')[0] in %r))" % (watched,),
        ))
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, encoding="utf-8",
                           errors="replace", cwd=str(ROOT), timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    def test_module_does_not_import_ai_backend_or_network_modules(self):
        self.assertEqual(self.import_in_subprocess(), "[]")

    def test_import_has_no_side_effects_on_files(self):
        before = snapshot()
        self.import_in_subprocess()
        self.assertEqual(snapshot(), before)

    def test_constants_are_immutable_tuples_or_frozensets(self):
        for const in (sr.LICENSE_STATUSES, sr.LICENSE_TYPES, sr.USES, sr.CODES):
            self.assertIsInstance(const, tuple)
        self.assertIsInstance(sr.FULL_TEXT_LICENSES, frozenset)
        self.assertIsInstance(sr.RICH_USES, frozenset)
        self.assertTrue(set(sr.RICH_USES) <= set(sr.USES))
        self.assertTrue(sr.FULL_TEXT_LICENSES <= set(sr.LICENSE_TYPES) - {"unknown"})

    def test_parse_returns_deeply_immutable_structures(self):
        data = reg(src())
        frozen = copy.deepcopy(data)
        r = sr.parse_registry(data)
        data["sources"][0]["domains"].append("evil.com")  # 원본을 바꿔도 결과는 영향 없음
        data["sources"][0]["permitted_use"].append("full_text")
        self.assertEqual(r.sources[0].domains, ("news.example.com",))
        self.assertEqual(r.sources[0].permitted_use, ("link", "title", "summary"))
        self.assertIsInstance(r.sources, tuple)
        self.assertEqual(sr.parse_registry(frozen).sources[0].domains, ("news.example.com",))

    def test_shipped_registry_file_format(self):
        raw = (ROOT / "ops" / "source_registry.json").read_bytes()
        self.assertNotIn(b"\r", raw)
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
        raw.decode("utf-8")

    def test_codes_listed(self):
        for code in ("registry_missing", "registry_corrupt", "registry_schema", "registry_error", "source_invalid",
                     "source_unregistered", "source_disabled", "license_unverified", "use_not_permitted", "url_invalid"):
            self.assertIn(code, sr.CODES)


if __name__ == "__main__":
    unittest.main()
