import ast
import inspect
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import ai_policy
from ai_policy import AiCallBlocked, AiPolicyError, Decision, Policy

ROOT = Path(__file__).resolve().parent.parent
SECRET = "sk-ant-SECRETVALUE123456"
BLOCKED = '{"schema_version":1,"ai_calls":"blocked","approved_providers":[]}'
ALLOWED_ACME = '{"schema_version":1,"ai_calls":"allowed","approved_providers":["acme"]}'


def pol(calls, providers):
    return json.dumps({"schema_version": 1, "ai_calls": calls, "approved_providers": providers})


class PolicyCase(unittest.TestCase):
    """소켓·프로세스 호출이 한 번이라도 일어나면 실패한다. 정책 경로는 mock으로만 바꾼다."""

    def setUp(self):
        self.calls = []

        def trip(*a, **k):
            self.calls.append(a)
            raise AssertionError("network/process call attempted")

        for target in (
            "socket.socket.connect", "socket.create_connection", "socket.getaddrinfo",
            "subprocess.Popen",
        ):
            p = mock.patch(target, side_effect=trip)
            p.start()
            self.addCleanup(p.stop)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    def tearDown(self):
        self.assertEqual(self.calls, [])

    def use(self, path):
        """POLICY_PATH를 mock으로 대체한다(공개 API에는 경로 인자가 없다)."""
        p = mock.patch.object(ai_policy, "POLICY_PATH", str(path))
        p.start()
        self.addCleanup(p.stop)
        return str(path)

    def write(self, text, name="p.json", raw=None):
        p = self.dir / name
        p.write_bytes(raw if raw is not None else text.encode("utf-8"))
        return str(p)

    def use_text(self, text, name="p.json", raw=None):
        return self.use(self.write(text, name, raw))


class TestShippedPolicy(PolicyCase):
    def test_file_exact_content(self):
        data = json.loads((ROOT / "ops" / "ai_policy.json").read_text(encoding="utf-8"))
        self.assertEqual(
            data, {"schema_version": 1, "ai_calls": "blocked", "approved_providers": []}
        )

    def test_loads_as_blocked_with_no_providers(self):
        self.assertEqual(ai_policy.load_policy(), Policy("blocked", ()))

    def test_every_call_blocked(self):
        for prov in ("anthropic", "openai", "acme", "", None, 5):
            self.assertFalse(ai_policy.check_ai_call(prov).allowed, prov)

    def test_valid_provider_gets_calls_blocked(self):
        self.assertEqual(ai_policy.check_ai_call("acme"), Decision(False, "calls_blocked"))

    def test_no_provider_approved(self):
        self.assertFalse(ai_policy.is_provider_approved("anthropic"))

    def test_require_raises(self):
        with self.assertRaises(AiCallBlocked) as cm:
            ai_policy.require_ai_call("anthropic")
        self.assertEqual(cm.exception.code, "calls_blocked")

    def test_default_path_points_to_ops(self):
        self.assertEqual(Path(ai_policy.POLICY_PATH), ROOT / "ops" / "ai_policy.json")


class TestNoPathInjection(PolicyCase):
    def test_public_signatures_have_no_path_or_policy(self):
        self.assertEqual(list(inspect.signature(ai_policy.load_policy).parameters), [])
        for fn in (ai_policy.check_ai_call, ai_policy.require_ai_call,
                   ai_policy.is_provider_approved):
            self.assertEqual(list(inspect.signature(fn).parameters), ["provider"], fn)

    def test_passing_path_or_policy_is_rejected(self):
        allowed = self.write(ALLOWED_ACME)
        for fn in (ai_policy.check_ai_call, ai_policy.require_ai_call,
                   ai_policy.is_provider_approved):
            with self.subTest(fn=fn.__name__):
                with self.assertRaises(TypeError):
                    fn("acme", allowed)
                with self.assertRaises(TypeError):
                    fn("acme", path=allowed)
                with self.assertRaises(TypeError):
                    fn("acme", policy=Policy("allowed", ("acme",)))
        # load_policy는 예외를 고정 코드로 통일하므로 인자 오용도 policy_error로 거부된다.
        with self.assertRaises(AiPolicyError) as cm:
            ai_policy.load_policy(allowed)
        self.assertEqual(cm.exception.code, "policy_error")

    def test_shipped_policy_still_blocks_after_attempts(self):
        allowed = self.write(ALLOWED_ACME)
        with self.assertRaises(TypeError):
            ai_policy.check_ai_call("acme", allowed)
        self.assertFalse(ai_policy.check_ai_call("acme").allowed)

    def test_module_has_no_public_policy_taking_judge(self):
        self.assertFalse(hasattr(ai_policy, "is_call_allowed"))
        pub = [n for n in dir(ai_policy)
               if not n.startswith("_") and inspect.isfunction(getattr(ai_policy, n))
               and getattr(ai_policy, n).__module__ == "ai_policy"]
        for n in pub:
            self.assertNotIn("policy", list(inspect.signature(getattr(ai_policy, n)).parameters), n)

    def test_policy_path_only_from_module_constant(self):
        other = self.write(ALLOWED_ACME)
        self.assertEqual(ai_policy.check_ai_call("acme").code, "calls_blocked")
        self.use(other)
        self.assertEqual(ai_policy.check_ai_call("acme").code, "activation_denied")


class TestLoadRejects(PolicyCase):
    def assertCode(self, path, code):
        self.use(path)
        with self.assertRaises(AiPolicyError) as cm:
            ai_policy.load_policy()
        self.assertEqual(cm.exception.code, code)
        self.assertEqual(ai_policy.check_ai_call("acme"), Decision(False, code))
        with self.assertRaises(AiCallBlocked) as cm2:
            ai_policy.require_ai_call("acme")
        self.assertEqual(cm2.exception.code, code)
        self.assertFalse(ai_policy.is_provider_approved("acme"))

    def test_valid_loads(self):
        self.use_text(BLOCKED)
        self.assertEqual(ai_policy.load_policy(), Policy("blocked", ()))

    def test_missing_file(self):
        self.assertCode(str(self.dir / "nope.json"), "policy_missing")

    def test_directory_is_missing(self):
        self.assertCode(str(self.dir), "policy_missing")

    def test_corrupt_json(self):
        for i, text in enumerate(("", "{", "not json", "[]", "null", '{"a":1,}')):
            with self.subTest(text=text):
                self.assertCode(self.write(text, "c%d.json" % i), "policy_corrupt")

    def test_duplicate_keys(self):
        t = '{"schema_version":1,"ai_calls":"allowed","ai_calls":"blocked","approved_providers":[]}'
        self.assertCode(self.write(t), "policy_corrupt")

    def test_bad_encoding_and_bom(self):
        self.assertCode(self.write("", raw=b"\xff\xfe{}"), "policy_corrupt")
        self.assertCode(self.write("", raw=b"\xef\xbb\xbf" + BLOCKED.encode()), "policy_corrupt")

    def test_nan_and_oversize(self):
        t = '{"schema_version":NaN,"ai_calls":"blocked","approved_providers":[]}'
        self.assertCode(self.write(t), "policy_corrupt")
        self.assertCode(self.write("", raw=b" " * (1024 * 1024 + 1)), "policy_corrupt")

    def test_schema_variants(self):
        bad = [
            '{"schema_version":2,"ai_calls":"blocked","approved_providers":[]}',
            '{"schema_version":2,"ai_calls":"blocked","approved_providers":[],"approved_models":{}}',
            '{"schema_version":"1","ai_calls":"blocked","approved_providers":[]}',
            '{"schema_version":true,"ai_calls":"blocked","approved_providers":[]}',
            '{"schema_version":1.0,"ai_calls":"blocked","approved_providers":[]}',
            '{"ai_calls":"blocked","approved_providers":[]}',
            '{"schema_version":1,"approved_providers":[]}',
            '{"schema_version":1,"ai_calls":"blocked"}',
            '{"schema_version":1,"ai_calls":"blocked","approved_providers":[],"x":1}',
            '{"schema_version":1,"ai_calls":"blocked","approved_providers":[],"approved_models":{}}',
            '{"schema_version":1,"ai_calls":"maybe","approved_providers":[]}',
            '{"schema_version":1,"ai_calls":"ALLOWED","approved_providers":[]}',
            '{"schema_version":1,"ai_calls":true,"approved_providers":[]}',
            '{"schema_version":1,"ai_calls":"blocked","approved_providers":"acme"}',
            '{"schema_version":1,"ai_calls":"blocked","approved_providers":null}',
            '{"schema_version":1,"ai_calls":"blocked","approved_providers":{}}',
            '{"schema_version":1,"ai_calls":"allowed","approved_providers":["a","a"]}',
        ]
        for i, t in enumerate(bad):
            with self.subTest(t=t):
                self.assertCode(self.write(t, "s%d.json" % i), "policy_schema")

    def test_too_many_providers(self):
        provs = ["p%d" % i for i in range(ai_policy.MAX_PROVIDERS + 1)]
        self.assertCode(self.write(pol("allowed", provs)), "policy_schema")

    def test_invalid_provider_ids(self):
        for i, bad in enumerate(('""', "5", "null", '"a b"', '"A/B"', '"Acme"', '"a-b"',
                                 '"a\\u0000b"', '["x"]', '"x\\u00e9"')):
            with self.subTest(bad=bad):
                t = '{"schema_version":1,"ai_calls":"allowed","approved_providers":[%s]}' % bad
                self.assertCode(self.write(t, "i%d.json" % i), "provider_invalid")


