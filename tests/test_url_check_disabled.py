"""SafeFetcher 도입 전: 기사 URL 확인이 네트워크 요청을 하지 않는지(fail-closed) 확인한다.

기존 `_http_status`는 `urlopen`으로 임의 URL에 HEAD/GET을 보냈다(사설 IP·메타데이터 주소·리다이렉트 SSRF 위험).
이 테스트는 소켓·urllib·http.client·subprocess 호출을 함정으로 바꿔 놓고 기본 경로를 실행하며, 어떤 호출도 없어야 통과한다.
외부 네트워크는 사용하지 않는다.
"""

import ast
import contextlib
import inspect
import io
import json
import os
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

import content_quality as cq
import run_insight
import run_lifestyle
from dates import WeekPeriod
from tests.fetch_stubs import StubStatus

ROOT = Path(__file__).resolve().parent.parent
PERIOD = WeekPeriod(year=2026, week_label="2026-09-W3", start=date(2026, 9, 21), end=date(2026, 9, 27))

INTERNAL_URLS = (
    "http://169.254.169.254/latest/meta-data/",
    "http://10.0.0.1/admin",
    "http://127.0.0.1:8080/x",
    "http://192.168.0.1/",
    "http://metadata.google.internal./computeMetadata/v1/",
    "http://localhost.example.com/",
    "http://redirector.example.com/?to=http://10.0.0.1/",
    "https://a.com/x",
)

PUBLIC_URLS = ("https://a.com/x", "https://news.example.co.kr/a_b-c.html", "https://example.com:443/news/1")
EXPECTED_DETAIL = "UrlCheckDisabled"


class NetworkTripwire(contextlib.ExitStack):
    """네트워크·프로세스 진입점을 함정으로 바꾼다. `calls`가 비어 있어야 한다."""

    TARGETS = (
        "socket.socket.connect", "socket.socket.connect_ex", "socket.create_connection", "socket.getaddrinfo",
        "socket.gethostbyname", "urllib.request.urlopen", "urllib.request.OpenerDirector.open",
        "http.client.HTTPConnection.connect", "http.client.HTTPConnection.request", "ssl.SSLContext.wrap_socket",
        "subprocess.Popen",
    )

    def __init__(self):
        super().__init__()
        self.calls = []

    def __enter__(self):
        super().__enter__()

        def trip(*a, **k):
            self.calls.append(a[:1])
            raise AssertionError("network/process call attempted")

        for target in self.TARGETS:
            self.enter_context(mock.patch(target, side_effect=trip))
        return self


def item(title="가나다 라마바 사아자", url="https://a.com/x", d="2026-09-23"):
    return {"title": title, "summary": "s", "source": "m", "source_url": url, "date": d}


class DefaultChecksDoNotTouchTheNetwork(unittest.TestCase):
    def test_http_status_fails_closed_without_any_request(self):
        for url in INTERNAL_URLS:
            with self.subTest(url=url), NetworkTripwire() as net:
                with self.assertRaises(cq.UrlCheckDisabled):
                    cq._http_status(url)
                with self.assertRaises(cq.UrlCheckDisabled):
                    cq._http_status(url, timeout=0.1)
                self.assertEqual(net.calls, [])

    def test_url_check_exception_is_not_a_network_error_class(self):
        # DNS·연결·HTTP 오류 계열로 오해되어 재시도·분기되지 않도록 OSError/URLError와 무관해야 한다.
        self.assertTrue(issubclass(cq.UrlCheckDisabled, RuntimeError))
        self.assertFalse(issubclass(cq.UrlCheckDisabled, OSError))

    def test_check_url_default_is_unverified_and_never_ok(self):
        for url in INTERNAL_URLS:
            with self.subTest(url=url), NetworkTripwire() as net:
                self.assertEqual(cq.check_url(url), ("unverified", EXPECTED_DETAIL))
                self.assertEqual(net.calls, [])

    def test_format_validation_is_unchanged(self):
        with NetworkTripwire() as net:
            for bad in ("not a url", "", "ftp://a.com/x", "http://nodot/", "https://a.com/x y"):
                self.assertEqual(cq.check_url(bad), ("invalid", "format"), bad)
            self.assertEqual(net.calls, [])

    def test_injected_fetchers_still_work_for_tests(self):
        self.assertEqual(cq.check_url("https://a.com", StubStatus(lambda u: 200))[0], "ok")
        self.assertEqual(cq.check_url("https://a.com", StubStatus(lambda u: 404)), ("invalid", "http_404"))
        self.assertEqual(cq.check_url("https://a.com", StubStatus(lambda u: 403)), ("unverified", "http_403"))

    def test_defaults_are_bound_to_the_disabled_checker(self):
        self.assertIs(inspect.signature(cq.filter_items).parameters["fetch"].default, cq._http_status)
        self.assertIs(inspect.signature(cq.check_url).parameters["fetch"].default, cq._http_status)
        self.assertTrue(inspect.signature(cq.filter_items).parameters["verify_urls"].default)

    def test_module_has_no_network_symbols(self):
        for name in ("urlopen", "Request", "HTTPError", "urlretrieve", "socket", "http", "ssl"):
            self.assertFalse(hasattr(cq, name), name)


