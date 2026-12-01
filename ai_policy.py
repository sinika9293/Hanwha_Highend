"""AI 호출 정책 (fail-closed).

`ops/ai_policy.json`을 `strict_json`으로 읽어 검증한다. 정책 파일 누락·손상·알 수 없는
값·미승인 공급자는 모두 차단이다. 환경변수·인자로 차단을 해제할 수 없다(환경은 읽지 않는다).
오류·판정에는 고정 코드만 담고 경로·키·입력값·예외 체인은 담지 않는다.
표준 라이브러리와 P5-1 모듈(`strict_json`, `public_validation`)만 사용한다.

공개 판정 함수(`check_ai_call`, `require_ai_call`, `is_provider_approved`)는 정책 객체나
경로를 인자로 받지 않는다. 항상 모듈의 고정 `POLICY_PATH`를 다시 읽어 검증한 결과만 쓴다.
공급자 인자는 정확히 `str`이어야 한다(서브클래스·bytes·None 등은 `provider_invalid`).

schema v1의 범위 (현재)
-----------------------
v1은 공급자 단위 승인(`approved_providers`)만 표현할 수 있고 모델 단위 승인을 표현하지 못한다.
공급자 승인은 그 공급자가 제공하는 모든 모델의 승인이 되므로, 모델 통제 없이 공급자를 켜면
제외 대상 모델이 섞여 들어올 수 있다. 따라서 v1에서는 **어떤 활성화도 허용하지 않는다**:
`ai_calls`는 `blocked`, `approved_providers`는 빈 목록이어야 하며, 그 외 값은 형식이 맞아도
`activation_denied`로 거부한다. 결과적으로 v1에서는 모든 AI 호출이 차단된다.

게이트웨이·집합형 공급자(`GATEWAY_TOKENS`: openrouter, bedrock, together, fireworks,
huggingface, ollama 등)는 다른 조직의 모델을 중계하므로 v2 모델 통제 전까지 승인 대상이 될 수
없으며 `provider_gateway`로 거부한다.

schema v2 설계 (미구현, 문서화만)
--------------------------------
- 키: `schema_version: 2`, `ai_calls`, `approved_providers`, `approved_models`.
- `approved_models`는 `{provider_id: [model_id, ...]}` 형태이며, `approved_providers`에 있는
  공급자만 키로 쓸 수 있고, 모델 목록이 비어 있으면 그 공급자의 호출은 모두 차단한다.
- 호출 가드는 공급자 ID와 **모델 ID를 함께** 받아 둘 다 검증한다: 공급자 승인 + 모델 승인 +
  `ai_calls == "allowed"` 모두 충족할 때만 허용한다. 모델 ID에도 제외 규칙(아래)을 적용한다.
- 게이트웨이형 공급자는 v2에서도 모델 통제(모델 ID 정확 일치 목록)가 구현·검증된 뒤에만 승인한다.
- v1 파일은 v2 로더에서 계속 전면 차단으로 해석한다(활성화 불가).

제외 목록(중국계 AI 등)의 한계
-----------------------------
이름 기반 denylist는 본질적으로 불완전하다. 알려진 별칭만 잡으며 `qw3n`이나 `aliqwen` 같은
임의 변형은 못 잡는다. 1차 차단은 어디까지나 빈 `approved_providers`(allowlist)이며, 공급자·
모델을 승인할 때는 소유 국가·운영사를 PR 리뷰에서 직접 확인해야 한다. 식별 규칙:
- 영문·숫자 토큰 단위 정확 일치(`EXCLUDED_TOKENS`). 짧은 토큰(kimi, glm, yi, ernie, abab)은
  정확 일치만 쓴다(`kimiko`, `englm`, `ernest`는 통과).
- 일반 단어와 겹치는 이름(seed, wan, janus, ling, ring, step, spark, ant 등)은 단독으로
  차단하지 않는다. 구별되는 정확한 이름(seedream, wanx, januspro, antgroup 등)만 정확 일치로 둔다.
  이 목록은 모두 보조 차단이며, 향후 승인의 유일한 근거는 allowlist 승인 절차다.
- `provider_not_approved`는 v2 예약 코드(`RESERVED_CODES`)다. v1에는 허용 경로가 없어 발생하지 않는다.
- `AiCallBlocked`는 `Exception`의 직접 하위 클래스이며 `OSError` 계열이 아니다.
- 긴 식별자(`LONG_ROOTS`)는 결합형도 탐지한다: 뿌리 뒤의 나머지가 전부 알려진 모델·제품 접미사
  (`SUFFIX_WORDS`), 다른 뿌리, 버전 표기(`r1`, `v3`, 숫자)로만 구성될 때만 제외한다
  (`qwenmax`, `deepseekr1`, `alibabaqwen`). 무조건 startswith가 아니므로 `qwenless`,
  `alibabaish`는 통과한다.
"""