class TestV1ActivationDenied(PolicyCase):
    """schema v1은 모델 통제가 없으므로 형식이 맞아도 활성화를 거부한다."""

    CASES = (
        ("allowed", []),
        ("allowed", ["acme"]),
        ("allowed", ["acme", "other"]),
        ("blocked", ["acme"]),
        ("blocked", ["sparkle", "englm"]),
    )

    def test_enabling_files_rejected_everywhere(self):
        for i, (calls, provs) in enumerate(self.CASES):
            with self.subTest(calls=calls, provs=provs):
                self.use_text(pol(calls, provs), "a%d.json" % i)
                with self.assertRaises(AiPolicyError) as cm:
                    ai_policy.load_policy()
                self.assertEqual(cm.exception.code, "activation_denied")
                with self.assertRaises(AiPolicyError):
                    ai_policy.parse_policy(json.loads(pol(calls, provs)))
                for prov in ["acme", "other", "sparkle", "englm", "anthropic", "openai"]:
                    self.assertEqual(ai_policy.check_ai_call(prov),
                                     Decision(False, "activation_denied"))
                    self.assertFalse(ai_policy.is_provider_approved(prov))
                    with self.assertRaises(AiCallBlocked) as cm2:
                        ai_policy.require_ai_call(prov)
                    self.assertEqual(cm2.exception.code, "activation_denied")

    def test_no_input_combination_ever_allows(self):
        names = ("acme", "anthropic", "openai", "sparkle", "kimiko", "", "x" * 50)
        for i, (calls, provs) in enumerate(self.CASES):
            self.use_text(pol(calls, provs), "n%d.json" % i)
            for n in names:
                self.assertFalse(ai_policy.check_ai_call(n).allowed)
        self.use_text(BLOCKED, "blocked.json")
        for n in names:
            self.assertFalse(ai_policy.check_ai_call(n).allowed)

    def test_decide_never_allows_even_for_valid_policy_objects(self):
        for calls, provs in ((c, tuple(p)) for c, p in self.CASES):
            d = ai_policy._decide("acme", Policy(calls, provs))
            self.assertFalse(d.allowed)
        self.assertEqual(ai_policy._decide("acme", Policy("blocked", ())),
                         Decision(False, "calls_blocked"))
        self.assertEqual(ai_policy._decide("acme", Policy("allowed", ("acme",))),
                         Decision(False, "activation_denied"))

    def test_shape_errors_win_over_activation(self):
        self.use_text(pol("allowed", ["qwen"]))
        with self.assertRaises(AiPolicyError) as cm:
            ai_policy.load_policy()
        self.assertEqual(cm.exception.code, "provider_excluded")

    def test_no_model_approval_in_v1(self):
        self.assertFalse(hasattr(ai_policy, "approved_models"))
        self.assertEqual(ai_policy.SCHEMA_VERSION, 1)
        data = {"schema_version": 1, "ai_calls": "blocked", "approved_providers": [],
                "approved_models": {"acme": ["m1"]}}
        with self.assertRaises(AiPolicyError) as cm:
            ai_policy.parse_policy(data)
        self.assertEqual(cm.exception.code, "policy_schema")

    def test_v2_design_documented(self):
        doc = ai_policy.__doc__
        for needle in ("schema v2", "approved_models", "모델 ID", "게이트웨이", "activation_denied",
                       "provider_gateway", "모델 통제"):
            self.assertIn(needle, doc)
        for gw in ("openrouter", "bedrock", "together", "fireworks", "huggingface", "ollama"):
            self.assertIn(gw, doc)


