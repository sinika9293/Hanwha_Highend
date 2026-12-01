"""AI 백엔드 레지스트리·어댑터·마스킹·미사용(none) 실행 정책 테스트.

외부 API 호출은 없다: 어댑터는 가짜 클라이언트·가짜 상수만 사용한다.
anthropic / python-dotenv 가 설치되지 않은 환경에서도 통과해야 한다.
"""

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import backends
import backends.anthropic_backend as anthropic_backend
import run_insight
import run_lifestyle
from ai_policy import AiCallBlocked, Decision
from backends import (
    AnthropicBackend,
    BackendCallError,
    BackendDisabled,
    BackendError,
    BackendUnavailable,
    NullBackend,
    UnknownBackend,
    get_backend,
    mask_secrets,
    prepare_backend,
    resolve_backend_name,
)

FAKE_KEY = "sk-ant-" + "api03-ABCDEFGHIJKLMNOP1234567890"  # 합성 값 (실제 키 아님)
CONSTS = SimpleNamespace(
    MODEL_RESEARCH="m-research", MODEL_STRUCTURE="m-structure",
    RESEARCH_SYSTEM_PROMPT="rs", STRUCTURE_SYSTEM_PROMPT="ss", MAX_SEARCHES_PER_SECTION=7,
)
TOOL = {"name": "submit_x", "description": "d", "input_schema": {"type": "object", "properties": {}}}


class FakeClient:
    def __init__(self, content=None, error=None):
        self.calls = []
        self._content = content or []
        self._error = error
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        if self._error:
            raise self._error
        return SimpleNamespace(content=self._content)


def text(t):
    return SimpleNamespace(type="text", text=t)


def tool_use(name, data):
    return SimpleNamespace(type="tool_use", name=name, input=data)


def adapter(client, environ=None):
    return AnthropicBackend(client_factory=lambda: client, environ=environ or {"ANTHROPIC_API_KEY": "x"}, constants=CONSTS)


def allow_policy_for_test(testcase):
    """테스트 전용: 정책 판정 함수를 '허용'으로 대체한다(운영 코드에는 우회 인자·스위치가 없다).

    schema v1에는 허용 경로가 없으므로, 어댑터의 요청 구성·오류 변환 로직을 가짜 클라이언트로
    검증하려면 모듈 속성(`check_ai_call`)을 mock으로 바꿔야 한다. 외부 호출은 여전히 없다.
    """
    allowed = Decision(True, "ok")
    for target in (anthropic_backend, backends):
        p = mock.patch.object(target, "check_ai_call", return_value=allowed)
        p.start()
        testcase.addCleanup(p.stop)