class FilterItemsKeepsNormalBehaviourWithoutNetwork(unittest.TestCase):
    def run_filter(self, items, **kwargs):
        log = []
        with NetworkTripwire() as net:
            kept = cq.filter_items(items, PERIOD, [], "k", "domestic", log, **kwargs)
        self.assertEqual(net.calls, [])
        return kept, log

    def test_default_verification_keeps_public_urls_and_logs_unverified(self):
        for url in PUBLIC_URLS:
            with self.subTest(url=url):
                kept, log = self.run_filter([item(url=url)])
                self.assertEqual([k["source_url"] for k in kept], [url])  # 공개 가능한 URL은 지우지 않는다
                checks = [r for r in log if r.get("action") == "url_check"]
                self.assertEqual(len(checks), 1)
                self.assertEqual(checks[0]["url_status"], "unverified")
                self.assertEqual(checks[0]["detail"], EXPECTED_DETAIL)

    def test_internal_looking_urls_are_dropped_from_the_public_link_but_the_item_is_kept(self):
        # P5-3: 신규 기사 URL은 validate_url로 공개 전에 검증한다. 부적합 URL은 링크만 비우고 기사 데이터는 보존한다.
        for url in INTERNAL_URLS[:-1]:
            with self.subTest(url=url):
                kept, log = self.run_filter([item(url=url)])
                self.assertEqual(len(kept), 1)
                self.assertEqual(kept[0]["source_url"], "")
                self.assertEqual(kept[0]["title"], "가나다 라마바 사아자")
                checks = [r for r in log if r.get("action") == "url_check"]
                self.assertEqual(len(checks), 1)  # 한 항목에 한 번만 기록한다(확인 요청도 보내지 않는다)
                self.assertEqual(checks[0]["url_status"], "invalid")
                self.assertTrue(checks[0]["detail"].startswith("public_url:"))

    def test_malformed_urls_are_still_marked_invalid_and_cleared(self):
        kept, log = self.run_filter([item(url="not a url")])
        self.assertEqual(kept[0]["source_url"], "")
        self.assertEqual([r["url_status"] for r in log if r.get("action") == "url_check"], ["invalid"])

    def test_items_without_urls_and_verify_urls_false_make_no_url_log(self):
        kept, log = self.run_filter([item(url="")])
        self.assertEqual(len(kept), 1)
        self.assertFalse([r for r in log if r.get("action") == "url_check"])
        kept, log = self.run_filter([item(url="https://a.com/x")], verify_urls=False)
        self.assertEqual(len(kept), 1)
        self.assertFalse([r for r in log if r.get("action") == "url_check"])

    def test_date_and_duplicate_filtering_are_unchanged(self):
        items = [item(title="가나다 라마바 사아자", url="https://a.com/1", d="2026-09-23"),
                 item(title="전혀 다른 제목의 기사 입니다", url="https://a.com/2", d="2026-08-01"),
                 item(title="가나다 라마바 사아자", url="https://a.com/1", d="2026-09-23")]
        kept, log = self.run_filter(items)
        self.assertEqual([k["source_url"] for k in kept], ["https://a.com/1"])
        reasons = [r.get("reason") for r in log if r.get("action") == "excluded"]
        self.assertIn("date_out_of_range", reasons)
        self.assertEqual(len(reasons), 2)

    def test_ops_state_counts_the_unverified_urls(self):
        import ops_state
        _, log = self.run_filter([item(url="https://a.com/x")])
        summary = ops_state.summarize_log(log, "k")
        self.assertEqual(summary["url_check"], {"invalid": 0, "unverified": 1})