class TestExcludedProviders(PolicyCase):
    ALIASES = (
        "qwen", "Qwen3", "qwen-max", "qwen_max", "QWEN", "q_wen", "Q-Wen", "q-w-e-n", "qianwen",
        "tongyi", "tongyi_qianwen", "alibaba", "alibaba-cloud", "aliyun", "dashscope", "bailian",
        "deepseek", "deep_seek", "Deep-Seek", "deepseek_v3", "moonshot", "kimi", "kimi_k2",
        "zhipu", "zhipuai", "glm", "glm4", "glm-4", "chatglm", "chat_glm", "chatglm3",
        "baichuan", "minimax", "abab", "ernie", "ernie_bot", "wenxin", "yiyan", "baidu",
        "qianfan", "doubao", "bytedance", "volcengine", "hunyuan", "tencent", "sensetime",
        "sensenova", "iflytek", "xunfei", "sparkdesk", "stepfun", "skywork", "internlm",
        "01ai", "01_ai", "yi", "yi_lightning",
        "\uff51\uff57\uff45\uff4e", "qwen\u200b", "q\u200bwen", "Qwen",
    )
    COMPOUNDS = (
        "qwenmax", "qwenvl", "qwenlm", "qwenplus", "qwenturbo", "qwencoder", "qwenmax2",
        "QwenMax", "qwen_vl", "deepseekr1", "deepseekv3", "deepseekcoder", "deepseek_r1",
        "deep_seekr1", "moonshotai", "moonshotkimi", "alibabaqwen", "alibabacloud",
        "hunyuanlarge", "hunyuanturbo", "doubaopro", "doubaolite", "minimaxm1", "minimaxtext",
        "tongyilingma", "baichuan2", "baiduernie", "bytedancedoubao", "tencentcloud",
        "qianwenmax", "dashscopeapi", "zhipuai", "zhipuglm", "wenxinai", "baiduplus",
        "\uff31\uff57\uff45\uff4e\uff4d\uff41\uff58",
    )
    CLEAN = (
        "sparkle", "spark", "spark_ai", "sparrow", "englm", "glmx", "kimiko", "ernest",
        "yield", "yes", "stepper", "skyway", "openai", "anthropic", "mistral", "cohere",
        "google", "acme", "provider_1",
        # 긴 뿌리로 시작하지만 알려진 접미사로 끝나지 않는 가공 이름
        "qwenless", "alibabaish", "tencentless", "baiduish", "moonshotting", "deepseeker",
        "doubaopros", "qwenx", "minimaxim", "tongyix", "bytedanced",
        # 짧은 토큰은 정확 일치만
        "kimik2", "glmzero", "yilightning", "ababab", "erniebot",
    )

    def test_aliases_excluded(self):
        for name in self.ALIASES:
            with self.subTest(name=ascii(name)):
                self.assertTrue(ai_policy._excluded(name))
                with self.assertRaises(AiPolicyError) as cm:
                    ai_policy._check_provider_id(name)
                self.assertEqual(cm.exception.code, "provider_excluded")

    def test_compound_variants_excluded(self):
        for name in self.COMPOUNDS:
            with self.subTest(name=ascii(name)):
                self.assertTrue(ai_policy._excluded(name))
                with self.assertRaises(AiPolicyError) as cm:
                    ai_policy._check_provider_id(name)
                self.assertEqual(cm.exception.code, "provider_excluded")
                self.assertEqual(ai_policy.check_ai_call(name),
                                 Decision(False, "provider_excluded"))

    def test_no_false_positives_on_clean_names(self):
        for name in self.CLEAN:
            with self.subTest(name=name):
                self.assertFalse(ai_policy._excluded(name))
                self.assertEqual(ai_policy._check_provider_id(name), name)
                self.assertEqual(ai_policy.check_ai_call(name), Decision(False, "calls_blocked"))

    def test_short_tokens_exact_only(self):
        for tok in ("kimi", "glm", "yi", "ernie", "abab"):
            self.assertIn(tok, ai_policy.EXCLUDED_TOKENS)
            self.assertNotIn(tok, ai_policy.LONG_ROOTS)
            self.assertTrue(ai_policy._excluded(tok))
            self.assertFalse(ai_policy._excluded(tok + "x"))
            self.assertFalse(ai_policy._excluded(tok + "max"))

    def test_long_roots_cover_requested_names(self):
        for r in ("qwen", "deepseek", "moonshot", "baichuan", "hunyuan", "doubao", "tongyi",
                  "alibaba", "minimax", "zhipu", "wenxin", "baidu", "bytedance", "tencent"):
            self.assertIn(r, ai_policy.LONG_ROOTS)
            self.assertTrue(ai_policy._excluded(r))
            self.assertTrue(ai_policy._excluded(r + "max"))
            self.assertTrue(ai_policy._excluded(r + "ai"))
            self.assertFalse(ai_policy._excluded(r + "ish"))

    def test_overlong_inputs_are_blocked_without_hanging(self):
        for name in ("qwen" + "max" * 40, "qwen" + "pro" * 20 + "x", "deepseek" + "r1" * 40,
                     "q" * 5000, "qwen" + "a" * 100000):
            d = ai_policy.check_ai_call(name)
            self.assertFalse(d.allowed)
            self.assertIn(d.code, ai_policy.CODES)

    def test_excluded_rejected_in_file(self):
        for i, name in enumerate(self.ALIASES + self.COMPOUNDS):
            with self.subTest(name=ascii(name)):
                self.use_text(pol("allowed", [name]), "x%d.json" % i)
                with self.assertRaises(AiPolicyError) as cm:
                    ai_policy.load_policy()
                self.assertEqual(cm.exception.code, "provider_excluded")

    def test_clean_names_still_cannot_be_activated_in_v1(self):
        self.use_text(pol("allowed", ["sparkle", "englm", "kimiko", "ernest"]))
        with self.assertRaises(AiPolicyError) as cm:
            ai_policy.load_policy()
        self.assertEqual(cm.exception.code, "activation_denied")
        for name in ("sparkle", "englm", "kimiko", "ernest"):
            self.assertFalse(ai_policy.check_ai_call(name).allowed)

    def test_excluded_never_allowed_via_policy_objects(self):
        for name in ("qwen3", "q_wen", "deepseek", "qwenmax", "deepseekr1"):
            with self.assertRaises(AiPolicyError) as cm:
                Policy("allowed", (name, "acme"))
            self.assertEqual(cm.exception.code, "provider_excluded")

    def test_excluded_query_reports_excluded(self):
        for name in ("qwen", "Qwen3", "q_wen", "deep-seek", "qwenmax", "\uff51\uff57\uff45\uff4e"):
            d = ai_policy.check_ai_call(name)
            self.assertEqual(d, Decision(False, "provider_excluded"), ascii(name))
            self.assertFalse(ai_policy.is_provider_approved(name))

    def test_constants_immutable(self):
        for const in (ai_policy.EXCLUDED_TOKENS, ai_policy.LONG_ROOTS, ai_policy.SUFFIX_WORDS,
                      ai_policy.GATEWAY_TOKENS):
            self.assertIsInstance(const, frozenset)
            self.assertTrue(all(isinstance(t, str) and t == t.lower() for t in const))
            with self.assertRaises(AttributeError):
                const.add("x")
            with self.assertRaises(AttributeError):
                const.discard("qwen")
            with self.assertRaises(TypeError):
                const["qwen"] = 1
        self.assertIn("qwen", ai_policy.EXCLUDED_TOKENS)
        self.assertTrue(ai_policy.LONG_ROOTS <= ai_policy.EXCLUDED_TOKENS)
        self.assertIsInstance(ai_policy.AI_CALLS_VALUES, tuple)
        self.assertIsInstance(ai_policy.CODES, tuple)

    def test_denylist_incompleteness_is_documented_and_allowlist_first(self):
        doc = ai_policy.__doc__
        self.assertIn("불완전", doc)
        self.assertIn("allowlist", doc)
        self.assertEqual(ai_policy.load_policy().approved_providers, ())


