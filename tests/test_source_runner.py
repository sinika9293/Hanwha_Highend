"""출처 수집 경로(P5-5): Registry + SafeFetcher 연결, 기본 비활성화, 대상별 기본 차단.

실제 수집·네트워크는 없다. DNS·HTTP는 `tests.test_safe_fetch`의 가짜 resolver/transport로만 실행하고, 켜진 상태는
`COLLECTION_ENABLED` 상수를 mock으로 바꿔서만 만든다(운영 코드에는 환경변수·인자로 켜는 경로가 없다).
"""

import ast
import contextlib
import io
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

import run_sources
import safe_fetch as sf
import source_registry
import source_runner as sr
from source_runner import RunReport, Target
from tests.test_safe_fetch import (HOST, OFF, OTHER, FetchCase, FakeResolver, FakeTransport, html, redirect,
                                   registry_two_sources, robots)

ROOT = Path(__file__).resolve().parent.parent
URL = f"https://{HOST}/a"


class Untouchable:
    """속성에 접근하면 실패하는 fetcher 대역: 꺼진 상태·사전 차단 경로에서 건드리면 안 된다."""

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        raise AssertionError(f"fetcher touched: {name}")


def enabled():
    return mock.patch.object(sr, "COLLECTION_ENABLED", True)


class TestDisabledByDefault(FetchCase):
    def test_the_switch_is_a_code_constant_that_is_false(self):
        self.assertIs(sr.COLLECTION_ENABLED, False)
        tree = ast.parse((ROOT / "source_runner.py").read_text(encoding="utf-8"))
        assigns = [n for n in tree.body if isinstance(n, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "COLLECTION_ENABLED" for t in n.targets)]
        self.assertEqual(len(assigns), 1)
        self.assertIsInstance(assigns[0].value, ast.Constant)
        self.assertIs(assigns[0].value.value, False)

    def test_no_production_code_changes_the_switch(self):
        for p in sorted(ROOT.glob("*.py")) + sorted((ROOT / "backends").glob("*.py")):
            tree = ast.parse(p.read_text(encoding="utf-8-sig"))
            for n in ast.walk(tree):
                targets = []
                if isinstance(n, ast.Assign):
                    targets = n.targets
                elif isinstance(n, (ast.AugAssign, ast.AnnAssign)):
                    targets = [n.target]
                for t in targets:
                    name = t.id if isinstance(t, ast.Name) else getattr(t, "attr", "")
                    if name == "COLLECTION_ENABLED":
                        self.assertEqual(p.name, "source_runner.py", f"{p.name}:{n.lineno}")

    def test_disabled_runner_touches_nothing(self):
        self.use_registry()
        with mock.patch.object(sr, "decide_source", side_effect=AssertionError("registry read")), \
                mock.patch.object(sr, "decide_url", side_effect=AssertionError("registry read")):
            for targets in ([Target("news_a", URL)], [], None, "x", [object()] * 100):
                report = sr.run_collection(targets, fetcher=Untouchable())
                self.assertEqual(report, RunReport(False, "collection_disabled"))
            self.assertEqual(sr.run_collection([Target("news_a", URL)], fetcher=None), RunReport(False, "collection_disabled"))

    def test_environment_and_registry_content_cannot_enable_collection(self):
        self.use_registry()  # 활성 출처가 있는 Registry를 써도 켜지지 않는다
        env = {"COLLECTION_ENABLED": "1", "SOURCE_COLLECTION": "true", "ENABLE_SOURCES": "1", "AI_POLICY": "allowed",
               "SOURCES_ENABLED": "news_a", "RUN_SOURCES": "1"}
        with mock.patch.dict(os.environ, env), mock.patch.object(sys, "argv", ["run_sources.py", "--enable", "--force"]):
            self.assertEqual(sr.run_collection([Target("news_a", URL)], fetcher=Untouchable()).code, "collection_disabled")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(run_sources.main(), 0)
            self.assertIn("STATUS=SKIPPED", out.getvalue())

    def test_entry_point_reports_skipped_without_reading_registry_or_building_fetchers(self):
        out = io.StringIO()
        with mock.patch.object(source_registry, "load_registry", side_effect=AssertionError("registry read")), \
                mock.patch.object(sf.SafeFetcher, "system", side_effect=AssertionError("fetcher built")), \
                contextlib.redirect_stdout(out):
            code = run_sources.main()
        self.assertEqual(code, 0)
        self.assertEqual(out.getvalue().splitlines()[:3], ["STATUS=SKIPPED", "DATA_CHANGED=false", "EXIT_CODE=0"])
        self.assertIn("disabled", out.getvalue())

    def test_enabled_without_targets_still_requests_nothing(self):
        out = io.StringIO()
        with enabled(), mock.patch.object(sf.SafeFetcher, "system", side_effect=AssertionError("fetcher built")), \
                contextlib.redirect_stdout(out):
            self.assertEqual(run_sources.main(), 0)
        self.assertIn("STATUS=SKIPPED", out.getvalue())
        self.assertIn("no collection targets", out.getvalue())
        self.assertEqual(run_sources.discover_targets(), ())

    def test_enabled_with_the_shipped_empty_registry_blocks_every_target_before_any_request(self):
        resolver, transport = FakeResolver({HOST: ["93.184.216.34"]}), FakeTransport()
        fetcher = sf.SafeFetcher(resolver=resolver, transport=transport)
        with enabled():
            report = sr.run_collection([Target("news_a", URL), Target("news_b", f"https://{OTHER}/x")], fetcher=fetcher)
        self.assertEqual((report.enabled, report.code), (True, "blocked"))
        self.assertEqual([r.code for r in report.results], ["source_unregistered", "source_unregistered"])
        self.assertEqual((resolver.calls, transport.requests), ([], []))
        self.assertEqual(source_registry.load_registry().sources, ())

    def test_enabled_entry_point_with_discovered_targets_blocks_with_the_empty_registry(self):
        out = io.StringIO()
        made = []

        def fake_system(policy=None):
            made.append(1)
            return sf.SafeFetcher(resolver=FakeResolver(), transport=FakeTransport())

        with enabled(), mock.patch.object(run_sources, "discover_targets", lambda: (Target("news_a", URL),)), \
                mock.patch.object(sf.SafeFetcher, "system", staticmethod(fake_system)), contextlib.redirect_stdout(out):
            code = run_sources.main()
        self.assertEqual(code, 1)
        self.assertEqual(made, [1])
        self.assertEqual(out.getvalue().splitlines()[:3], ["STATUS=BLOCKED", "DATA_CHANGED=false", "EXIT_CODE=1"])