class RecordingEnv(dict):
    """읽기(get/[]/in)를 기록하는 환경 대역. 차단 전에 키를 읽었는지 확인한다."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.reads = []

    def get(self, key, default=None):
        self.reads.append(key)
        return super().get(key, default)

    def __getitem__(self, key):
        self.reads.append(key)
        return super().__getitem__(key)

    def __contains__(self, key):
        self.reads.append(key)
        return super().__contains__(key)


class Tripwire:
    """접근하면 실패하는 모듈 대역(SDK/collect 임포트·사용 감시)."""

    def __getattr__(self, name):
        if name.startswith("__"):  # inspect/unittest가 모듈 속성을 훑어도 안전하게 한다
            raise AttributeError(name)
        raise AssertionError(f"tripwire touched: {name}")


class NullBackendTests(unittest.TestCase):
    def test_disabled_calls_raise_and_not_available(self):
        b = NullBackend()
        self.assertEqual(b.name, "none")
        self.assertFalse(b.available()[0])
        with self.assertRaises(BackendDisabled):
            b.research("p")
        with self.assertRaises(BackendDisabled):
            b.structure("p", TOOL)


class RegistryTests(unittest.TestCase):
    def test_default_name_is_none(self):
        self.assertEqual(resolve_backend_name({}), "none")
        self.assertEqual(resolve_backend_name({"AI_BACKEND": "  "}), "none")
        self.assertEqual(resolve_backend_name({"AI_BACKEND": " Anthropic "}), "anthropic")

    def test_known_backends(self):
        self.assertIsInstance(get_backend("none"), NullBackend)
        self.assertEqual(sorted(backends.BACKENDS), ["anthropic", "none"])

    def test_known_backends_when_policy_is_mocked_allowed(self):
        allow_policy_for_test(self)
        self.assertIsInstance(get_backend("anthropic"), AnthropicBackend)
        self.assertIsInstance(get_backend(" Anthropic "), AnthropicBackend)

    def test_unknown_backend_name_raises_when_policy_is_mocked_allowed(self):
        allow_policy_for_test(self)
        with self.assertRaises(UnknownBackend) as cm:
            get_backend("bogus")
        self.assertIn("bogus", str(cm.exception))


class AnthropicAdapterTests(unittest.TestCase):
    def setUp(self):
        allow_policy_for_test(self)

    def test_research_builds_request_and_joins_text(self):
        client = FakeClient([text("a"), SimpleNamespace(type="other"), text("b")])
        memo = adapter(client).research("user prompt")
        self.assertEqual(memo, "a\n\nb")
        call = client.calls[0]
        self.assertEqual(call["model"], "m-research")
        self.assertEqual(call["system"], "rs")
        self.assertEqual(call["tools"][0]["type"], "web_search_20250305")
        self.assertEqual(call["tools"][0]["max_uses"], 7)
        self.assertEqual(call["messages"], [{"role": "user", "content": "user prompt"}])

    def test_research_max_searches_override(self):
        client = FakeClient([text("a")])
        adapter(client).research("p", max_searches=3)
        self.assertEqual(client.calls[0]["tools"][0]["max_uses"], 3)

    def test_structure_returns_tool_input_and_forces_tool(self):
        client = FakeClient([text("ignored"), tool_use("submit_x", {"k": 1})])
        self.assertEqual(adapter(client).structure("u", TOOL), {"k": 1})
        call = client.calls[0]
        self.assertEqual(call["model"], "m-structure")
        self.assertEqual(call["tool_choice"], {"type": "tool", "name": "submit_x"})

    def test_structure_without_tool_call_raises(self):
        with self.assertRaises(BackendCallError):
            adapter(FakeClient([text("no tool")])).structure("u", TOOL)

    def test_sdk_error_is_wrapped_and_masked(self):
        err = RuntimeError(f"401 invalid x-api-key: {FAKE_KEY}")
        with self.assertRaises(BackendCallError) as cm:
            adapter(FakeClient(error=err), environ={"ANTHROPIC_API_KEY": FAKE_KEY}).research("p")
        self.assertNotIn(FAKE_KEY, str(cm.exception))
        self.assertIn("RuntimeError", str(cm.exception))

    def test_available_requires_key(self):
        ok, reason = AnthropicBackend(client_factory=object, environ={}).available()
        self.assertFalse(ok)
        self.assertIn("ANTHROPIC_API_KEY", reason)
        self.assertTrue(AnthropicBackend(client_factory=object, environ={"ANTHROPIC_API_KEY": "x"}).available()[0])

    def test_unavailable_without_key_raises_before_any_client(self):
        b = AnthropicBackend(client_factory=lambda: self.fail("client must not be built"), environ={}, constants=CONSTS)
        with self.assertRaises(BackendUnavailable):
            b.research("p")


class MaskTests(unittest.TestCase):
    def test_masks_tokens_keys_and_paths(self):
        samples = [
            FAKE_KEY,
            "ghp_" + "a" * 36,
            "github" + "_pat_" + "B" * 30,
            "Authorization: Bearer abcdef0123456789",
            "password=hunter2hunter2",
            'api_key = "zzzz-1234-5678"',
            "ey" + "JhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcdefghij",
            "open C:" + "\\Users\\SomeName\\proj\\file.py failed",
            "cannot read /ho" + "me/someone/app/x",
        ]
        for s in samples:
            out = mask_secrets(s, {})
            for needle in (FAKE_KEY, "abcdef0123456789", "hunter2hunter2", "zzzz-1234-5678",
                           "SomeName", "someone", "a" * 36, "B" * 30):
                self.assertNotIn(needle, out, s)

    def test_masks_assignment_variants(self):
        # (입력, 출력에 남으면 안 되는 값)
        cases = [
            ("ANTHROPIC_API_KEY=abcd1234efgh5678", "abcd1234efgh5678"),
            ("export ANTHROPIC_API_KEY=abcd1234efgh", "abcd1234efgh"),
            ("API_KEY=plainvalue99", "plainvalue99"),
            ("api-key: plainvalue99", "plainvalue99"),
            ("x-api-key = plainvalue99", "plainvalue99"),
            ('ACCESS_TOKEN: "tok_1234abcd"', "tok_1234abcd"),
            ("GITHUB_TOKEN=notapatternvalue1", "notapatternvalue1"),
            ("x-auth-token = qwerty123456", "qwerty123456"),
            ("client_secret=s3cr3tvalue", "s3cr3tvalue"),
            ("passwd=letmein99", "letmein99"),
            ("PASSWORD: Zx9!qwerty", "Zx9!qwerty"),
            ("session=abcdef123456", "abcdef123456"),
            ("session_id: 9f8e7d6c5b", "9f8e7d6c5b"),
            ('{"api_key": "json-secret-value"}', "json-secret-value"),
            ("{'token': 'single-quoted-val'}", "single-quoted-val"),
            ("GET /v1/x?api_key=urlsecret123&q=1", "urlsecret123"),
            ("DB_PASSWORD=hunter2hunter2 failed", "hunter2hunter2"),
        ]
        for text, needle in cases:
            with self.subTest(text=text):
                out = mask_secrets(text, {})
                self.assertNotIn(needle, out)
                self.assertIn("[MASKED]", out)

    def test_masks_whole_header_lines(self):
        cases = [
            ("Cookie: sid=abcdef123456; theme=dark-mode-x", ("abcdef123456", "dark-mode-x")),
            ("Set-Cookie: session=abcdef123456; Path=/; HttpOnly", ("abcdef123456",)),
            ("cookie: session=abcdef123456", ("abcdef123456",)),
            ("Authorization: Basic dXNlcjpwYXNzd29yZA==", ("dXNlcjpwYXNzd29yZA==",)),
            ("Authorization: Bearer abcdef0123456789", ("abcdef0123456789",)),
            ("Proxy-Authorization: Basic cHJveHk6c2VjcmV0", ("cHJveHk6c2VjcmV0",)),
        ]
        for text, needles in cases:
            with self.subTest(text=text):
                out = mask_secrets(text, {})
                for needle in needles:
                    self.assertNotIn(needle, out)

    def test_masking_is_idempotent(self):
        once = mask_secrets("ANTHROPIC_API_KEY=abcd1234efgh5678 Cookie: a=b", {})
        self.assertEqual(mask_secrets(once, {}), once)

    def test_normal_log_lines_are_preserved(self):
        for text in (
            "RuntimeError: api down",
            "FAILED trend: RuntimeError: boom",
            "BackendCallError: APIStatusError: HTTP 429 rate limit exceeded, retry in 30 seconds",
            "max_tokens: 8000",
            "tokens used: 1200",
            "session started",
            "ANTHROPIC_API_KEY is not set",
            "AI_BACKEND=anthropic: anthropic SDK is not installed (pip install -r requirements.txt)",
            "saved 2026-09-W3_trend.json (+1 domestic, +1 global)",
        ):
            with self.subTest(text=text):
                self.assertEqual(mask_secrets(text, {}), text)

    def test_masks_env_secret_value(self):
        out = mask_secrets("failed with key my-custom-secret-value", {"ANTHROPIC_API_KEY": "my-custom-secret-value"})
        self.assertNotIn("my-custom-secret-value", out)

    def test_plain_messages_unchanged(self):
        self.assertEqual(mask_secrets("RuntimeError: api down", {}), "RuntimeError: api down")


class PrepareBackendTests(unittest.TestCase):
    def _prepare(self, env):
        lines = []
        with mock.patch.dict(os.environ, env, clear=False), mock.patch.object(backends, "load_env", lambda: False):
            for k in ("AI_BACKEND", "ANTHROPIC_API_KEY"):
                if k not in env:
                    os.environ.pop(k, None)
            result = prepare_backend(lines.append)
        return result, "\n".join(lines)

    def test_unset_is_skipped_exit_0(self):
        (backend, code), out = self._prepare({})
        self.assertIsNone(backend)
        self.assertEqual(code, 0)
        self.assertIn("STATUS=SKIPPED", out)
        self.assertIn("DATA_CHANGED=false", out)
        self.assertIn("EXIT_CODE=0", out)

    def test_none_is_skipped(self):
        (backend, code), out = self._prepare({"AI_BACKEND": "none"})
        self.assertEqual((backend, code), (None, 0))

    def test_unknown_name_is_blocked_exit_1(self):
        # 정책이 먼저 판정한다: 등록되지 않은 이름도 레지스트리를 보기 전에 차단(fail-closed).
        (backend, code), out = self._prepare({"AI_BACKEND": "bogus"})
        self.assertEqual((backend, code), (None, 1))
        self.assertIn("STATUS=BLOCKED", out)
        self.assertIn("EXIT_CODE=1", out)
        self.assertIn("DATA_CHANGED=false", out)
        self.assertIn("(calls_blocked)", out)

    def test_unknown_name_is_error_exit_1_when_policy_is_mocked_allowed(self):
        allow_policy_for_test(self)
        (backend, code), out = self._prepare({"AI_BACKEND": "bogus"})
        self.assertEqual((backend, code), (None, 1))
        self.assertIn("STATUS=ERROR", out)
        self.assertIn("DATA_CHANGED=false", out)

    def test_anthropic_without_key_is_blocked_exit_1(self):
        (backend, code), out = self._prepare({"AI_BACKEND": "anthropic"})
        self.assertEqual((backend, code), (None, 1))
        self.assertIn("STATUS=BLOCKED", out)

    def test_anthropic_ready_returns_backend_when_policy_is_mocked_allowed(self):
        allow_policy_for_test(self)
        ready = lambda: AnthropicBackend(client_factory=object, environ={"ANTHROPIC_API_KEY": "x"})
        with mock.patch.dict(backends.BACKENDS, {"anthropic": ready}):
            (backend, code), _ = self._prepare({"AI_BACKEND": "anthropic"})
        self.assertIsInstance(backend, AnthropicBackend)
        self.assertIsNone(code)

    def test_anthropic_without_key_is_error_when_policy_is_mocked_allowed(self):
        allow_policy_for_test(self)
        (backend, code), out = self._prepare({"AI_BACKEND": "anthropic"})
        self.assertEqual((backend, code), (None, 1))
        self.assertIn("STATUS=ERROR", out)


SECRET_ENV = {"AI_BACKEND": "anthropic", "ANTHROPIC_API_KEY": FAKE_KEY}


class AnthropicGuardOrderTests(unittest.TestCase):
    """실제(=schema v1, 항상 차단) 정책 아래에서, 정책 확인이 SDK·키·클라이언트·collect보다 먼저인지 본다."""

    def setUp(self):
        self.env = RecordingEnv({"ANTHROPIC_API_KEY": FAKE_KEY})
        self.built = []

        def factory():
            self.built.append(1)
            raise AssertionError("client must not be built")

        self.factory = factory
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        # SDK·collect 임포트/사용, SDK 탐색(find_spec), collect 상수 로드는 모두 실패하는 감시 대상이다.
        self.stack.enter_context(mock.patch.dict(sys.modules, {"anthropic": Tripwire(), "collect": Tripwire()}))
        self.stack.enter_context(mock.patch("importlib.util.find_spec", side_effect=AssertionError("find_spec touched")))
        self.stack.enter_context(mock.patch.object(
            anthropic_backend, "_load_collect_constants", side_effect=AssertionError("collect import")))

    def backend(self, **kw):
        return AnthropicBackend(client_factory=kw.pop("client_factory", self.factory), environ=self.env, **kw)

    def assertUntouched(self):
        self.assertEqual(self.env.reads, [])
        self.assertEqual(self.built, [])

    def test_available_reports_policy_block_without_touching_sdk_or_key(self):
        ok, reason = self.backend().available()
        self.assertFalse(ok)
        self.assertIn("blocked by policy (calls_blocked)", reason)
        self.assertNotIn("SDK", reason)
        self.assertNotIn("ANTHROPIC_API_KEY", reason)
        self.assertUntouched()

    def test_available_without_factory_does_not_probe_sdk(self):
        ok, reason = AnthropicBackend(environ=self.env).available()  # find_spec 감시 중
        self.assertFalse(ok)
        self.assertIn("calls_blocked", reason)
        self.assertEqual(self.env.reads, [])

    def test_every_entry_point_raises_ai_call_blocked_first(self):
        b = self.backend()
        calls = {
            "_consts": lambda: b._consts(),
            "_get_client": lambda: b._get_client(),
            "_call": lambda: b._call(model="m"),
            "research": lambda: b.research("p"),
            "structure": lambda: b.structure("p", TOOL),
            "research(max_searches)": lambda: b.research("p", max_searches=3),
        }
        for name, fn in calls.items():
            with self.subTest(entry=name):
                with self.assertRaises(AiCallBlocked) as cm:
                    fn()
                self.assertEqual(cm.exception.code, "calls_blocked")
                self.assertNotIsInstance(cm.exception, (BackendError, BackendCallError, BackendUnavailable, OSError))
                self.assertNotIn("SECRET", repr(cm.exception))
                self.assertNotIn(FAKE_KEY, repr(cm.exception) + str(cm.exception))
                self.assertUntouched()

    def test_cached_client_and_constants_do_not_bypass_guard(self):
        client = FakeClient([text("a")])
        b = AnthropicBackend(client_factory=lambda: client, environ=self.env, constants=CONSTS)
        b._client = client  # 이미 만들어진 클라이언트가 있어도 매번 정책을 확인한다
        with self.assertRaises(AiCallBlocked):
            b.research("p")
        with self.assertRaises(AiCallBlocked):
            b.structure("p", TOOL)
        with self.assertRaises(AiCallBlocked):
            b._call(model="m")
        self.assertEqual(client.calls, [])
        self.assertEqual(self.env.reads, [])

    def test_sdk_missing_or_installed_makes_no_difference(self):
        for label, mods in (("missing", {"anthropic": None, "collect": None}),
                            ("installed", {"anthropic": Tripwire(), "collect": Tripwire()})):
            with self.subTest(sdk=label), mock.patch.dict(sys.modules, mods):
                b = AnthropicBackend(environ=self.env)
                for fn in (b._get_client, b._consts, lambda: b.research("p")):
                    with self.assertRaises(AiCallBlocked) as cm:
                        fn()
                    self.assertEqual(cm.exception.code, "calls_blocked")
                self.assertEqual(self.env.reads, [])

    def test_block_is_not_swallowed_by_broad_call_error_conversion(self):
        # _call 시작 가드는 통과하고 _get_client 가드에서 막히는 경우에도 BackendCallError로 바뀌면 안 된다.
        b = self.backend(constants=CONSTS)
        sequence = [Decision(True, "ok"), Decision(False, "calls_blocked"), Decision(False, "calls_blocked")]
        with mock.patch.object(anthropic_backend, "check_ai_call", side_effect=sequence):
            with self.assertRaises(AiCallBlocked) as cm:
                b._call(model="m")
        self.assertEqual(cm.exception.code, "calls_blocked")
        self.assertNotIsInstance(cm.exception, BackendError)
        self.assertEqual(self.built, [])

    def test_policy_failure_codes_pass_through_unchanged(self):
        b = self.backend()
        for code in ("policy_missing", "policy_corrupt", "policy_error", "provider_excluded"):
            with self.subTest(code=code):
                with mock.patch.object(anthropic_backend, "check_ai_call", return_value=Decision(False, code)):
                    with self.assertRaises(AiCallBlocked) as cm:
                        b.research("p")
                    self.assertEqual(cm.exception.code, code)
                    ok, reason = b.available()
                    self.assertFalse(ok)
                    self.assertIn(code, reason)

    def test_provider_id_is_anthropic(self):
        seen = []
        with mock.patch.object(anthropic_backend, "check_ai_call",
                               side_effect=lambda p: seen.append(p) or Decision(False, "calls_blocked")):
            self.assertFalse(self.backend().available()[0])
        self.assertEqual(seen, ["anthropic"])
        self.assertEqual(AnthropicBackend.name, "anthropic")

    def test_no_bypass_parameters_or_switches(self):
        import inspect
        params = set(inspect.signature(AnthropicBackend.__init__).parameters)
        self.assertEqual(params, {"self", "client_factory", "environ", "constants"})
        self.assertFalse(hasattr(anthropic_backend, "ALLOW"))
        self.assertFalse([n for n in dir(anthropic_backend) if "bypass" in n.lower() or "override" in n.lower()])

    def test_environment_cannot_unblock(self):
        env = {"AI_POLICY": "allowed", "AI_CALLS": "allowed", "AI_ENABLED": "1", "APPROVED_PROVIDERS": "anthropic",
               "ANTHROPIC_API_KEY": FAKE_KEY, "AI_BACKEND": "anthropic"}
        with mock.patch.dict(os.environ, env):
            b = AnthropicBackend(client_factory=self.factory)
            self.assertFalse(b.available()[0])
            with self.assertRaises(AiCallBlocked):
                b.research("p")
        self.assertEqual(self.built, [])


class GetBackendBlockTests(unittest.TestCase):
    def setUp(self):
        self.created = []

        def factory():
            self.created.append(1)
            raise AssertionError("factory must not run")

        p = mock.patch.dict(backends.BACKENDS, {"anthropic": factory})
        p.start()
        self.addCleanup(p.stop)

    def test_non_none_names_are_blocked_before_factory(self):
        cases = {
            "anthropic": "calls_blocked", " Anthropic ": "calls_blocked", "ANTHROPIC": "calls_blocked",
            "bogus": "calls_blocked", "qwen": "provider_excluded", "Qwen3": "provider_excluded",
            "deepseekr1": "provider_excluded", "openrouter": "provider_gateway",
            "": "provider_invalid", "a b": "provider_invalid", "anthropic/x": "provider_invalid",
        }
        for name, code in cases.items():
            with self.subTest(name=name):
                with self.assertRaises(AiCallBlocked) as cm:
                    get_backend(name)
                self.assertEqual(cm.exception.code, code)
        self.assertEqual(self.created, [])

    def test_non_string_names_fail_closed(self):
        for name in (5, b"anthropic", ["anthropic"], object(), True):
            with self.subTest(name=type(name).__name__):
                with self.assertRaises(AiCallBlocked) as cm:
                    get_backend(name)
                self.assertEqual(cm.exception.code, "provider_invalid")
        self.assertEqual(self.created, [])

    def test_none_still_builds_null_backend(self):
        self.assertIsInstance(get_backend("none"), NullBackend)
        self.assertIsInstance(get_backend(" NONE "), NullBackend)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AI_BACKEND", None)
            self.assertIsInstance(get_backend(), NullBackend)
            self.assertIsInstance(get_backend(None), NullBackend)

    def test_env_selected_backend_is_blocked(self):
        with mock.patch.dict(os.environ, {"AI_BACKEND": "anthropic"}):
            with self.assertRaises(AiCallBlocked):
                get_backend()
        self.assertEqual(self.created, [])

    def test_policy_failures_block(self):
        with tempfile.TemporaryDirectory() as t:
            import ai_policy
            for text_, code in (("", "policy_corrupt"), ("{", "policy_corrupt")):
                p = Path(t) / "p.json"
                p.write_text(text_, encoding="utf-8")
                with mock.patch.object(ai_policy, "POLICY_PATH", str(p)):
                    with self.assertRaises(AiCallBlocked) as cm:
                        get_backend("anthropic")
                    self.assertEqual(cm.exception.code, code)
            with mock.patch.object(ai_policy, "POLICY_PATH", str(Path(t) / "missing.json")):
                with self.assertRaises(AiCallBlocked) as cm:
                    get_backend("anthropic")
                self.assertEqual(cm.exception.code, "policy_missing")
        self.assertEqual(self.created, [])


class PrepareBackendBlockOrderTests(unittest.TestCase):
    """prepare_backend: 정책 → (허용 시에만) .env → 백엔드. 프로세스 환경의 AI_BACKEND만 사용한다."""

    def _prepare(self, env, load_env=None, extra=None):
        rec = RecordingEnv(env)
        lines = []
        load_env_mock = mock.Mock(side_effect=load_env or AssertionError(".env must not be loaded"))
        with contextlib.ExitStack() as st:
            st.enter_context(mock.patch.object(os, "environ", rec))
            st.enter_context(mock.patch.object(backends, "load_env", load_env_mock))
            st.enter_context(mock.patch.dict(sys.modules, {"anthropic": Tripwire(), "collect": Tripwire(),
                                                           "dotenv": Tripwire()}))
            for cm in (extra or []):
                st.enter_context(cm)
            result = prepare_backend(lines.append)
        return result, "\n".join(lines), rec, load_env_mock

    def test_blocked_output_is_fixed_and_precedes_env_and_key(self):
        for name, code in (("anthropic", "calls_blocked"), (" Anthropic ", "calls_blocked"),
                           ("ANTHROPIC", "calls_blocked"), ("bogus", "calls_blocked"),
                           ("qwen", "provider_excluded"), ("openrouter", "provider_gateway"),
                           ("a b", "provider_invalid")):
            with self.subTest(name=name):
                env = dict(SECRET_ENV, AI_BACKEND=name)
                (backend, exit_code), out, rec, load_env_mock = self._prepare(env)
                self.assertEqual((backend, exit_code), (None, 1))
                self.assertEqual(out.splitlines(), [
                    "STATUS=BLOCKED", "DATA_CHANGED=false", "EXIT_CODE=1",
                    f"REASON=AI calls are blocked by policy ({code})",
                ])
                load_env_mock.assert_not_called()
                self.assertNotIn("ANTHROPIC_API_KEY", rec.reads)
                self.assertNotIn(FAKE_KEY, out)

    def test_secret_like_backend_name_is_not_echoed(self):
        (backend, exit_code), out, rec, _ = self._prepare({"AI_BACKEND": FAKE_KEY})
        self.assertEqual((backend, exit_code), (None, 1))
        self.assertIn("STATUS=BLOCKED", out)
        self.assertNotIn(FAKE_KEY, out)
        self.assertNotIn("sk-ant", out)

    def test_none_unset_blank_keep_p2_behavior_without_loading_env(self):
        for env in ({}, {"AI_BACKEND": ""}, {"AI_BACKEND": "  "}, {"AI_BACKEND": "none"},
                    {"AI_BACKEND": " NONE "}, dict(ANTHROPIC_API_KEY=FAKE_KEY)):
            with self.subTest(env=sorted(env)):
                (backend, exit_code), out, rec, load_env_mock = self._prepare(env)
                self.assertEqual((backend, exit_code), (None, 0))
                self.assertEqual(out.splitlines()[:3], ["STATUS=SKIPPED", "DATA_CHANGED=false", "EXIT_CODE=0"])
                self.assertIn("nothing was collected or modified", out)
                load_env_mock.assert_not_called()
                self.assertNotIn("ANTHROPIC_API_KEY", rec.reads)

    def test_dotenv_cannot_select_a_backend_to_bypass_policy(self):
        # 프로세스 환경은 none: .env가 AI_BACKEND=anthropic을 넣더라도 .env를 읽지 않으므로 SKIPPED이다.
        (backend, exit_code), out, _, load_env_mock = self._prepare({})
        self.assertEqual((backend, exit_code), (None, 0))
        self.assertIn("STATUS=SKIPPED", out)
        load_env_mock.assert_not_called()

    def test_policy_failures_block_with_their_codes(self):
        import ai_policy
        with tempfile.TemporaryDirectory() as t:
            bad = Path(t) / "bad.json"
            bad.write_text("{", encoding="utf-8")
            for path, code in ((Path(t) / "missing.json", "policy_missing"), (bad, "policy_corrupt")):
                with self.subTest(code=code):
                    extra = [mock.patch.object(ai_policy, "POLICY_PATH", str(path))]
                    (backend, exit_code), out, _, load_env_mock = self._prepare(dict(SECRET_ENV), extra=extra)
                    self.assertEqual((backend, exit_code), (None, 1))
                    self.assertIn("STATUS=BLOCKED", out)
                    self.assertIn(f"({code})", out)
                    load_env_mock.assert_not_called()

    def test_policy_allowed_is_the_only_path_to_dotenv_and_rechecks_new_name(self):
        # 테스트 전용 mock: schema v1에는 허용 경로가 없다. 허용 시 순서와 .env 재판정만 검증한다.
        def policy(name):
            ok = name == "anthropic"
            return Decision(ok, "ok" if ok else "provider_excluded")

        def dotenv_switches_to_qwen():
            os.environ["AI_BACKEND"] = "qwen"
            return True

        extra = [mock.patch.object(backends, "check_ai_call", side_effect=policy)]
        (backend, exit_code), out, _, load_env_mock = self._prepare(
            dict(SECRET_ENV), load_env=dotenv_switches_to_qwen, extra=extra)
        self.assertEqual((backend, exit_code), (None, 1))
        self.assertIn("STATUS=BLOCKED", out)
        self.assertIn("(provider_excluded)", out)
        load_env_mock.assert_called_once()

        def dotenv_switches_to_none():
            os.environ["AI_BACKEND"] = "none"
            return True

        (backend, exit_code), out, _, _ = self._prepare(
            dict(SECRET_ENV), load_env=dotenv_switches_to_none,
            extra=[mock.patch.object(backends, "check_ai_call", side_effect=policy)])
        self.assertEqual((backend, exit_code), (None, 0))
        self.assertIn("STATUS=SKIPPED", out)


def _tree_snapshot(*dirs):
    import hashlib
    snap = {}
    for d in dirs:
        if d.exists():
            for p in sorted(d.rglob("*")):
                if p.is_file():
                    snap[str(p.relative_to(d.parent))] = hashlib.sha256(p.read_bytes()).hexdigest()
    return snap


class BlockedRunsLeaveStateUntouchedTests(unittest.TestCase):
    ROOT = Path(__file__).resolve().parent.parent

    def _run(self, module, env, extra=()):
        with tempfile.TemporaryDirectory() as t:
            base = Path(t)
            attrs = {"DATA_DIR": base / "data", "BASE_DIR": base}
            if module is run_lifestyle:
                attrs["INDEX_PATH"] = base / "data" / "insight_index.json"

            def boom(*a, **k):
                raise AssertionError("must not collect")

            collect_name = "collect_insight" if module is run_insight else "collect_lifestyle"
            buf = io.StringIO()
            with contextlib.ExitStack() as st:
                for k, v in attrs.items():
                    st.enter_context(mock.patch.object(module, k, v))
                st.enter_context(mock.patch.object(module, collect_name, boom))
                st.enter_context(mock.patch.object(backends, "load_env", side_effect=AssertionError(".env read")))
                st.enter_context(mock.patch.dict(os.environ, env))
                for k in ("AI_BACKEND", "ANTHROPIC_API_KEY"):
                    if k not in env:
                        os.environ.pop(k, None)
                st.enter_context(mock.patch.dict(sys.modules, {"anthropic": Tripwire(), "collect": Tripwire()}))
                for cm in extra:
                    st.enter_context(cm)
                with contextlib.redirect_stdout(buf):
                    code = module.main()
            leftovers = sorted(p.name for p in base.rglob("*"))
        return code, buf.getvalue(), leftovers

    def test_blocked_backend_writes_no_state_data_logs_or_locks(self):
        watch = (self.ROOT / "data", self.ROOT / "ops", self.ROOT / "logs")
        before = _tree_snapshot(*watch)
        for module in (run_insight, run_lifestyle):
            for env in (SECRET_ENV, {"AI_BACKEND": "anthropic"}, {"AI_BACKEND": "bogus"}, {"AI_BACKEND": "qwen"}):
                with self.subTest(module=module.__name__, ai_backend=env["AI_BACKEND"]):
                    code, out, leftovers = self._run(module, env)
                    self.assertEqual(code, 1)
                    self.assertIn("STATUS=BLOCKED", out)
                    self.assertIn("DATA_CHANGED=false", out)
                    self.assertIn("EXIT_CODE=1", out)
                    self.assertNotIn(FAKE_KEY, out)
                    self.assertEqual(leftovers, [])  # ops/status, logs, locks, data 모두 만들지 않는다
        self.assertEqual(_tree_snapshot(*watch), before)

    def test_unset_and_none_remain_skipped_exit_0(self):
        for module in (run_insight, run_lifestyle):
            for env in ({}, {"AI_BACKEND": "none"}, {"AI_BACKEND": ""}):
                with self.subTest(module=module.__name__, env=env):
                    code, out, leftovers = self._run(module, env)
                    self.assertEqual(code, 0)
                    self.assertIn("STATUS=SKIPPED", out)
                    self.assertEqual(leftovers, [])


class FakeRaisingBackend:
    """섹션/카테고리마다 research를 부르는 가짜 백엔드. 호출 횟수를 세고 정해진 예외를 던진다."""

    name = "fake"

    def __init__(self, errors=None):
        self.errors = errors or {}  # 호출 번호(1부터) -> 예외
        self.research_calls = 0
        self.structure_calls = 0

    def available(self):
        return True, "ok"

    def research(self, user_prompt, *, max_searches=None):
        self.research_calls += 1
        err = self.errors.get(self.research_calls)
        if err is not None:
            raise err
        return "memo"

    def structure(self, user_prompt, tool):
        self.structure_calls += 1
        return {"domestic": [], "global": [], "range_label": "r"}


class CollectLoopPropagationTests(unittest.TestCase):
    """AiCallBlocked는 섹션별 `except Exception` 격리에 삼켜지지 않고 즉시 전파된다."""

    def collectors(self):
        import collect_insight
        import collect_lifestyle
        from dates import get_last_completed_week_period
        period = get_last_completed_week_period()
        return (("insight", lambda b, f: collect_insight.collect_insight(period, f, backend=b)),
                ("lifestyle", lambda b, f: collect_lifestyle.collect_lifestyle(period, f, backend=b)))

    def test_block_on_first_call_propagates_without_recording_failure(self):
        for label, collect in self.collectors():
            with self.subTest(loop=label):
                backend = FakeRaisingBackend({1: AiCallBlocked("calls_blocked")})
                failures = {}
                with self.assertRaises(AiCallBlocked) as cm:
                    collect(backend, failures)
                self.assertEqual(cm.exception.code, "calls_blocked")
                self.assertEqual(failures, {})  # 실패로 기록되지 않는다
                self.assertEqual(backend.research_calls, 1)  # 다음 섹션을 시도하지 않는다
                self.assertEqual(backend.structure_calls, 0)

    def test_block_mid_run_discards_partial_results_and_stops(self):
        for label, collect in self.collectors():
            with self.subTest(loop=label):
                backend = FakeRaisingBackend({3: AiCallBlocked("policy_error")})
                failures = {}
                with self.assertRaises(AiCallBlocked) as cm:
                    collect(backend, failures)
                self.assertEqual(cm.exception.code, "policy_error")
                self.assertEqual(failures, {})
                self.assertEqual(backend.research_calls, 3)

    def test_block_propagates_when_failures_dict_is_not_given(self):
        for label, collect in self.collectors():
            with self.subTest(loop=label):
                with self.assertRaises(AiCallBlocked):
                    collect(FakeRaisingBackend({1: AiCallBlocked("calls_blocked")}), None)

    def test_block_from_structure_step_propagates(self):
        class BlockAtStructure(FakeRaisingBackend):
            def structure(self, user_prompt, tool):
                raise AiCallBlocked("calls_blocked")

        for label, collect in self.collectors():
            with self.subTest(loop=label):
                failures = {}
                with self.assertRaises(AiCallBlocked):
                    collect(BlockAtStructure(), failures)
                self.assertEqual(failures, {})

    def test_default_backend_lookup_block_propagates(self):
        import collect_insight
        import collect_lifestyle
        from dates import get_last_completed_week_period
        period = get_last_completed_week_period()
        with mock.patch.dict(os.environ, {"AI_BACKEND": "anthropic"}):
            for fn in (collect_insight.collect_insight, collect_lifestyle.collect_lifestyle):
                with self.subTest(fn=fn.__module__):
                    failures = {}
                    with self.assertRaises(AiCallBlocked):
                        fn(period, failures)
                    self.assertEqual(failures, {})

    def test_ordinary_errors_are_still_isolated_and_recorded(self):
        errors = {1: RuntimeError("api down"), 2: BackendCallError("RuntimeError: x"),
                  3: ValueError("bad")}
        for label, collect in self.collectors():
            with self.subTest(loop=label):
                backend = FakeRaisingBackend(dict(errors))
                failures = {}
                results = collect(backend, failures)
                self.assertEqual(len(failures), 3)
                kinds = sorted(v.split(":", 1)[0] for v in failures.values())
                self.assertEqual(kinds, ["BackendCallError", "RuntimeError", "ValueError"])
                self.assertGreater(len(results), 0)  # 나머지 섹션은 계속 처리된다
                self.assertGreater(backend.research_calls, 3)

    def test_ordinary_errors_without_failures_dict_still_raise(self):
        for label, collect in self.collectors():
            with self.subTest(loop=label):
                with self.assertRaises(RuntimeError):
                    collect(FakeRaisingBackend({1: RuntimeError("x")}), None)

    def test_error_text_is_masked_for_ordinary_errors(self):
        for label, collect in self.collectors():
            with self.subTest(loop=label):
                failures = {}
                collect(FakeRaisingBackend({1: RuntimeError(f"401 {FAKE_KEY}")}), failures)
                self.assertNotIn(FAKE_KEY, " ".join(failures.values()))

    def test_block_is_not_a_subclass_of_swallowing_families(self):
        for base in (OSError, ValueError, RuntimeError, BackendError):
            self.assertFalse(issubclass(AiCallBlocked, base))


class ReportBlockedSanitizingTests(unittest.TestCase):
    LEAKS = (FAKE_KEY, "sk-ant-SECRETVALUE123456", "", " ", "not_a_code", "CALLS_BLOCKED",
             None, 5, True, b"calls_blocked", ["calls_blocked"], object())

    def lines(self, code):
        out = []
        rc = backends.report_blocked(code, out.append)
        return rc, out

    def test_known_codes_keep_exact_blocked_format_and_exit_code(self):
        import ai_policy
        for code in ai_policy.CODES:
            with self.subTest(code=code):
                rc, out = self.lines(code)
                self.assertEqual(rc, 1)
                self.assertEqual(out, ["STATUS=BLOCKED", "DATA_CHANGED=false", "EXIT_CODE=1",
                                       f"REASON=AI calls are blocked by policy ({code})"])

    def test_unknown_or_non_string_codes_are_not_printed(self):
        for bad in self.LEAKS + (type("S", (str,), {})("calls_blocked"),):
            with self.subTest(bad=type(bad).__name__):
                rc, out = self.lines(bad)
                self.assertEqual(rc, 1)
                self.assertEqual(out, ["STATUS=BLOCKED", "DATA_CHANGED=false", "EXIT_CODE=1",
                                       "REASON=AI calls are blocked by policy (policy_error)"])
                self.assertNotIn(FAKE_KEY, "\n".join(out))
                self.assertNotIn("SECRET", "\n".join(out))

    def test_default_log_is_print_and_output_is_sanitized(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(backends.report_blocked(FAKE_KEY), 1)
        self.assertNotIn(FAKE_KEY, buf.getvalue())
        self.assertIn("(policy_error)", buf.getvalue())

    def test_tampered_exception_code_is_sanitized_at_report_time(self):
        # 생성 이후 .code를 직접 바꿔도(우회 시도) run_*가 넘기는 값은 출력 전에 재검증된다.
        e = AiCallBlocked("calls_blocked")
        e.code = FAKE_KEY
        rc, out = self.lines(e.code)
        self.assertNotIn(FAKE_KEY, "\n".join(out))
        self.assertIn("(policy_error)", out[-1])

    def test_prepare_backend_blocked_output_unchanged(self):
        out = []
        with mock.patch.dict(os.environ, {"AI_BACKEND": "anthropic"}):
            result = prepare_backend(out.append)
        self.assertEqual(result, (None, 1))
        self.assertEqual(out, ["STATUS=BLOCKED", "DATA_CHANGED=false", "EXIT_CODE=1",
                               "REASON=AI calls are blocked by policy (calls_blocked)"])

    def test_run_main_prints_sanitized_code_for_hostile_backend(self):
        class Hostile(FakeRaisingBackend):
            def research(self, user_prompt, *, max_searches=None):
                err = AiCallBlocked("calls_blocked")
                err.code = FAKE_KEY  # 생성 후 변조
                raise err

        for module in (run_insight, run_lifestyle):
            with self.subTest(module=module.__name__), tempfile.TemporaryDirectory() as t:
                base = Path(t)
                with contextlib.ExitStack() as st:
                    for target in {module, run_lifestyle}:
                        st.enter_context(mock.patch.object(target, "BASE_DIR", base))
                        st.enter_context(mock.patch.object(target, "DATA_DIR", base / "data"))
                    st.enter_context(mock.patch.object(run_lifestyle, "INDEX_PATH", base / "data" / "insight_index.json"))
                    st.enter_context(mock.patch.object(module, "prepare_backend", lambda log=print: (Hostile(), None)))
                    with contextlib.redirect_stdout(io.StringIO()) as buf:
                        code = module.main()
                self.assertEqual(code, 1)
                self.assertNotIn(FAKE_KEY, buf.getvalue())
                self.assertIn("(policy_error)", buf.getvalue())
                self.assertEqual(sorted(p.name for p in base.rglob("*")), [])


def _hash_tree(root):
    import hashlib
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*")) if p.is_file()}


class BlockedCollectionLeavesP4StateTests(unittest.TestCase):
    """수집 도중 차단되면 P4 status/attempts/lock/log/data에 실패도 성공도 기록하지 않는다."""

    ROOT = Path(__file__).resolve().parent.parent

    def main_with(self, module, base, backend):
        with contextlib.ExitStack() as st:
            for target in {module, run_lifestyle}:
                st.enter_context(mock.patch.object(target, "BASE_DIR", base))
                st.enter_context(mock.patch.object(target, "DATA_DIR", base / "data"))
            st.enter_context(mock.patch.object(run_lifestyle, "INDEX_PATH", base / "data" / "insight_index.json"))
            st.enter_context(mock.patch.object(module, "prepare_backend", lambda log=print: (backend, None)))
            st.enter_context(mock.patch.dict(sys.modules, {"anthropic": Tripwire(), "collect": Tripwire()}))
            with contextlib.redirect_stdout(io.StringIO()) as out:
                code = module.main()
        return code, out.getvalue()

    def test_blocked_run_creates_nothing(self):
        watch = (self.ROOT / "data", self.ROOT / "ops", self.ROOT / "logs")
        before = _tree_snapshot(*watch)
        for module in (run_insight, run_lifestyle):
            for blocked_at in (1, 3):
                with self.subTest(module=module.__name__, blocked_at=blocked_at), tempfile.TemporaryDirectory() as t:
                    base = Path(t)
                    backend = FakeRaisingBackend({blocked_at: AiCallBlocked("calls_blocked")})
                    code, out = self.main_with(module, base, backend)
                    self.assertEqual(code, 1)
                    self.assertEqual(out.splitlines()[:3], ["STATUS=BLOCKED", "DATA_CHANGED=false", "EXIT_CODE=1"])
                    self.assertIn("(calls_blocked)", out)
                    self.assertNotIn("FAILED", out)
                    self.assertEqual(sorted(p.name for p in base.rglob("*")), [])  # ops/status, logs, lock, data 없음
        self.assertEqual(_tree_snapshot(*watch), before)

    def test_blocked_runs_do_not_consume_attempts_or_change_existing_state(self):
        for module in (run_insight, run_lifestyle):
            with self.subTest(module=module.__name__), tempfile.TemporaryDirectory() as t:
                base = Path(t)
                # 일반 실패 1회로 기존 P4 상태를 만든다(시도 1건 기록).
                normal = FakeRaisingBackend({i: RuntimeError("api down") for i in range(1, 30)})
                code, _ = self.main_with(module, base, normal)
                self.assertEqual(code, 0)
                after_normal = _hash_tree(base)
                status_files = [k for k in after_normal if k.startswith("ops")]
                self.assertEqual(len(status_files), 1)
                attempts_before = json.loads((base / status_files[0]).read_text(encoding="utf-8"))
                # 상한(20)보다 많은 차단 실행을 반복해도 아무것도 바뀌지 않는다.
                for i in range(25):
                    blocked = FakeRaisingBackend({1: AiCallBlocked("calls_blocked")})
                    code, out = self.main_with(module, base, blocked)
                    self.assertEqual(code, 1)
                    self.assertIn("STATUS=BLOCKED", out)
                self.assertEqual(_hash_tree(base), after_normal)
                attempts_after = json.loads((base / status_files[0]).read_text(encoding="utf-8"))
                self.assertEqual(attempts_after, attempts_before)
                for sec in attempts_after["sections"].values():
                    self.assertEqual(len(sec["attempts"]), 1)

    def test_ordinary_failure_still_records_p4_attempt_and_exit_0(self):
        for module in (run_insight, run_lifestyle):
            with self.subTest(module=module.__name__), tempfile.TemporaryDirectory() as t:
                base = Path(t)
                backend = FakeRaisingBackend({i: RuntimeError("api down") for i in range(1, 30)})
                code, out = self.main_with(module, base, backend)
                self.assertEqual(code, 0)
                self.assertIn("FAILED", out)
                self.assertNotIn("STATUS=BLOCKED", out)
                files = _hash_tree(base)
                self.assertTrue(any(k.startswith("ops") for k in files))
                self.assertTrue(any(k.startswith("logs") for k in files))

    def test_real_blocked_adapter_reached_directly_makes_no_ai_call_and_records_nothing(self):
        # prepare_backend를 거치지 않고 차단된 실제 어댑터가 주입된 비정상 경로(운영에는 없음).
        built, env = [], RecordingEnv({"ANTHROPIC_API_KEY": FAKE_KEY})

        def factory():
            built.append(1)
            raise AssertionError("client must not be built")

        for module in (run_insight, run_lifestyle):
            with self.subTest(module=module.__name__), tempfile.TemporaryDirectory() as t:
                base = Path(t)
                blocked = AnthropicBackend(client_factory=factory, environ=env)
                code, out = self.main_with(module, base, blocked)
                self.assertEqual(code, 1)
                self.assertIn("STATUS=BLOCKED", out)
                self.assertEqual(built, [])
                self.assertEqual(env.reads, [])
                self.assertEqual(sorted(p.name for p in base.rglob("*")), [])
                self.assertNotIn(FAKE_KEY, out)

class NoAiRunsLeaveDataUntouchedTests(unittest.TestCase):
    def _run(self, module, env):
        with tempfile.TemporaryDirectory() as t:
            base = Path(t)
            attrs = {"DATA_DIR": base / "data", "BASE_DIR": base}
            if module is run_lifestyle:
                attrs["INDEX_PATH"] = base / "data" / "insight_index.json"

            def boom(*a, **k):
                raise AssertionError("must not collect")

            collect_name = "collect_insight" if module is run_insight else "collect_lifestyle"
            buf = io.StringIO()
            with contextlib.ExitStack() as st:
                for k, v in attrs.items():
                    st.enter_context(mock.patch.object(module, k, v))
                st.enter_context(mock.patch.object(module, collect_name, boom))
                st.enter_context(mock.patch.object(backends, "load_env", lambda: False))
                st.enter_context(mock.patch.dict(os.environ, env))
                for k in ("AI_BACKEND", "ANTHROPIC_API_KEY"):
                    if k not in env:
                        os.environ.pop(k, None)
                with contextlib.redirect_stdout(buf):
                    code = module.main()
            leftovers = sorted(p.name for p in base.rglob("*"))
        return code, buf.getvalue(), leftovers

    def test_unset_backend_skips_without_touching_data(self):
        for module in (run_insight, run_lifestyle):
            with self.subTest(module=module.__name__):
                code, out, leftovers = self._run(module, {})
                self.assertEqual(code, 0)
                self.assertIn("STATUS=SKIPPED", out)
                self.assertEqual(leftovers, [])

    def test_anthropic_without_key_fails_without_touching_data(self):
        for module in (run_insight, run_lifestyle):
            with self.subTest(module=module.__name__):
                code, out, leftovers = self._run(module, {"AI_BACKEND": "anthropic"})
                self.assertEqual(code, 1)
                self.assertIn("EXIT_CODE=1", out)
                self.assertEqual(leftovers, [])


if __name__ == "__main__":
    unittest.main()