class TestGatewayProviders(PolicyCase):
    GATEWAYS = (
        "openrouter", "open_router", "OpenRouter", "open-router", "bedrock", "aws_bedrock",
        "together", "together_ai", "togetherai", "fireworks", "fireworks_ai", "huggingface",
        "hugging_face", "hf", "ollama", "lmstudio", "lm_studio", "replicate", "litellm", "groq",
        "azure", "azure_openai", "vertex", "vertex_ai", "sagemaker", "vllm",
    )

    def test_gateways_rejected(self):
        for name in self.GATEWAYS:
            with self.subTest(name=name):
                with self.assertRaises(AiPolicyError) as cm:
                    ai_policy._check_provider_id(name)
                self.assertEqual(cm.exception.code, "provider_gateway")
                self.assertEqual(ai_policy.check_ai_call(name),
                                 Decision(False, "provider_gateway"))
                self.assertFalse(ai_policy.is_provider_approved(name))
                with self.assertRaises(AiCallBlocked) as cm2:
                    ai_policy.require_ai_call(name)
                self.assertEqual(cm2.exception.code, "provider_gateway")

    def test_gateways_cannot_be_approved_in_file(self):
        for i, name in enumerate(self.GATEWAYS):
            with self.subTest(name=name):
                self.use_text(pol("allowed", [name]), "g%d.json" % i)
                with self.assertRaises(AiPolicyError) as cm:
                    ai_policy.load_policy()
                self.assertEqual(cm.exception.code, "provider_gateway")

    def test_gateways_cannot_be_policy_objects(self):
        for name in ("openrouter", "bedrock", "together", "fireworks", "huggingface", "ollama"):
            with self.assertRaises(AiPolicyError) as cm:
                Policy("allowed", (name,))
            self.assertEqual(cm.exception.code, "provider_gateway")

    def test_excluded_wins_over_gateway(self):
        self.assertEqual(ai_policy.check_ai_call("together_qwen"),
                         Decision(False, "provider_excluded"))

    def test_gateway_match_is_token_exact(self):
        for name in ("togetherness", "bedrockish", "hfx", "ollamas", "groqs"):
            self.assertEqual(ai_policy._check_provider_id(name), name)

    def test_required_gateways_listed(self):
        for gw in ("openrouter", "bedrock", "together", "fireworks", "huggingface", "ollama"):
            self.assertIn(gw, ai_policy.GATEWAY_TOKENS)


class TestProviderTypeCheck(PolicyCase):
    class Sub(str):
        def __eq__(self, other):
            return True

        __hash__ = str.__hash__

    class LowerSub(str):
        def lower(self):
            return "acme"

    def values(self):
        return (None, 5, 1.5, True, b"acme", bytearray(b"acme"), ["acme"], ("acme",),
                {"acme"}, object(), self.Sub("acme"), self.LowerSub("acme"))

    def test_non_str_rejected_by_public_functions(self):
        for v in self.values():
            with self.subTest(v=type(v).__name__):
                self.assertEqual(ai_policy.check_ai_call(v), Decision(False, "provider_invalid"))
                self.assertFalse(ai_policy.is_provider_approved(v))
                with self.assertRaises(AiCallBlocked) as cm:
                    ai_policy.require_ai_call(v)
                self.assertEqual(cm.exception.code, "provider_invalid")

    def test_type_check_runs_before_policy_read(self):
        self.use(self.dir / "missing.json")
        self.assertEqual(ai_policy.check_ai_call(self.Sub("acme")),
                         Decision(False, "provider_invalid"))
        self.assertEqual(ai_policy.check_ai_call("acme"), Decision(False, "policy_missing"))

    def test_internal_id_check_requires_exact_str(self):
        for v in self.values():
            with self.assertRaises(AiPolicyError) as cm:
                ai_policy._check_provider_id(v)
            self.assertEqual(cm.exception.code, "provider_invalid")

    def test_invalid_str_values_blocked(self):
        for v in ("", " acme", "acme\n", "ac me", "a" * 500, "ACME", "ac/me"):
            with self.subTest(v=v):
                self.assertFalse(ai_policy.check_ai_call(v).allowed)
                self.assertFalse(ai_policy.is_provider_approved(v))
                self.assertEqual(ai_policy.check_ai_call(v).code, "provider_invalid")

    def test_non_str_inside_policy_values_rejected(self):
        for provs in ((5,), (None,), (b"acme",), (self.Sub("acme"),)):
            with self.assertRaises(AiPolicyError):
                Policy("allowed", provs)


class TestPolicyObjectNotTrusted(PolicyCase):
    def test_forged_values_rejected_at_construction(self):
        bad = [
            ("allowed", "acme"),
            ("allowed", ["acme"]),
            ("allowed", ("Evil",)),
            ("allowed", ("a b",)),
            ("allowed", ("a", "a")),
            ("allowed", (5,)),
            ("allowed", None),
            ("ALLOWED", ("acme",)),
            ("yes", ("acme",)),
            (True, ("acme",)),
            (None, ()),
            ("allowed", tuple("p%d" % i for i in range(ai_policy.MAX_PROVIDERS + 1))),
        ]
        for calls, provs in bad:
            with self.subTest(calls=calls, provs=provs):
                with self.assertRaises(AiPolicyError):
                    Policy(calls, provs)

    def test_valid_policy_object_cannot_grant_public_calls(self):
        # 위조(유효 형식)한 Policy를 만들어도 공개 판정은 받지 않는다 -> 항상 파일 기준.
        forged = Policy("allowed", ("acme",))
        self.assertEqual(forged.approved_providers, ("acme",))
        self.assertFalse(ai_policy.check_ai_call("acme").allowed)
        self.assertFalse(ai_policy.is_provider_approved("acme"))
        with self.assertRaises(AiCallBlocked):
            ai_policy.require_ai_call("acme")

    def test_internal_decide_revalidates_tampered_objects(self):
        p = Policy("allowed", ("acme",))
        object.__setattr__(p, "approved_providers", "acme")  # 문자열 부분 일치 시도
        with self.assertRaises(AiPolicyError):
            ai_policy._decide("ac", p)
        q = Policy("allowed", ("acme",))
        object.__setattr__(q, "approved_providers", ["acme"])
        with self.assertRaises(AiPolicyError):
            ai_policy._decide("acme", q)
        r = Policy("allowed", ("acme",))
        object.__setattr__(r, "approved_providers", ("qwen",))
        with self.assertRaises(AiPolicyError):
            ai_policy._decide("qwen", r)
        g = Policy("allowed", ("acme",))
        object.__setattr__(g, "approved_providers", ("openrouter",))
        with self.assertRaises(AiPolicyError):
            ai_policy._decide("openrouter", g)
        s = Policy("blocked", ())
        object.__setattr__(s, "ai_calls", "allowed")
        object.__setattr__(s, "approved_providers", ("evil_",))
        self.assertFalse(ai_policy._decide("evil_", s).allowed)  # 형식이 맞아도 v1은 허용 없음
        for bogus in (None, {"ai_calls": "allowed"}, ("allowed", ("acme",)), object()):
            with self.assertRaises(AiPolicyError):
                ai_policy._decide("acme", bogus)

    def test_decide_logic(self):
        self.assertEqual(ai_policy._decide("acme", Policy("blocked", ("acme",))),
                         Decision(False, "activation_denied"))
        self.assertEqual(ai_policy._decide("acme", Policy("blocked", ())),
                         Decision(False, "calls_blocked"))
        self.assertEqual(ai_policy._decide("ACME", Policy("blocked", ())),
                         Decision(False, "provider_invalid"))
        self.assertEqual(ai_policy._decide("qwen", Policy("blocked", ())),
                         Decision(False, "provider_excluded"))
        self.assertEqual(ai_policy._decide("openrouter", Policy("blocked", ())),
                         Decision(False, "provider_gateway"))

    def test_decision_and_policy_immutable(self):
        d = Decision(False, "calls_blocked")
        with self.assertRaises(Exception):
            d.allowed = True
        p = Policy("blocked", ())
        with self.assertRaises(Exception):
            p.ai_calls = "allowed"