class TestEnabledRunner(FetchCase):
    def setUp(self):
        super().setUp()
        patcher = enabled()
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_targets(self, targets, routes=None, dns=None, **kwargs):
        fetcher = self.make(routes or {(HOST, "/a"): html(b"hello")}, dns=dns)
        return sr.run_collection(targets, fetcher=fetcher, **kwargs)

    def test_an_approved_source_is_fetched_through_safe_fetcher(self):
        report = self.run_targets([Target("news_a", URL)])
        self.assertEqual((report.enabled, report.code), (True, "ok"))
        r = report.results[0]
        self.assertEqual((r.ok, r.code, r.status, r.content_type, r.requests_made), (True, "ok", 200, "text/html", 2))
        self.assertEqual([x.method for x in self.page_requests()], ["HEAD"])
        report = self.run_targets([Target("news_a", URL)], method="GET")
        self.assertEqual((report.results[0].content_type, report.results[0].body_bytes), ("text/html", 5))
        self.assertEqual([x.method for x in self.page_requests()], ["GET"])
        self.assertEqual({req.host for req in self.transport.requests}, {HOST})
        self.assertEqual({req.ip for req in self.transport.requests}, {"93.184.216.34"})

    def test_empty_target_list_is_ok_and_makes_no_request(self):
        self.assertEqual(self.run_targets([]), RunReport(True, "ok"))
        self.assertEqual(self.transport.requests, [])

    def test_unapproved_sources_are_blocked_before_any_request(self):
        cases = {
            "unregistered id": (Target("news_x", URL), "source_unregistered"),
            "invalid id": (Target("News-X", URL), "source_invalid"),
            "empty id": (Target("", URL), "source_invalid"),
            "disabled source": (Target("news_off", f"https://{OFF}/a"), "source_disabled"),
            "url of an unregistered host": (Target("news_a", "https://unknown.example.org/a"), "source_unregistered"),
            "url of another registered source": (Target("news_a", f"https://{OTHER}/a"), "source_mismatch"),
            "url of a disabled source": (Target("news_a", f"https://{OFF}/a"), "source_disabled"),
            "plain http": (Target("news_a", f"http://{HOST}/a"), "url_invalid"),
            "query string": (Target("news_a", f"https://{HOST}/a?x=1"), "url_invalid"),
            "ip literal": (Target("news_a", "https://127.0.0.1/a"), "url_invalid"),
            "metadata ip": (Target("news_a", "https://169.254.169.254/latest"), "url_invalid"),
            "userinfo": (Target("news_a", f"https://u:p@{HOST}/a"), "url_invalid"),
            "other port": (Target("news_a", f"https://{HOST}:8443/a"), "url_invalid"),
            "subdomain": (Target("news_a", f"https://www.{HOST}/a"), "source_unregistered"),
        }
        for label, (target, code) in cases.items():
            with self.subTest(label):
                report = self.run_targets([target])
                self.assertEqual(report.code, "blocked")
                self.assertEqual(report.results[0].code, code)
                self.assertFalse(report.results[0].ok)
                self.assertEqual((self.resolver.calls, self.transport.requests), ([], []))

    def test_the_requested_use_is_enforced_by_the_fetcher_too(self):
        from tests.test_source_registry import reg, src
        # 이 출처는 "title"만 허용한다(링크 이용은 불가): 러너가 use를 SafeFetcher에 그대로 전달해야 요청이 나간다.
        self.use_registry(reg(src(permitted_use=["title"])), name="title_only.json")
        fetcher = sf.SafeFetcher(resolver=FakeResolver({HOST: ["93.184.216.34"]}), transport=FakeTransport({(HOST, "/a"): html()}),
                                 policy=sf.FetchPolicy(min_interval=0.0))
        ok = sr.run_collection([Target("news_a", URL)], fetcher=fetcher, use="title")
        self.assertEqual((ok.code, ok.results[0].code), ("ok", "ok"))
        blocked = sr.run_collection([Target("news_a", URL)], fetcher=fetcher, use="link")
        self.assertEqual(blocked.results[0].code, "use_not_permitted")

    def test_unpermitted_use_is_blocked(self):
        for use in ("full_text", "excerpt"):
            with self.subTest(use=use):
                report = self.run_targets([Target("news_a", URL)], use=use)
                self.assertEqual(report.results[0].code, "use_not_permitted")
                self.assertEqual(self.transport.requests, [])
        self.assertEqual(self.run_targets([Target("news_a", URL)], use="video").code, "invalid_input")
        self.assertEqual(self.run_targets([Target("news_a", URL)], use=None).code, "invalid_input")
        self.assertEqual(self.transport.requests, [])

    def test_license_unverified_sources_are_never_fetched(self):
        # 라이선스 미승인 출처는 Registry가 활성화를 거부하므로 비활성으로만 존재할 수 있고, 항상 차단된다.
        from tests.test_source_registry import disabled_pending, reg, src
        self.use_registry(reg(src(), disabled_pending(id="news_p", domains=["p.example.com"])), name="lic.json")
        fetcher = sf.SafeFetcher(resolver=FakeResolver({"p.example.com": ["93.184.216.34"]}), transport=FakeTransport(),
                                 policy=sf.FetchPolicy(min_interval=0.0))
        report = sr.run_collection([Target("news_p", "https://p.example.com/a")], fetcher=fetcher)
        self.assertEqual(report.results[0].code, "source_disabled")
        self.assertEqual((fetcher._resolver.calls, fetcher._transport.requests), ([], []))

    def test_one_blocked_target_does_not_stop_the_others(self):
        report = self.run_targets([Target("news_x", URL), Target("news_a", URL), Target("news_a", f"https://{OTHER}/a"),
                                   Target("news_b", f"https://{OTHER}/b")],
                                  routes={(HOST, "/a"): html(), (OTHER, "/b"): html()})
        self.assertEqual(report.code, "blocked")
        self.assertEqual([r.code for r in report.results], ["source_unregistered", "ok", "source_mismatch", "ok"])
        self.assertEqual({req.host for req in self.page_requests()}, {HOST, OTHER})

    def test_safe_fetcher_defenses_apply_to_every_target(self):
        cases = {
            "robots disallow": ({(HOST, "/robots.txt"): robots("User-agent: *\nDisallow: /\n"), (HOST, "/a"): html()}, None,
                                "robots_disallowed"),
            "robots unavailable": ({(HOST, "/robots.txt"): sf.RawResponse(503, (), b""), (HOST, "/a"): html()}, None,
                                   "robots_unavailable"),
            "dns private": ({(HOST, "/a"): html()}, {HOST: ["10.0.0.1"]}, "robots_unavailable"),
            "redirect to unregistered": ({(HOST, "/a"): redirect("https://evil.example.org/x")}, None, "source_unregistered"),
            "redirect to private dns": ({(HOST, "/a"): redirect(f"https://{OTHER}/x"), (OTHER, "/x"): html()},
                                        {OTHER: ["127.0.0.1"]}, "robots_unavailable"),
            "content type": ({(HOST, "/a"): html(ctype="application/octet-stream")}, None, "content_type_not_allowed"),
        }
        for label, (routes, dns, code) in cases.items():
            with self.subTest(label):
                report = self.run_targets([Target("news_a", URL)], routes=routes, dns=dns, method="GET")
                self.assertEqual((report.code, report.results[0].code), ("blocked", code))

    def test_invalid_inputs_and_fetchers_are_rejected_without_requests(self):
        fetcher = self.make({(HOST, "/a"): html()})
        self.assertEqual(sr.run_collection([Target("news_a", URL)], fetcher=None).code, "fetcher_invalid")
        self.assertEqual(sr.run_collection([Target("news_a", URL)], fetcher=object()).code, "fetcher_invalid")

        class Duck:
            def fetch(self, *a, **k):
                raise AssertionError("duck-typed fetcher used")

        self.assertEqual(sr.run_collection([Target("news_a", URL)], fetcher=Duck()).code, "fetcher_invalid")
        for method in ("POST", "get", None, "", "PUT"):
            self.assertEqual(sr.run_collection([Target("news_a", URL)], fetcher=fetcher, method=method).code, "invalid_input")
        for targets in (None, "x", 5, {"a": 1}, {Target("news_a", URL)}):
            self.assertEqual(sr.run_collection(targets, fetcher=fetcher).code, "invalid_input")
        self.assertEqual(sr.run_collection([Target("news_a", URL)] * (sr.MAX_TARGETS + 1), fetcher=fetcher).code, "too_many_targets")
        self.assertEqual(self.transport.requests, [])

    def test_hostile_target_values_never_raise_and_are_not_echoed_unbounded(self):
        fetcher = self.make({(HOST, "/a"): html()})
        hostile = [None, 5, "news_a", ("news_a", URL), {"source_id": "news_a"}, Target(None, URL), Target("news_a", None),
                   Target(5, 5), Target("x" * 10000, "y" * 10000), Target(b"news_a", URL), Target("news_a", ["x"])]
        report = sr.run_collection(hostile, fetcher=fetcher)
        self.assertEqual(report.code, "blocked")
        self.assertEqual(len(report.results), len(hostile))
        self.assertTrue(all(not r.ok for r in report.results))
        # Target이 아닌 값은 속성 접근 오류가 아니라 입력 오류로 분류된다.
        self.assertEqual([r.code for r in report.results[:5]], ["invalid_input"] * 5)
        self.assertEqual([r.code for r in report.results[5:7]], ["source_invalid", "url_invalid"])
        for r in report.results:
            self.assertLessEqual(len(r.source_id), 80)
            self.assertLessEqual(len(r.url), 300)
        self.assertEqual(self.transport.requests, [])

    def test_unexpected_fetch_errors_become_internal_error(self):
        fetcher = self.make({(HOST, "/a"): html()})
        with mock.patch.object(sf.SafeFetcher, "fetch", side_effect=RuntimeError("secret-" + "x" * 30)):
            report = sr.run_collection([Target("news_a", URL)], fetcher=fetcher)
        self.assertEqual(report.results[0].code, "internal_error")
        self.assertNotIn("secret", repr(report))

    def test_results_are_immutable(self):
        report = self.run_targets([Target("news_a", URL)])
        with self.assertRaises(Exception):
            report.code = "x"
        with self.assertRaises(Exception):
            report.results[0].ok = False