class WeeklyRunWithDefaultVerificationIsNetworkFree(unittest.TestCase):
    """run_insight를 실제 `filter_items` 기본값(검증 켜짐)으로 돌려도 네트워크 호출 없이 저장·상태 기록이 정상이다."""

    def test_insight_run_saves_items_with_unverified_urls(self):
        url = "https://a.com/public-looking"
        internal = "http://10.0.0.1/internal-looking"
        trend = {"range_label": "r",
                 "domestic": [{"title": "가나다 라마바 사아자 국내", "summary": "s", "source": "m",
                               "source_url": url, "date": "2026-09-23"},
                              {"title": "전혀 다른 제목 두번째 기사", "summary": "s", "source": "m",
                               "source_url": internal, "date": "2026-09-23"}],
                 "global": []}
        with tempfile.TemporaryDirectory() as t:
            base = Path(t)
            (base / "data").mkdir()
            (base / "data" / "insight_index.json").write_text(json.dumps(
                {"generated_on": "x", "default": "2026-09-W2", "weeks": []}), encoding="utf-8")
            with contextlib.ExitStack() as st:
                st.enter_context(mock.patch.object(run_insight, "DATA_DIR", base / "data"))
                st.enter_context(mock.patch.object(run_insight, "BASE_DIR", base))
                st.enter_context(mock.patch.object(run_lifestyle, "INDEX_PATH", base / "data" / "insight_index.json"))
                st.enter_context(mock.patch.object(run_insight, "get_last_completed_week_period", lambda: PERIOD))
                st.enter_context(mock.patch.object(run_insight, "prepare_backend", lambda log=print: (object(), None)))
                st.enter_context(mock.patch.object(run_insight, "collect_insight",
                                                   lambda p, fails, *, backend: {"trend": trend}))
                net = st.enter_context(NetworkTripwire())
                with contextlib.redirect_stdout(io.StringIO()):
                    code = run_insight.main()
            self.assertEqual(code, 0)
            self.assertEqual(net.calls, [])
            saved = json.loads((base / "data" / "2026-09-W3_trend.json").read_text(encoding="utf-8"))
            self.assertEqual([i["source_url"] for i in saved["domestic"]], [url, ""])  # 부적합 링크만 비우고 기사는 보존
            self.assertEqual(len(saved["domestic"]), 2)
            self.assertTrue(list((base / "ops" / "status").glob("*.json")))