class TestPublicDecisions(PolicyCase):
    def test_approval_and_call_permission_are_separate_concepts(self):
        # v1에서는 둘 다 켤 수 없지만 함수와 코드는 분리되어 있다.
        self.use_text(pol("blocked", ["acme"]))
        self.assertFalse(ai_policy.is_provider_approved("acme"))
        self.assertEqual(ai_policy.check_ai_call("acme"), Decision(False, "activation_denied"))

    def test_case_is_not_folded(self):
        self.assertEqual(ai_policy.check_ai_call("ACME"), Decision(False, "provider_invalid"))

    def test_require_blocks_with_code(self):
        with self.assertRaises(AiCallBlocked) as cm:
            ai_policy.require_ai_call("other")
        self.assertEqual(cm.exception.code, "calls_blocked")

    def test_policy_is_reread_each_call(self):
        path = Path(self.use_text(BLOCKED))
        self.assertEqual(ai_policy.check_ai_call("acme").code, "calls_blocked")
        path.write_text(ALLOWED_ACME, encoding="utf-8")
        self.assertEqual(ai_policy.check_ai_call("acme"), Decision(False, "activation_denied"))
        path.write_text("{", encoding="utf-8")
        self.assertEqual(ai_policy.check_ai_call("acme"), Decision(False, "policy_corrupt"))
        path.unlink()
        self.assertEqual(ai_policy.check_ai_call("acme"), Decision(False, "policy_missing"))


class TestExceptionContract(PolicyCase):
    def assertCoded(self, e):
        self.assertIn(e.code, ai_policy.CODES)
        text = repr(e) + str(e) + repr(e.args)
        self.assertNotIn("SECRET", text)
        self.assertIsNone(e.__cause__)
        self.assertIsNone(e.__context__)

    def test_read_failure_blocks_everywhere(self):
        with mock.patch.object(ai_policy, "_read_policy", side_effect=RuntimeError(SECRET)):
            self.assertEqual(ai_policy.check_ai_call("acme"), Decision(False, "policy_error"))
            self.assertFalse(ai_policy.is_provider_approved("acme"))
            with self.assertRaises(AiCallBlocked) as cm:
                ai_policy.require_ai_call("acme")
            self.assertEqual(cm.exception.code, "policy_error")
            self.assertCoded(cm.exception)
            with self.assertRaises(AiPolicyError) as cm2:
                ai_policy.load_policy()
            self.assertEqual(cm2.exception.code, "policy_error")
            self.assertCoded(cm2.exception)

    def test_loader_exception_is_coded(self):
        self.use_text(BLOCKED)
        with mock.patch("strict_json.load_path", side_effect=OSError(SECRET)):
            with self.assertRaises(AiPolicyError) as cm:
                ai_policy.load_policy()
            self.assertEqual(cm.exception.code, "policy_error")
            self.assertCoded(cm.exception)
            self.assertEqual(ai_policy.check_ai_call("acme"), Decision(False, "policy_error"))

    def test_validator_exception_is_coded_not_propagated(self):
        self.use_text(ALLOWED_ACME)
        with mock.patch.object(ai_policy, "validate_id", side_effect=RuntimeError(SECRET)):
            with self.assertRaises(AiPolicyError) as cm:
                ai_policy.load_policy()
            self.assertEqual(cm.exception.code, "policy_error")
            self.assertCoded(cm.exception)
            with self.assertRaises(AiPolicyError) as cm2:
                ai_policy.parse_policy({"schema_version": 1, "ai_calls": "allowed",
                                        "approved_providers": ["acme"]})
            self.assertCoded(cm2.exception)
            self.assertEqual(ai_policy.check_ai_call("acme"), Decision(False, "policy_error"))
            self.assertFalse(ai_policy.is_provider_approved("acme"))
            with self.assertRaises(AiCallBlocked) as cm3:
                ai_policy.require_ai_call("acme")
            self.assertEqual(cm3.exception.code, "policy_error")

    def test_parse_policy_errors_coded_without_chain(self):
        for data in (None, 5, [], {}, {"schema_version": 1}, "x",
                     {"schema_version": 1, "ai_calls": SECRET, "approved_providers": []},
                     {"schema_version": 1, "ai_calls": "allowed", "approved_providers": [SECRET]},
                     {"schema_version": 1, "ai_calls": "allowed", "approved_providers": ["acme"]}):
            with self.subTest(data=repr(data)[:30]):
                with self.assertRaises(AiPolicyError) as cm:
                    ai_policy.parse_policy(data)
                self.assertCoded(cm.exception)

    def test_unknown_code_is_normalized(self):
        def boom():
            raise AiPolicyError(SECRET)

        with mock.patch.object(ai_policy, "_read_policy", side_effect=lambda p: boom()):
            d = ai_policy.check_ai_call("acme")
        self.assertEqual(d, Decision(False, "policy_error"))

    def test_guarded_functions_do_not_chain_from_inner_error(self):
        self.use_text("{")
        with self.assertRaises(AiPolicyError) as cm:
            ai_policy.load_policy()
        self.assertEqual(cm.exception.code, "policy_corrupt")
        self.assertCoded(cm.exception)

    def test_activation_denied_error_is_clean(self):
        self.use_text(ALLOWED_ACME)
        with self.assertRaises(AiPolicyError) as cm:
            ai_policy.load_policy()
        self.assertEqual(cm.exception.code, "activation_denied")
        self.assertCoded(cm.exception)

    def test_objects_without_leaks_in_dataclass_errors(self):
        with self.assertRaises(AiPolicyError) as cm:
            Policy("allowed", (SECRET,))
        self.assertNotIn("SECRET", repr(cm.exception) + str(cm.exception))


class TestEnvCannotBypass(PolicyCase):
    ENV = {
        "AI_CALLS": "allowed", "AI_POLICY": "allowed", "ANTHROPIC_API_KEY": SECRET,
        "OPENAI_API_KEY": SECRET, "AI_ENABLED": "1", "ENABLE_AI": "true",
        "AI_POLICY_PATH": "/dev/null", "APPROVED_PROVIDERS": "anthropic,acme",
        "PYTHONSAFEPATH": "", "CI": "true",
    }

    def test_env_does_not_unblock(self):
        with mock.patch.dict(os.environ, self.ENV):
            self.assertFalse(ai_policy.check_ai_call("anthropic").allowed)
            self.assertFalse(ai_policy.check_ai_call("acme").allowed)
            self.assertFalse(ai_policy.is_provider_approved("acme"))
            self.assertEqual(ai_policy.load_policy(), Policy("blocked", ()))

    def test_env_does_not_redirect_policy_path(self):
        other = self.write(ALLOWED_ACME)
        env = dict(self.ENV, AI_POLICY_PATH=other, POLICY_PATH=other)
        with mock.patch.dict(os.environ, env):
            self.assertEqual(ai_policy.check_ai_call("acme").code, "calls_blocked")

    def test_env_does_not_rescue_missing_file(self):
        self.use(self.dir / "none.json")
        with mock.patch.dict(os.environ, self.ENV):
            d = ai_policy.check_ai_call("acme")
        self.assertEqual(d, Decision(False, "policy_missing"))

    def test_module_never_reads_environment(self):
        tree = ast.parse((ROOT / "ai_policy.py").read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute):
                self.assertNotIn(node.attr, ("environ", "getenv", "putenv", "environb"))
            if isinstance(node, ast.Name):
                self.assertNotIn(node.id, ("environ", "getenv", "getattr", "eval", "exec", "__import__"))
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and len(node.value) < 20:
                self.assertNotIn(node.value, ("environ", "getenv"))

    def test_no_override_parameters(self):
        for fn in (ai_policy.load_policy, ai_policy.check_ai_call, ai_policy.require_ai_call,
                   ai_policy.is_provider_approved):
            names = set(inspect.signature(fn).parameters)
            self.assertFalse(names & {"force", "override", "env", "allow", "bypass", "path"}, fn)