from __future__ import annotations

import functools
import os
import re
import unicodedata
from dataclasses import dataclass

import strict_json
from public_validation import ValidationError, validate_id

POLICY_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ops", "ai_policy.json")

SCHEMA_VERSION = 1
AI_CALLS_VALUES = ("blocked", "allowed")
MAX_PROVIDERS = 32

# 긴 식별자: 결합형 변형(qwenmax 등)도 탐지한다. 구별력이 높은 이름만 둔다.
LONG_ROOTS = frozenset({
    "qwen", "qianwen", "deepseek", "moonshot", "baichuan", "hunyuan", "doubao", "tongyi",
    "alibaba", "minimax", "zhipu", "wenxin", "baidu", "bytedance", "tencent", "dashscope",
    "volcengine", "sensetime", "iflytek", "xunfei", "stepfun", "skywork", "internlm",
    # P5-2B-1 보강: 모델·제품·계열사 이름
    "modelscope", "siliconflow", "huawei", "xiaomi", "kuaishou", "meituan", "openbmb",
    "minicpm", "megvii", "cosyvoice", "sensevoice", "codegeex", "cogview", "cogvideo",
    "internvl", "xinghuo", "hailuo", "pangu", "thudm", "inclusionai",
})

# 전면 제외 대상(중국계 AI 및 Qwen 계열). 승인 목록에 있어도 거부한다. 불완전할 수 있음.
# 짧은 토큰(kimi, glm, yi, ernie, abab 등)과 일반 단어와 겹칠 수 있는 이름은 정확 일치만 쓴다.
# `seed`, `wan`, `janus`, `ling`, `ring`, `step`, `spark`, `ant`는 일반 단어라 단독으로 차단하지
# 않는다: 구별되는 정확한 이름(seedream, wanx, januspro, antgroup 등)만 둔다.
EXCLUDED_TOKENS = frozenset(LONG_ROOTS | {
    "tongyiqianwen", "aliyun", "bailian", "kimi", "zhipuai", "glm", "chatglm", "abab",
    "ernie", "yiyan", "qianfan", "doubao", "hunyuan", "sensenova", "sensechat", "sparkdesk",
    "01ai", "yi",
    # P5-2B-1 보강 (정확 일치)
    "qwq", "qvq", "wanx", "wanxiang", "zai", "kling", "vidu", "mimo", "longcat", "cogvlm",
    "cogagent", "cogvideox", "seedream", "seedance", "seededit", "seedoss", "januspro", "antgroup",
})

# 뿌리 뒤에 붙을 수 있는 알려진 모델·제품 접미사.
SUFFIX_WORDS = frozenset({
    "max", "plus", "turbo", "flash", "long", "vl", "lm", "coder", "code", "math", "audio",
    "omni", "chat", "base", "instruct", "bot", "ai", "cloud", "pro", "lite", "mini", "large",
    "small", "medium", "xl", "next", "vision", "image", "video", "embedding", "embed",
    "reasoner", "reasoning", "think", "thinking", "lingma", "api", "studio", "open", "latest",
    "preview", "speech", "tts", "asr", "translate", "agent", "dev", "edge", "tiny", "ultra",
    "nano", "distill", "moe", "text", "kimi", "glm", "ernie",
})

# 게이트웨이·집합형 공급자: v2 모델 통제 전까지 승인 금지(토큰 정확 일치).
GATEWAY_TOKENS = frozenset({
    "openrouter", "bedrock", "together", "togetherai", "fireworks", "fireworksai",
    "huggingface", "hf", "ollama", "lmstudio", "replicate", "litellm", "groq", "anyscale",
    "deepinfra", "sagemaker", "vertex", "azure", "vllm", "modal", "nim",
    # P5-2B-1 보강: 다른 조직의 모델을 중계·호스팅하는 서비스
    "cloudflare", "githubmodels", "databricks", "cerebras", "sambanova", "novita",
    "hyperbolic", "lepton", "nebius", "snowflake", "watsonx", "oci", "poe", "perplexity",
    "aws", "amazon", "nvidia",
})