class TestWiringIsStatic(unittest.TestCase):
    def test_entry_point_script_runs_as_a_subprocess_and_skips(self):
        env = dict(os.environ, COLLECTION_ENABLED="1", ENABLE_SOURCES="1")
        r = subprocess.run([sys.executable, "-B", str(ROOT / "run_sources.py"), "--enable"], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", env=env, cwd=str(ROOT), timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.splitlines()[:3], ["STATUS=SKIPPED", "DATA_CHANGED=false", "EXIT_CODE=0"])

    def parse(self, name):
        return ast.parse((ROOT / name).read_text(encoding="utf-8-sig"))

    def test_runner_and_entry_point_do_not_write_files_read_env_or_use_the_network(self):
        for name in ("source_runner.py", "run_sources.py"):
            tree = self.parse(name)
            attrs = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
            names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
            for forbidden in ("environ", "getenv", "write_text", "write_bytes", "write", "unlink", "mkdir", "system_call",
                              "urlopen", "create_connection", "getaddrinfo", "Popen"):
                self.assertNotIn(forbidden, attrs, name)
            for forbidden in ("open", "eval", "exec", "__import__", "getattr", "setattr", "socket", "ssl"):
                self.assertNotIn(forbidden, names, name)
            mods = set()
            for n in ast.walk(tree):
                if isinstance(n, ast.Import):
                    mods |= {a.name.split(".")[0] for a in n.names}
                elif isinstance(n, ast.ImportFrom):
                    mods.add((n.module or "").split(".")[0])
            self.assertFalse(mods & {"socket", "ssl", "http", "urllib", "requests", "subprocess", "os", "anthropic",
                                     "backends", "ai_policy"}, name)

    def test_the_real_system_components_are_only_built_by_the_entry_point_after_the_enabled_check(self):
        for name in sorted(p.name for p in ROOT.glob("*.py")):
            tree = self.parse(name)
            calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                     and n.func.attr == "system" and isinstance(n.func.value, ast.Name) and n.func.value.id == "SafeFetcher"]
            if name == "run_sources.py":
                self.assertEqual(len(calls), 1)
                main = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "main")
                check = next(n for n in ast.walk(main) if isinstance(n, ast.If) and "COLLECTION_ENABLED" in ast.dump(n.test))
                self.assertLess(check.lineno, calls[0].lineno)
                self.assertTrue(any(isinstance(s, ast.Return) for s in check.body))  # 꺼져 있으면 바로 반환한다
                skip = next(n for n in ast.walk(main) if isinstance(n, ast.If) and isinstance(n.test, ast.UnaryOp))
                self.assertLess(skip.lineno, calls[0].lineno)  # 대상이 없으면 구성요소를 만들기 전에 반환한다
            elif name != "safe_fetch.py":
                self.assertEqual(calls, [], name)

    def test_the_runner_only_accepts_the_real_safe_fetcher_type(self):
        tree = self.parse("source_runner.py")
        checks = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                  and n.func.id == "isinstance" and len(n.args) == 2 and isinstance(n.args[1], ast.Name)
                  and n.args[1].id == "SafeFetcher"]
        self.assertEqual(len(checks), 1)

    def test_runner_checks_registry_before_it_touches_the_fetcher(self):
        tree = self.parse("source_runner.py")
        one = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "_run_one")
        order = [name for _, name in sorted((c.lineno, c.func.id if isinstance(c.func, ast.Name) else c.func.attr)
                                            for c in ast.walk(one) if isinstance(c, ast.Call)
                                            and (isinstance(c.func, ast.Name) and c.func.id in ("decide_source", "decide_url")
                                                 or isinstance(c.func, ast.Attribute) and c.func.attr == "fetch"))]
        self.assertEqual(order, ["decide_source", "decide_url", "fetch"])

    def test_the_runner_sources_are_registered_with_the_governance_file(self):
        owners = (ROOT / ".github" / "CODEOWNERS").read_text(encoding="utf-8")
        for name in ("source_registry.py", "safe_fetch.py", "source_runner.py", "run_sources.py", "ai_policy.py"):
            self.assertIn(f"/{name}", owners)


if __name__ == "__main__":
    unittest.main()