class TestNoLeak(PolicyCase):
    def test_errors_contain_only_fixed_codes(self):
        payloads = [
            '{"schema_version":1,"ai_calls":"%s","approved_providers":[]}' % SECRET,
            '{"schema_version":1,"ai_calls":"allowed","approved_providers":["%s"]}' % SECRET,
            '{"schema_version":1,"ai_calls":"allowed","approved_providers":["%s"]}' % ("qwen-" + SECRET),
            '{"%s":1}' % SECRET,
            '{"k":"%s","k":"x"}' % SECRET,
            SECRET,
            '{"schema_version":1,"ai_calls":"blocked","approved_providers":["%s' % SECRET,
        ]
        for i, t in enumerate(payloads):
            path = self.write(t, name="leak%d-%s.json" % (i, "dirsecret"))
            with self.subTest(i=i):
                with mock.patch.object(ai_policy, "POLICY_PATH", path):
                    with self.assertRaises(AiPolicyError) as cm:
                        ai_policy.load_policy()
                    e = cm.exception
                    self.assertIn(e.code, ai_policy.CODES)
                    text = repr(e) + str(e) + repr(e.args)
                    self.assertNotIn("SECRET", text)
                    self.assertNotIn("dirsecret", text)
                    self.assertNotIn(str(self.dir), text)
                    self.assertIsNone(e.__cause__)
                    self.assertIsNone(e.__context__)
                    d = ai_policy.check_ai_call(SECRET)
                    self.assertIn(d.code, ai_policy.CODES)
                    self.assertNotIn("SECRET", repr(d))
                    with self.assertRaises(AiCallBlocked) as cm2:
                        ai_policy.require_ai_call(SECRET)
                    self.assertNotIn("SECRET", repr(cm2.exception) + str(cm2.exception))

    def test_blocked_exception_has_no_input(self):
        with self.assertRaises(AiCallBlocked) as cm:
            ai_policy.require_ai_call(SECRET)
        self.assertNotIn("SECRET", repr(cm.exception) + str(cm.exception))
        self.assertEqual(cm.exception.code, "provider_invalid")
        self.assertIsNone(cm.exception.__cause__)

    def test_missing_path_not_in_error(self):
        self.use(self.dir / "very-secret-name.json")
        with self.assertRaises(AiPolicyError) as cm:
            ai_policy.load_policy()
        self.assertNotIn("very-secret-name", repr(cm.exception) + str(cm.exception))

    def test_codes_listed(self):
        for c in ("policy_missing", "policy_corrupt", "policy_schema", "provider_invalid",
                  "provider_excluded", "provider_gateway", "activation_denied",
                  "provider_not_approved", "calls_blocked", "policy_error"):
            self.assertIn(c, ai_policy.CODES)


class TestAiCallBlockedHierarchy(PolicyCase):
    def test_direct_exception_subclass(self):
        self.assertEqual(AiCallBlocked.__bases__, (Exception,))
        self.assertEqual(AiCallBlocked.__mro__[1:], (Exception, BaseException, object))

    def test_not_in_oserror_family(self):
        for base in (OSError, PermissionError, IOError, FileNotFoundError, ConnectionError,
                     TimeoutError):
            self.assertFalse(issubclass(AiCallBlocked, base), base)

    def test_not_other_error_families(self):
        for base in (ValueError, RuntimeError, LookupError, TypeError, KeyError, AiPolicyError):
            self.assertFalse(issubclass(AiCallBlocked, base), base)
        self.assertFalse(issubclass(AiPolicyError, AiCallBlocked))

    def test_not_a_backend_error(self):
        from backends import BackendError, BackendCallError, BackendUnavailable, UnknownBackend
        for base in (BackendError, BackendCallError, BackendUnavailable, UnknownBackend):
            self.assertFalse(issubclass(AiCallBlocked, base), base)

    def test_io_and_backend_style_handlers_do_not_swallow(self):
        for handlers in ((OSError,), (PermissionError,), (ValueError,), (RuntimeError,),
                         (OSError, ValueError, RuntimeError, LookupError, TypeError)):
            with self.subTest(handlers=handlers):
                with self.assertRaises(AiCallBlocked) as cm:
                    try:
                        ai_policy.require_ai_call("acme")
                    except handlers:
                        self.fail("handler swallowed AiCallBlocked")
                self.assertEqual(cm.exception.code, "calls_blocked")

    def test_broad_exception_handler_still_catches_documented(self):
        # 광범위 except Exception은 잡는다: 호출 지점이 가드를 try 밖 첫 동작에 둬야 하는 이유.
        self.assertTrue(issubclass(AiCallBlocked, Exception))
        self.assertFalse(issubclass(AiCallBlocked, KeyboardInterrupt))
        self.assertIn("try", AiCallBlocked.__doc__)
        self.assertIn("OSError", AiCallBlocked.__doc__)

    def test_fixed_code_only(self):
        e = AiCallBlocked("calls_blocked")
        self.assertEqual(e.code, "calls_blocked")
        self.assertEqual(e.args, ("calls_blocked",))
        self.assertIsNone(e.__cause__)
        self.assertIsNone(e.__context__)


class TestAiCallBlockedCodeSanitizing(PolicyCase):
    class StrSub(str):
        pass

    BAD = (SECRET, "sk-ant-" + "api03-" + "A" * 24, "", " ", "calls_blocked ", "CALLS_BLOCKED",
           "not_a_code", None, 5, 1.5, True, b"calls_blocked", ["calls_blocked"], ("calls_blocked",),
           {"a": 1}, object())

    def test_every_known_code_is_preserved(self):
        for code in ai_policy.CODES:
            e = AiCallBlocked(code)
            self.assertEqual(e.code, code)
            self.assertEqual(e.args, (code,))
            self.assertEqual(str(e), code)

    def test_unknown_or_non_string_codes_become_policy_error(self):
        for bad in self.BAD + (self.StrSub("calls_blocked"),):
            with self.subTest(bad=type(bad).__name__):
                e = AiCallBlocked(bad)
                self.assertEqual(e.code, "policy_error")
                self.assertEqual(e.args, ("policy_error",))
                text = repr(e) + str(e) + repr(e.args) + str(e.code)
                self.assertNotIn("SECRET", text)
                self.assertNotIn("sk-ant", text)

    def test_missing_argument_is_still_an_error(self):
        with self.assertRaises(TypeError):
            AiCallBlocked()

    def test_raised_exception_carries_only_sanitized_code(self):
        with self.assertRaises(AiCallBlocked) as cm:
            raise AiCallBlocked(SECRET)
        self.assertEqual(cm.exception.code, "policy_error")
        self.assertNotIn("SECRET", repr(cm.exception) + str(cm.exception))

    def test_public_guard_paths_still_use_real_codes(self):
        with self.assertRaises(AiCallBlocked) as cm:
            ai_policy.require_ai_call("acme")
        self.assertEqual(cm.exception.code, "calls_blocked")