_MAX_JOIN = 4  # 구분자로 쪼개진 별칭(q_wen, chat_glm)을 잡기 위해 이어 붙이는 최대 토큰 수
_MAX_AFFIX_LEN = 64  # 결합형 검사 대상 길이 상한(초과 문자열은 어차피 id 형식에서 거부)
_TOKEN_RE = re.compile(r"[a-z]+|[0-9]+")
_REMAINDER_WORDS = sorted(SUFFIX_WORDS | LONG_ROOTS, key=len, reverse=True)
_REMAINDER_RE = re.compile(
    "(?:%s|[a-z][0-9]+|[0-9]+)+" % "|".join(re.escape(w) for w in _REMAINDER_WORDS)
)

CODES = (
    "policy_missing",
    "policy_corrupt",
    "policy_schema",
    "provider_invalid",
    "provider_excluded",
    "provider_gateway",
    "activation_denied",
    "provider_not_approved",
    "calls_blocked",
    "policy_error",
)

# v2 예약 코드: v1에는 허용 경로가 없어 발생하지 않는다. v2에서 공급자·모델 승인 판정이 생길 때 쓴다.
RESERVED_CODES = ("provider_not_approved",)


class AiPolicyError(ValueError):
    """고정 코드만 담는 정책 오류."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class AiCallBlocked(Exception):
    """AI 호출 차단. 고정 코드만 담는다.

    `Exception`의 직접 하위 클래스다. `OSError`/`PermissionError`(파일·네트워크 오류 처리),
    `ValueError`(`AiPolicyError`), `RuntimeError`(백엔드 오류 계열)에서 일부러 분리했다: 입출력
    오류 처리나 백엔드 오류 변환이 차단을 삼키거나 다른 오류로 바꾸지 못하게 한다. 광범위한
    `except Exception`은 여전히 이 예외를 잡으므로 호출 지점은 가드를 `try` 밖 첫 동작에 둬야 한다.
    """

    def __init__(self, code):
        # 고정 코드(CODES)만 허용한다: 비문자열·알 수 없는 값(키·임의 문자열 등)은 policy_error로 치환한다.
        safe = code if type(code) is str and code in CODES else "policy_error"
        super().__init__(safe)
        self.code = safe


@dataclass(frozen=True)
class Decision:
    allowed: bool
    code: str  # 허용이면 "ok"


# ---------------------------------------------------------------------------
# 공급자 식별
# ---------------------------------------------------------------------------


def _tokens(value: str) -> list:
    """NFKC·소문자 정규화 후 영문/숫자 토큰으로 분해한다(`_`, `-`, 비가시 문자는 구분자)."""
    norm = unicodedata.normalize("NFKC", value).lower()
    return _TOKEN_RE.findall(norm)


def _candidates(value: str):
    """토큰과 인접 토큰(최대 _MAX_JOIN개)을 이어 붙인 후보 문자열."""
    toks = _tokens(value)
    for i in range(len(toks)):
        for j in range(i + 1, min(len(toks), i + _MAX_JOIN) + 1):
            yield "".join(toks[i:j])


def _is_compound_of_root(cand: str) -> bool:
    """뿌리 + (알려진 접미사·다른 뿌리·버전 표기)만으로 이루어진 결합형인가."""
    if len(cand) > _MAX_AFFIX_LEN:
        return False
    for root in LONG_ROOTS:
        if len(cand) > len(root) and cand.startswith(root):
            if _REMAINDER_RE.fullmatch(cand, len(root)):
                return True
    return False


def _excluded(provider: str) -> bool:
    for cand in _candidates(provider):
        if cand in EXCLUDED_TOKENS or _is_compound_of_root(cand):
            return True
    return False


def _is_gateway(provider: str) -> bool:
    return any(cand in GATEWAY_TOKENS for cand in _candidates(provider))


def _check_provider_id(value) -> str:
    if type(value) is not str:
        raise AiPolicyError("provider_invalid")
    # 제외·게이트웨이는 형식 검증보다 먼저 본다(대소문자·구분자·전각 변형도 같은 코드).
    if _excluded(value):
        raise AiPolicyError("provider_excluded")
    if _is_gateway(value):
        raise AiPolicyError("provider_gateway")
    try:
        return validate_id(value)
    except ValidationError:
        raise AiPolicyError("provider_invalid") from None


# ---------------------------------------------------------------------------
# 정책 객체
# ---------------------------------------------------------------------------


def _validate_fields(ai_calls, providers) -> tuple:
    """형식 검증만 한다(활성화 허용 여부는 `_enforce_v1`)."""
    if type(ai_calls) is not str or ai_calls not in AI_CALLS_VALUES:
        raise AiPolicyError("policy_schema")
    if type(providers) is not tuple or len(providers) > MAX_PROVIDERS:
        raise AiPolicyError("policy_schema")
    ids = tuple(_check_provider_id(p) for p in providers)
    if ids != providers or len(set(ids)) != len(ids):
        raise AiPolicyError("policy_schema")
    return ids


def _enforce_v1(ai_calls, providers) -> None:
    """schema v1: 모델 통제가 없으므로 어떤 활성화도 허용하지 않는다."""
    if ai_calls != "blocked" or providers:
        raise AiPolicyError("activation_denied")


@dataclass(frozen=True)
class Policy:
    """형식 검증된 정책. 생성 시 항상 검증하며, 잘못된 값이면 AiPolicyError."""

    ai_calls: str
    approved_providers: tuple

    def __post_init__(self):
        _validate_fields(self.ai_calls, self.approved_providers)


def _guard(fn):
    """예외를 고정 AiPolicyError로 통일한다. 새 예외는 except 밖에서 던져 체인을 남기지 않는다."""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        code = "policy_error"
        try:
            return fn(*args, **kwargs)
        except AiPolicyError as e:
            code = e.code if e.code in CODES else "policy_error"
        except Exception:
            code = "policy_error"
        raise AiPolicyError(code)

    return wrapper


@_guard
def parse_policy(data) -> Policy:
    """이미 파싱된 객체를 검증한다. 형식 위반은 policy_schema 등, 활성화 시도는 activation_denied."""
    if not isinstance(data, dict):
        raise AiPolicyError("policy_schema")
    if set(data) != {"schema_version", "ai_calls", "approved_providers"}:
        raise AiPolicyError("policy_schema")
    ver = data["schema_version"]
    if type(ver) is not int or ver != SCHEMA_VERSION:
        raise AiPolicyError("policy_schema")
    provs = data["approved_providers"]
    if type(provs) is not list:
        raise AiPolicyError("policy_schema")
    policy = Policy(ai_calls=data["ai_calls"], approved_providers=tuple(provs))
    _enforce_v1(policy.ai_calls, policy.approved_providers)
    return policy


def _read_policy(path) -> Policy:
    if not os.path.isfile(path):
        raise AiPolicyError("policy_missing")
    try:
        data = strict_json.load_path(path)
    except strict_json.StrictJsonError:
        raise AiPolicyError("policy_corrupt") from None
    return parse_policy(data)


@_guard
def load_policy() -> Policy:
    """고정 `POLICY_PATH`의 정책을 읽어 검증한다. 경로·환경변수 인자는 없다."""
    return _read_policy(POLICY_PATH)


# ---------------------------------------------------------------------------
# 판정 (내부 순수 함수는 검증된 Policy만 처리)
# ---------------------------------------------------------------------------


def _decide(provider, policy) -> Decision:
    if type(policy) is not Policy:
        raise AiPolicyError("policy_schema")
    _validate_fields(policy.ai_calls, policy.approved_providers)  # 위조·변조 객체 재검증
    try:
        _check_provider_id(provider)
    except AiPolicyError as e:
        return Decision(False, e.code)
    if policy.ai_calls == "blocked" and not policy.approved_providers:
        return Decision(False, "calls_blocked")
    # v1에는 활성화 경로가 없다: 형식이 맞아도 허용하지 않는다(모델 통제 없음).
    return Decision(False, "activation_denied")


def check_ai_call(provider) -> Decision:
    """정책 파일을 다시 읽어 판정한다. 예외를 던지지 않으며 실패는 모두 차단."""
    if type(provider) is not str:
        return Decision(False, "provider_invalid")
    code = "policy_error"
    try:
        return _decide(provider, _read_policy(POLICY_PATH))
    except AiPolicyError as e:
        code = e.code if e.code in CODES else "policy_error"
    except Exception:
        code = "policy_error"
    return Decision(False, code)


def require_ai_call(provider) -> None:
    """호출 지점 가드. 허용이 아니면 AiCallBlocked(고정 코드만). v1에서는 항상 차단."""
    d = check_ai_call(provider)
    if not d.allowed:
        raise AiCallBlocked(d.code)


def is_provider_approved(provider) -> bool:
    """공급자 승인 여부. v1은 승인을 허용하지 않으므로 항상 False. 모든 실패도 False."""
    if type(provider) is not str:
        return False
    try:
        policy = _read_policy(POLICY_PATH)
        _validate_fields(policy.ai_calls, policy.approved_providers)
        return _check_provider_id(provider) in policy.approved_providers
    except Exception:
        return False