class NoNetworkLibrariesInProductionCode(unittest.TestCase):
    """운영 코드(`tests`·가상환경 제외)가 네트워크 라이브러리를 임포트하거나 `urlopen` 등을 호출하지 않는다.

    네트워크 라이브러리를 임포트할 수 있는 운영 모듈은 `safe_fetch.py` 하나뿐이다(아래 허용 목록). 다른 모듈을 추가하려면 이 목록을
    승인과 함께 바꿔야 한다.
    """

    NETWORK_MODULES = ("socket", "ssl", "http.client", "http.server", "urllib.request", "urllib3", "requests",
                       "httpx", "aiohttp", "ftplib", "smtplib", "telnetlib", "xmlrpc.client", "websockets", "subprocess")
    NETWORK_CALLS = ("urlopen", "urlretrieve", "create_connection", "getaddrinfo", "gethostbyname", "HTTPConnection",
                     "HTTPSConnection", "build_opener", "install_opener", "Popen", "popen")
    ALLOWED = {"safe_fetch.py": "SafeFetcher: 검증한 IP에 고정하는 HTTPS 조회기(P5-4)"}
    EXCLUDED_DIRS = frozenset({"tests", ".venv", "venv", "node_modules", ".git", "__pycache__", "site-packages"})

    def production_files(self):
        out = []
        for dirpath, dirnames, filenames in os.walk(ROOT):
            dirnames[:] = sorted(d for d in dirnames if d not in self.EXCLUDED_DIRS)
            out += [Path(dirpath) / f for f in sorted(filenames) if f.endswith(".py")]
        return out

    def findings(self, source):
        found = []
        for n in ast.walk(ast.parse(source)):
            if isinstance(n, ast.Import):
                names = [a.name for a in n.names]
            elif isinstance(n, ast.ImportFrom):
                names = [n.module or ""] + [f"{n.module}.{a.name}" for a in n.names if n.module]
            else:
                names = []
            for name in names:
                if any(name == m or name.startswith(m + ".") for m in self.NETWORK_MODULES):
                    found.append(f"import {name}")
            if isinstance(n, ast.Call):
                f = n.func
                last = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")
                if last in self.NETWORK_CALLS:
                    found.append(f"call {last}")
        return found

    def test_no_production_module_uses_network_libraries(self):
        problems = {}
        for p in self.production_files():
            rel = p.relative_to(ROOT).as_posix()
            if rel in self.ALLOWED:
                continue
            f = self.findings(p.read_text(encoding="utf-8-sig"))
            if f:
                problems[rel] = f
        self.assertEqual(problems, {})

    def test_detector_flags_the_old_implementation(self):
        old = (
            "from urllib.request import Request, urlopen\n"
            "def f(u):\n    return urlopen(Request(u, method='HEAD'))\n"
        )
        self.assertTrue(self.findings(old))
        for src in ("import socket\n", "import requests\n", "from http.client import HTTPSConnection\n",
                    "import urllib.request\n", "def f(h):\n    return socket.create_connection((h, 80))\n",
                    "import subprocess\n", "def f(u):\n    return os.popen('curl ' + u)\n"):
            with self.subTest(src=src):
                self.assertTrue(self.findings(src))
        for src in ("from urllib.parse import urlsplit\n", "import urllib.error\n", "import json\n"):
            with self.subTest(clean=src):
                self.assertEqual(self.findings(src), [])

    def parsed(self, rel):
        return ast.parse((ROOT / rel).read_text(encoding="utf-8-sig"))

    def test_only_safe_fetch_is_allowed_and_it_imports_exactly_the_expected_modules(self):
        self.assertEqual(set(self.ALLOWED), {"safe_fetch.py"})
        imports = {f[len("import "):] for f in self.findings((ROOT / "safe_fetch.py").read_text(encoding="utf-8"))
                   if f.startswith("import ")}
        self.assertEqual({i.split(".")[0] for i in imports}, {"socket", "ssl", "http"})
        self.assertTrue(imports <= {"socket", "ssl", "http.client"})

    def test_network_primitives_are_confined_to_the_system_components(self):
        tree = self.parsed("safe_fetch.py")
        primitives = {"create_connection", "getaddrinfo", "create_default_context", "wrap_socket", "SOCK_STREAM"}
        outside = []

        def visit(node, scope):
            for child in ast.iter_child_nodes(node):
                inner = scope + [child.name] if isinstance(child, (ast.ClassDef, ast.FunctionDef)) else scope
                if isinstance(child, ast.Attribute) and child.attr in primitives and not (
                        inner and inner[0] in ("SystemResolver", "PinnedHttpsTransport")):
                    outside.append((child.attr, ".".join(scope)))
                visit(child, inner)

        visit(tree, [])
        self.assertEqual(outside, [])

    def test_no_other_production_module_imports_or_builds_the_real_components(self):
        for p in self.production_files():
            rel = p.relative_to(ROOT).as_posix()
            if rel == "safe_fetch.py":
                continue
            used = set()
            for n in ast.walk(ast.parse(p.read_text(encoding="utf-8-sig"))):
                if isinstance(n, ast.Import):
                    used |= {a.name.split(".")[0] for a in n.names}
                elif isinstance(n, ast.ImportFrom):
                    used.add((n.module or "").split(".")[0])
                    used |= {a.name for a in n.names}
                elif isinstance(n, ast.Name):
                    used.add(n.id)
                elif isinstance(n, ast.Attribute):
                    used.add(n.attr)
            for needle in ("SystemResolver", "PinnedHttpsTransport"):
                self.assertNotIn(needle, used, f"{rel} references {needle}")
            if rel not in ("source_runner.py", "run_sources.py"):  # 수집 경로(P5-5)만 SafeFetcher를 참조할 수 있다
                for needle in ("safe_fetch", "SafeFetcher"):
                    self.assertNotIn(needle, used, f"{rel} references {needle}")

    def test_status_provider_is_only_implemented_by_safe_fetch(self):
        owners = set()
        for p in self.production_files():
            rel = p.relative_to(ROOT).as_posix()
            for n in ast.walk(ast.parse(p.read_text(encoding="utf-8-sig"))):
                if isinstance(n, ast.ClassDef) and any(
                        (isinstance(b, ast.Name) and b.id == "StatusProvider")
                        or (isinstance(b, ast.Attribute) and b.attr == "StatusProvider") for b in n.bases):
                    owners.add(rel)
        self.assertEqual(owners, {"safe_fetch.py"})

    def test_arbitrary_callables_are_not_accepted_as_status_providers(self):
        calls = []
        with NetworkTripwire() as net:
            for fn in (lambda u: calls.append(u) or 200, cq._http_status.__class__, print, calls.append):
                self.assertEqual(cq.check_url("https://a.com/x", fn), ("unverified", "UrlCheckDisabled"))
            self.assertEqual(net.calls, [])
        self.assertEqual(calls, [])
        stub = StubStatus(lambda u: 200)
        self.assertEqual(cq.check_url("https://a.com/x", stub), ("ok", "http_200"))
        self.assertEqual(stub.calls, ["https://a.com/x"])


if __name__ == "__main__":
    unittest.main()