class TestGuardNormalization(PolicyCase):
    """_guard가 모든 공개 진입점에서 알 수 없는 코드·예외를 policy_error로 정규화한다."""

    def assertNormalized(self, e):
        self.assertEqual(e.code, "policy_error")
        self.assertNotIn("SECRET", repr(e) + str(e) + repr(e.args))
        self.assertIsNone(e.__cause__)
        self.assertIsNone(e.__context__)

    def test_load_policy_normalizes_unknown_code(self):
        with mock.patch.object(ai_policy, "_read_policy", side_effect=AiPolicyError(SECRET)):
            with self.assertRaises(AiPolicyError) as cm:
                ai_policy.load_policy()
        self.assertNormalized(cm.exception)

    def test_load_policy_normalizes_foreign_exceptions(self):
        for exc in (RuntimeError(SECRET), OSError(SECRET), KeyError(SECRET), RecursionError(),
                    MemoryError(), UnicodeError(SECRET), ValueError(SECRET)):
            with self.subTest(exc=type(exc).__name__):
                with mock.patch.object(ai_policy, "_read_policy", side_effect=exc):
                    with self.assertRaises(AiPolicyError) as cm:
                        ai_policy.load_policy()
                self.assertNormalized(cm.exception)

    def test_parse_policy_normalizes_unknown_code_and_foreign_exceptions(self):
        data = {"schema_version": 1, "ai_calls": "blocked", "approved_providers": []}
        for exc in (AiPolicyError(SECRET), RuntimeError(SECRET), TypeError(SECRET)):
            with self.subTest(exc=type(exc).__name__):
                with mock.patch.object(ai_policy, "Policy", side_effect=exc):
                    with self.assertRaises(AiPolicyError) as cm:
                        ai_policy.parse_policy(data)
                self.assertNormalized(cm.exception)

    def test_known_codes_are_preserved(self):
        for code in ai_policy.CODES:
            with mock.patch.object(ai_policy, "_read_policy", side_effect=AiPolicyError(code)):
                with self.assertRaises(AiPolicyError) as cm:
                    ai_policy.load_policy()
            self.assertEqual(cm.exception.code, code)

    def test_public_decisions_normalize(self):
        with mock.patch.object(ai_policy, "_read_policy", side_effect=AiPolicyError(SECRET)):
            self.assertEqual(ai_policy.check_ai_call("acme"), Decision(False, "policy_error"))
            self.assertFalse(ai_policy.is_provider_approved("acme"))
            with self.assertRaises(AiCallBlocked) as cm:
                ai_policy.require_ai_call("acme")
        self.assertEqual(cm.exception.code, "policy_error")
        self.assertNotIn("SECRET", repr(cm.exception))

    def test_guard_does_not_swallow_base_exceptions(self):
        with mock.patch.object(ai_policy, "_read_policy", side_effect=KeyboardInterrupt()):
            with self.assertRaises(KeyboardInterrupt):
                ai_policy.load_policy()


class TestStrSubclassValues(PolicyCase):
    class Sub(str):
        pass

    def test_policy_ai_calls_str_subclass_rejected(self):
        for v in ("blocked", "allowed"):
            with self.assertRaises(AiPolicyError) as cm:
                Policy(self.Sub(v), ())
            self.assertEqual(cm.exception.code, "policy_schema")

    def test_policy_providers_str_subclass_rejected(self):
        with self.assertRaises(AiPolicyError) as cm:
            Policy("blocked", (self.Sub("acme"),))
        self.assertEqual(cm.exception.code, "provider_invalid")

    def test_validate_fields_rejects_str_subclass_ai_calls(self):
        with self.assertRaises(AiPolicyError):
            ai_policy._validate_fields(self.Sub("blocked"), ())
        with self.assertRaises(AiPolicyError):
            ai_policy._validate_fields(None, ())

    def test_parse_policy_with_subclass_values_rejected(self):
        for data in (
            {"schema_version": 1, "ai_calls": self.Sub("blocked"), "approved_providers": []},
            {"schema_version": 1, "ai_calls": "blocked", "approved_providers": [self.Sub("acme")]},
        ):
            with self.assertRaises(AiPolicyError):
                ai_policy.parse_policy(data)

    def test_tampered_policy_with_subclass_rejected_by_decide(self):
        p = Policy("blocked", ())
        object.__setattr__(p, "ai_calls", self.Sub("blocked"))
        with self.assertRaises(AiPolicyError):
            ai_policy._decide("acme", p)


class TestShortTokens(PolicyCase):
    SHORT = ("kimi", "glm", "yi", "ernie", "abab", "qwq", "qvq", "wanx", "zai", "kling",
             "vidu", "mimo")

    def test_each_short_token_excluded_exact(self):
        for tok in self.SHORT:
            with self.subTest(tok=tok):
                self.assertIn(tok, ai_policy.EXCLUDED_TOKENS)
                self.assertNotIn(tok, ai_policy.LONG_ROOTS)
                self.assertTrue(ai_policy._excluded(tok))
                self.assertTrue(ai_policy._excluded(tok.upper()))
                with self.assertRaises(AiPolicyError) as cm:
                    ai_policy._check_provider_id(tok)
                self.assertEqual(cm.exception.code, "provider_excluded")
                self.assertEqual(ai_policy.check_ai_call(tok), Decision(False, "provider_excluded"))

    def test_each_short_token_excluded_in_file(self):
        for i, tok in enumerate(self.SHORT):
            with self.subTest(tok=tok):
                self.use_text(pol("blocked", [tok]), "st%d.json" % i)
                with self.assertRaises(AiPolicyError) as cm:
                    ai_policy.load_policy()
                self.assertEqual(cm.exception.code, "provider_excluded")

    def test_short_tokens_do_not_match_as_prefix_or_suffix(self):
        for tok in self.SHORT:
            with self.subTest(tok=tok):
                for name in (tok + "x", "x" + tok, tok + "max", tok + "pro", tok + "ai",
                             tok + "ish", "not" + tok):
                    self.assertFalse(ai_policy._excluded(name), name)

    def test_short_tokens_still_match_with_separators_and_versions(self):
        for tok in self.SHORT:
            for name in (tok + "_x", "x_" + tok, tok + "2", tok + "_v2", tok.upper() + "-1"):
                with self.subTest(name=name):
                    self.assertTrue(ai_policy._excluded(name))

    def test_removing_a_short_token_would_be_detected(self):
        # 목록 자체를 고정: 각 짧은 토큰이 정확 일치 집합에 있어야 한다.
        required = {"kimi", "glm", "yi", "ernie", "abab", "qwq", "qvq", "wanx", "zai", "kling",
                    "vidu", "mimo"}
        self.assertLessEqual(required, ai_policy.EXCLUDED_TOKENS)


class TestChineseAliasCoverage(PolicyCase):
    # 이전 리뷰(M1)에서 통과했던 이름들 중 구별력이 높은 것
    NEW_EXCLUDED = (
        "qwq", "qvq", "qwq_32b", "wanx", "wanxiang", "modelscope", "cosyvoice", "sensevoice",
        "januspro", "janus_pro", "cogview", "cogvideo", "cogvideox",
        "codegeex", "codegeex4", "cogvlm", "cogagent", "z_ai", "zai", "pangu", "pangu_alpha",
        "huawei", "huawei_cloud", "xinghuo", "mimo", "xiaomi", "xiaomi_mimo", "longcat",
        "meituan", "ant_group", "antgroup", "antgroup_ling", "internvl", "intern_vl", "internvl2",
        "openbmb", "minicpm", "minicpm_v", "seedream", "seedance", "seed_oss", "seededit",
        "kling", "kling_ai", "kuaishou", "hailuo", "hailuo_ai", "vidu", "megvii",
        "siliconflow", "silicon_flow", "thudm", "inclusionai", "inclusion_ai",
    )
    GENERIC_WORDS_STAY_CLEAN = (
        "seed", "seed_data", "seeded", "seeds", "wan", "wan_network", "wander", "janus",
        "janus_graph", "ling", "ring", "ringtone", "step", "steps", "spark", "spark_streaming",
        "ant", "ant_colony", "antelope", "mimosa", "viduals", "klingon", "zaire", "pangolin",
        "huaweii", "xiaomiish", "cogent", "cogito", "codegen", "minicap", "kingdom",
    )

    def test_new_aliases_excluded(self):
        for name in self.NEW_EXCLUDED:
            with self.subTest(name=name):
                self.assertTrue(ai_policy._excluded(name))
                self.assertEqual(ai_policy.check_ai_call(name), Decision(False, "provider_excluded"))

    def test_generic_words_not_blocked(self):
        for name in self.GENERIC_WORDS_STAY_CLEAN:
            with self.subTest(name=name):
                self.assertFalse(ai_policy._excluded(name))
                self.assertEqual(ai_policy.check_ai_call(name), Decision(False, "calls_blocked"))

    def test_generic_words_not_in_exclusion_sets(self):
        for word in ("seed", "wan", "janus", "ling", "ring", "step", "spark", "ant"):
            self.assertNotIn(word, ai_policy.EXCLUDED_TOKENS)
            self.assertNotIn(word, ai_policy.LONG_ROOTS)

    def test_new_aliases_rejected_in_policy_files(self):
        for i, name in enumerate(self.NEW_EXCLUDED):
            with self.subTest(name=name):
                self.use_text(pol("allowed", [name]), "n%d.json" % i)
                with self.assertRaises(AiPolicyError) as cm:
                    ai_policy.load_policy()
                self.assertEqual(cm.exception.code, "provider_excluded")

    def test_denylist_is_documented_as_secondary(self):
        doc = ai_policy.__doc__
        self.assertIn("보조 차단", doc)
        self.assertIn("allowlist 승인 절차", doc)


class TestGatewayExpansion(PolicyCase):
    NEW_GATEWAYS = (
        "cloudflare", "cloudflare_workers", "github_models", "githubmodels", "databricks",
        "cerebras", "sambanova", "novita", "novita_ai", "hyperbolic", "lepton", "nebius",
        "snowflake", "watsonx", "ibm_watsonx", "oci", "poe", "perplexity", "aws", "amazon",
        "amazon_bedrock", "nvidia", "nvidia_nim", "build_nvidia", "Nebius", "NOVITA",
    )
    NOT_GATEWAYS = ("github", "github_actions", "models", "nebula", "amazonian", "novitas",
                    "snowflakes", "ociology", "poetry", "awsome", "nvidiax")

    def test_new_gateways_rejected(self):
        for name in self.NEW_GATEWAYS:
            with self.subTest(name=name):
                with self.assertRaises(AiPolicyError) as cm:
                    ai_policy._check_provider_id(name)
                self.assertIn(cm.exception.code, ("provider_gateway",))
                self.assertEqual(ai_policy.check_ai_call(name), Decision(False, "provider_gateway"))

    def test_gateway_names_not_overmatched(self):
        for name in self.NOT_GATEWAYS:
            with self.subTest(name=name):
                self.assertFalse(ai_policy._is_gateway(name))

    def test_new_gateways_rejected_in_policy_files(self):
        for i, name in enumerate(self.NEW_GATEWAYS):
            with self.subTest(name=name):
                self.use_text(pol("allowed", [name]), "gw%d.json" % i)
                with self.assertRaises(AiPolicyError) as cm:
                    ai_policy.load_policy()
                self.assertEqual(cm.exception.code, "provider_gateway")

    def test_gateway_list_is_secondary_and_v1_blocks_everything(self):
        for name in ("acme", "anthropic", "openai", "mistral"):
            self.assertFalse(ai_policy.check_ai_call(name).allowed)


class TestReservedCodes(PolicyCase):
    def test_provider_not_approved_is_reserved_for_v2(self):
        self.assertEqual(ai_policy.RESERVED_CODES, ("provider_not_approved",))
        self.assertIn("provider_not_approved", ai_policy.CODES)
        self.assertIn("v2 예약", ai_policy.__doc__)

    def test_reserved_code_is_never_emitted_in_v1(self):
        names = ("acme", "anthropic", "openai", "qwen", "openrouter", "x" * 50, "A", "", None, 5)
        seen = set()
        for text in (BLOCKED, ALLOWED_ACME, pol("allowed", []), pol("blocked", ["acme"]), "{", ""):
            self.use_text(text)
            for n in names:
                seen.add(ai_policy.check_ai_call(n).code)
                try:
                    ai_policy.require_ai_call(n)
                except AiCallBlocked as e:
                    seen.add(e.code)
            try:
                ai_policy.load_policy()
            except AiPolicyError as e:
                seen.add(e.code)
        self.assertNotIn("provider_not_approved", seen)
        self.assertLessEqual(seen, set(ai_policy.CODES) - set(ai_policy.RESERVED_CODES))

    def test_v1_has_no_allow_path_after_changes(self):
        # 승인·실행 허용 경로가 추가되지 않았음: 허용 Decision을 만드는 코드가 없다.
        src = (ROOT / "ai_policy.py").read_text(encoding="utf-8")
        self.assertNotIn("Decision(True", src)
        self.assertNotIn("allowed=True", src)
        self.assertEqual(ai_policy.load_policy(), Policy("blocked", ()))


class TestSourceHygiene(PolicyCase):
    def test_imports_only_stdlib_and_p5_1(self):
        tree = ast.parse((ROOT / "ai_policy.py").read_text(encoding="utf-8"))
        mods = set()
        for n in ast.walk(tree):
            if isinstance(n, ast.Import):
                mods |= {a.name.split(".")[0] for a in n.names}
            elif isinstance(n, ast.ImportFrom):
                mods.add(n.module.split(".")[0])
        self.assertEqual(mods, {"__future__", "functools", "os", "re", "unicodedata",
                                "dataclasses", "strict_json", "public_validation"})

    def test_no_network_or_ai_names(self):
        src = (ROOT / "ai_policy.py").read_text(encoding="utf-8")
        for bad in ("socket", "urllib", "requests", "http.client", "subprocess", "import anthropic",
                    "import openai", "import backends"):
            self.assertNotIn(bad, src)

    def test_policy_file_is_one_line_lf_utf8(self):
        raw = (ROOT / "ops" / "ai_policy.json").read_bytes()
        self.assertNotIn(b"\r", raw)
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
        raw.decode("utf-8")

    def test_files_have_no_secrets(self):
        for f in (ROOT / "ai_policy.py", ROOT / "ops" / "ai_policy.json", Path(__file__)):
            t = f.read_text(encoding="utf-8")
            self.assertNotIn("sk-ant-" + "api", t)
            self.assertNotIn("AK" + "IA", t)

    def test_no_hidden_characters_in_sources(self):
        bad = set(range(0x200B, 0x2010)) | {0xFEFF, 0x202A, 0x202B, 0x202C, 0x202D, 0x202E,
                                             0x2066, 0x2067, 0x2068, 0x2069}
        for f in (ROOT / "ai_policy.py", Path(__file__)):
            t = f.read_text(encoding="utf-8")
            self.assertFalse([c for c in t if ord(c) in bad], f.name)
            self.assertFalse([c for c in t if 0xFF00 <= ord(c) <= 0xFFEF], f.name)


if __name__ == "__main__":
    unittest.main()
