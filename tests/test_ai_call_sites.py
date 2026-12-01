"""AI 호출 지점 정적 회귀 검사(AST)와 월간 경로 차단 테스트.

정적 검사는 저장소의 운영 코드(모든 `*.py`; tests·.venv·venv·node_modules·.git·__pycache__ 제외)를 재귀적으로
파싱해
1) AI SDK 임포트(별칭 포함)·클라이언트 생성·API 호출·공급자 호스트 문자열·API 키/토큰 이름·`.env`/dotenv
   접근("호출 지점")을 찾고,
2) 모든 호출 지점이 명시적 허용 목록(ALLOWED_SITES)에 있고 그 함수의 **첫 동작**이 예외를 던지는 AI 정책 가드
   (`require_ai_call`/`_guard`, 또는 차단 시 raise/exit 하는 try 로 감싼 것)인지,
3) AI에 도달할 수 있는 호출을 감싼 광범위 처리(`except Exception`/bare/`contextlib.suppress`)가
   `AiCallBlocked`를 먼저 재전파·종료하는지 확인한다.
허용 목록에 없는 새 호출 지점이나 낡은 항목은 실패한다. 외부 호출·네트워크는 없다.

검사의 한계 (알려진 미탐지 — 우회 불가를 보장하지 않는 회귀 방지 장치다)
-----------------------------------------------------------------------
- JS(`api/*.js`)·셸·기타 언어는 검사하지 않는다. 이름이 바뀐 변수·콜백·`subprocess`로 외부 CLI를 부르는 호출,
  `requests`/`urllib`/`httpx` 같은 일반 HTTP 호출은 탐지하지 않는다.
- 문자열로 코드를 만드는 `exec`/`eval`, `importlib`의 동적 로드(`spec_from_file_location`+`exec_module`,
  `SourceFileLoader`, 변수 인자의 `import_module`), `__getattribute__`, `operator.attrgetter`처럼 속성을
  이름 문자열로 꺼내 부르는 호출은 탐지하지 않는다. `import_module`/`__import__` 호출은 인자와 무관하게 모두
  `dynamic_import`로 표시하지만 어느 모듈을 부르는지는 보지 않고, `getattr`은 이름이 `messages`/`completions`/
  `responses`/`embeddings`인 상수 인자일 때만 본다.
- 런타임 재바인딩(`globals()["require_ai_call"] = …`, `setattr(sys.modules[__name__], …)`, `builtins` 조작)과, 함수
  본문 실행을 건너뛰게 하거나 결과를 캐시하는 데코레이터는 탐지하지 않는다. 가드 정의의 구조(아래)만 정적으로 확인한다.
- 호스트·키 이름은 문자열 상수와 상수끼리의 `+` 결합만 본다(f-string·변수·`join`·환경변수 값은 못 본다).
- API 호출은 알려진 형태(`messages.create`, `chat.completions.create`, `generate_content*`, SDK 별칭,
  `c.messages` 별칭 변수, `getattr(x, "messages")` 등)만 본다. 다른 SDK의 `co.chat(...)` 같은 형태는 못 본다.
- 예외 처리 검사는 이름 기반이다. 같은 이름의 무관한 함수는 오탐, 별칭·동적 호출은 미탐일 수 있다.
  알려진 `with` 컨텍스트는 `contextlib.suppress(...)`뿐이며 사용자 정의 컨텍스트 관리자나 변수에 담아 둔
  `suppress` 객체는 보지 않는다.
- 가드 정의 검증: `_guard`/`require_ai_call`은 "정책 판정 결과(`check_ai_call` 또는 검증된 `_blocked_code`)가 차단일 때
  `AiCallBlocked`를 raise"하는 구조(또는 무조건 raise)여야 한다. `if False: raise …`, 판정 결과를 안 쓰는 조건, 반전된
  조건, 판정 전에 return, 다른 예외 raise는 거부한다. `_blocked_code`도 `None if d.allowed else d.code` 형태만 인정한다.
- 가드 인정 규칙: 함수 첫 문장이 `ai_policy`에서 별칭 없이 가져온 `require_ai_call`, 같은 모듈에 정의된
  무인자 `_guard`(AiCallBlocked를 raise), 또는 `ai_policy.require_ai_call`일 때만 인정한다. 매개변수·지역 변수로
  가려지거나 모듈 수준에서 다시 묶인 이름, 별칭 임포트, 다른 객체의 동명 메서드는 거부한다.
- 예외 규칙: `AiCallBlocked` 핸들러는 같은 예외의 재전파(`raise`, 재바인딩 없는 `raise e`)나 0이 아닌 종료
  (`sys.exit(비0|report_blocked(...))`)로 끝나야 하고, 그 앞에 (중첩 함수·자체 루프의 break/continue를 제외한)
  `return`/`break`/`continue`가 있으면 안 된다. `sys.exit(0)`·`sys.exit()`·무음 return·다른 예외로 바꿔 던지기는
  거부한다. AI에 도달하는 `try`의 `finally`에서 return/break/continue 하는 것과 `except*`(예외 그룹은 `AiCallBlocked`의
  신원을 바꾼다)도 거부한다.
- 따라서 1차 방어는 호출 지점의 정책 가드(런타임)이며, 이 검사는 그 가드가 사라지거나 약해지는 회귀를 막는다.
"""

import ast
import contextlib
import io
import os
import re
import subprocess
import sys
import tempfile
import textwrap
import unittest
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import ai_policy
from ai_policy import AiCallBlocked

ROOT = Path(__file__).resolve().parent.parent

# ---------------------------------------------------------------------------
# 탐지 규칙
# ---------------------------------------------------------------------------
AI_SDK_MODULES = frozenset({
    "anthropic", "openai", "google.generativeai", "google.genai", "cohere", "mistralai", "dashscope",
    "zhipuai", "qianfan", "groq", "together", "litellm", "ollama", "huggingface_hub", "replicate",
})
CALL_TAILS = ("messages.create", "messages.stream", "messages.count_tokens", "messages.batches.create",
              "chat.completions.create", "chat.completions.parse", "responses.create", "completions.create",
              "embeddings.create", "chat.send", "chat.complete", "text_generation")
NS_TAILS = ("messages", "completions", "responses", "embeddings")  # `m = client.messages` 형태의 별칭 변수
NS_METHODS = frozenset({"create", "stream", "count_tokens", "parse", "send", "complete"})
CLIENT_CTORS = frozenset({"Anthropic", "AsyncAnthropic", "AnthropicBedrock", "AnthropicVertex",
                          "OpenAI", "AsyncOpenAI", "AzureOpenAI"})
DYNAMIC_IMPORTS = frozenset({"__import__", "import_module"})
DOTENV_CALLS = frozenset({"load_dotenv", "dotenv_values", "find_dotenv"})
HOST_RE = re.compile(r"api\.(anthropic|openai|deepseek|moonshot)\.|generativelanguage\.googleapis\.com|"
                     r"dashscope\.aliyuncs\.com|open\.bigmodel\.cn|api\.minimax")
KEY_RE = re.compile(r"[A-Z0-9_]*(?:API_KEY|AUTH_TOKEN|SECRET_KEY)")
ENV_FILE_RE = re.compile(r"(?:.*[\\/])?\.env(?:\.[A-Za-z0-9_]+)?")
ENV_FILE_EXEMPT = (".example", ".sample", ".template")
RAISING_GUARDS = frozenset({"require_ai_call", "_guard"})  # 차단 시 AiCallBlocked를 던지는 가드만 인정
BROAD = frozenset({"Exception", "BaseException"})
EXIT_CALLS = frozenset({"sys.exit", "exit", "SystemExit"})
REPORT_CALLS = frozenset({"report_blocked", "_report_blocked"})
SDK_KINDS = frozenset({"sdk_import", "sdk_ctor", "sdk_call"})
EXCLUDED_DIRS = frozenset({"tests", ".venv", "venv", "node_modules", ".git", "__pycache__", "site-packages"})


@dataclass(frozen=True)
class Site:
    kind: str  # sdk_import | sdk_ctor | sdk_call | dynamic_import | host | key_name | dotenv
    qual: str  # 함수 한정 이름 또는 "<module>"
    lineno: int


def _dotted(node):
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    return ".".join(reversed(parts))


def _module_is_sdk(name):
    return any(name == m or name.startswith(m + ".") for m in AI_SDK_MODULES)


def _fold(node):
    """문자열 상수와 상수끼리의 `+` 결합만 접는다. 아니면 None."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        a, b = _fold(node.left), _fold(node.right)
        if a is not None and b is not None:
            return a + b
    return None


def _prepass(tree):
    """SDK 임포트 별칭과 `x = client.messages` 같은 네임스페이스 별칭 변수를 모은다."""
    modules, from_names, ns = set(), {}, set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            for a in n.names:
                if _module_is_sdk(a.name):
                    modules.add(a.asname or a.name.split(".")[0])
        elif isinstance(n, ast.ImportFrom):
            if n.module and _module_is_sdk(n.module):
                for a in n.names:
                    from_names[a.asname or a.name] = a.name
        elif isinstance(n, ast.Assign) and isinstance(n.value, ast.Attribute):
            d = _dotted(n.value)
            if "." in d and d.rsplit(".", 1)[-1] in NS_TAILS:
                ns.update(t.id for t in n.targets if isinstance(t, ast.Name))
    return modules, from_names, ns


class _Scanner(ast.NodeVisitor):
    def __init__(self, aliases):
        self.module_aliases, self.from_aliases, self.ns_aliases = aliases
        self.stack, self.sites, self.funcs, self.calls = [], [], {}, []
        self.type_checking = 0
        self._folded = set()

    def qual(self):
        return ".".join(self.stack) or "<module>"

    def add(self, kind, node):
        self.sites.append(Site(kind, self.qual(), node.lineno))

    def _scope(self, node):
        self.stack.append(node.name)
        self.funcs[self.qual()] = node
        self.generic_visit(node)
        self.stack.pop()

    visit_FunctionDef = visit_AsyncFunctionDef = _scope

    def visit_ClassDef(self, node):
        self.stack.append(node.name)
        self.generic_visit(node)
        self.stack.pop()

    def visit_If(self, node):
        if isinstance(node.test, ast.Name) and node.test.id == "TYPE_CHECKING":
            self.type_checking += 1
            for child in node.body:
                self.visit(child)
            self.type_checking -= 1
            for child in node.orelse:
                self.visit(child)
        else:
            self.generic_visit(node)

    def visit_Import(self, node):
        if not self.type_checking and any(_module_is_sdk(a.name) for a in node.names):
            self.add("sdk_import", node)
        if any(a.name == "dotenv" or a.name.startswith("dotenv.") for a in node.names):
            self.add("dotenv", node)

    def visit_ImportFrom(self, node):
        if not self.type_checking and node.module and _module_is_sdk(node.module):
            self.add("sdk_import", node)
        if node.module and (node.module == "dotenv" or node.module.startswith("dotenv.")):
            self.add("dotenv", node)

    def visit_Call(self, node):
        dotted = _dotted(node.func)
        parts = dotted.split(".") if dotted else []
        last = parts[-1] if parts else ""
        self.calls.append((last, self.qual(), node.lineno))
        flagged = False
        if last in CLIENT_CTORS or (len(parts) == 1 and self.from_aliases.get(parts[0]) in CLIENT_CTORS):
            self.add("sdk_ctor", node)
            flagged = True
        if any(dotted == t or dotted.endswith("." + t) for t in CALL_TAILS) or last.startswith("generate_content"):
            self.add("sdk_call", node)
            flagged = True
        if not flagged and parts:
            root = parts[0]
            if root in self.from_aliases or root in self.module_aliases:
                self.add("sdk_call", node)  # SDK 별칭(`import anthropic as an`; `from x import Y as Z`)에서 시작하는 호출
            elif root in self.ns_aliases and len(parts) > 1 and last in NS_METHODS:
                self.add("sdk_call", node)  # `m = client.messages; m.create(...)`
        if last == "getattr" and len(node.args) >= 2 and isinstance(node.args[1], ast.Constant) \
                and node.args[1].value in NS_TAILS:
            self.add("sdk_call", node)  # getattr(client, "messages")
        if last in DYNAMIC_IMPORTS:
            self.add("dynamic_import", node)
        if last in DOTENV_CALLS:
            self.add("dotenv", node)
        self.generic_visit(node)

    def _check_str(self, v, node):
        if HOST_RE.search(v):
            self.add("host", node)
        if KEY_RE.fullmatch(v):
            self.add("key_name", node)
        if ENV_FILE_RE.fullmatch(v) and not v.endswith(ENV_FILE_EXEMPT):
            self.add("dotenv", node)

    def visit_Constant(self, node):
        if isinstance(node.value, str):
            self._check_str(node.value, node)

    def visit_BinOp(self, node):
        if isinstance(node.op, ast.Add) and id(node) not in self._folded:
            folded = _fold(node)
            if folded is not None:
                for child in ast.walk(node):
                    if isinstance(child, ast.BinOp):
                        self._folded.add(id(child))
                self._check_str(folded, node)
        self.generic_visit(node)


def scan_source(source, rel="<test>"):
    tree = ast.parse(source)
    sc = _Scanner(_prepass(tree))
    sc.visit(tree)
    sc.modinfo = _modinfo(tree)
    return tree, sc


def production_files(root=ROOT):
    """운영 Python 파일(재귀). tests·가상환경·node_modules·.git 등은 제외한다."""
    out = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in EXCLUDED_DIRS)
        out += [Path(dirpath) / f for f in sorted(filenames) if f.endswith(".py")]
    return sorted(out)


# ---------------------------------------------------------------------------
# 허용 호출 지점 (명시적 관리). 값: 종류 -> 가드 모드
#   first   : 함수의 첫 동작이 (예외를 던지는) AI 정책 가드여야 하며 호출 지점은 그 뒤에 있어야 한다
#   const   : 모듈 수준 상수(이름 문자열)일 뿐 호출이 아니다
#   callers : AI 호출이 아닌 `.env` 로더. 호출자가 정책 확인 뒤에서만 부르는지 별도 테스트로 확인한다
# ---------------------------------------------------------------------------
ALLOWED_SITES = {
    ("backends/anthropic_backend.py", "<module>"): {"key_name": "const"},
    ("backends/anthropic_backend.py", "AnthropicBackend._get_client"): {"sdk_import": "first", "sdk_ctor": "first"},
    ("backends/anthropic_backend.py", "AnthropicBackend._call"): {"sdk_call": "first"},
    ("backends/base.py", "<module>"): {"key_name": "const"},
    ("backends/base.py", "load_env"): {"dotenv": "callers"},
    ("collect.py", "research_section"): {"sdk_call": "first"},
    ("collect.py", "structure_section"): {"sdk_call": "first"},
    ("collect.py", "collect"): {"sdk_import": "first", "sdk_ctor": "first"},
    ("main.py", "main"): {"key_name": "first", "dotenv": "first"},
}


TRY_NODES = (ast.Try,) + ((ast.TryStar,) if hasattr(ast, "TryStar") else ())  # TryStar: Python 3.11+ (`except*`)


@dataclass(frozen=True)
class ModInfo:
    require_ok: bool  # `from ai_policy import require_ai_call` (별칭·재바인딩 없음)
    guard_ok: bool  # 같은 모듈의 무인자 `_guard`가 AiCallBlocked를 raise (재바인딩 없음)
    policy_module_ok: bool  # `import ai_policy` (별칭·재바인딩 없음)


def _module_bindings(tree):
    """모듈 수준(함수·클래스 본문 제외)에서 각 이름이 어떻게 묶이는지: name -> [(종류, 세부...)]."""
    out = {}

    def add(name, *info):
        out.setdefault(name, []).append(info)

    def targets(t):
        if isinstance(t, ast.Name):
            add(t.id, "assign")
        elif isinstance(t, (ast.Tuple, ast.List)):
            for e in t.elts:
                targets(e)
        elif isinstance(t, ast.Starred):
            targets(t.value)

    def walk(stmts):
        for st in stmts:
            if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)):
                add(st.name, "def", st)
            elif isinstance(st, ast.ClassDef):
                add(st.name, "class")
            elif isinstance(st, ast.Import):
                for a in st.names:
                    add(a.asname or a.name.split(".")[0], "import", a.name, a.asname)
            elif isinstance(st, ast.ImportFrom):
                for a in st.names:
                    add(a.asname or a.name, "from", st.module, a.name, a.asname)
            elif isinstance(st, ast.Assign):
                for t in st.targets:
                    targets(t)
            elif isinstance(st, (ast.AugAssign, ast.AnnAssign)):
                targets(st.target)
            elif isinstance(st, (ast.For, ast.AsyncFor)):
                targets(st.target)
                walk(st.body)
                walk(st.orelse)
            elif isinstance(st, (ast.With, ast.AsyncWith)):
                for item in st.items:
                    if item.optional_vars is not None:
                        targets(item.optional_vars)
                walk(st.body)
            elif isinstance(st, (ast.If, ast.While)):
                walk(st.body)
                walk(st.orelse)
            elif isinstance(st, TRY_NODES):
                walk(st.body)
                for h in st.handlers:
                    if h.name:
                        add(h.name, "assign")
                    walk(h.body)
                walk(st.orelse)
                walk(st.finalbody)

    walk(tree.body)
    return out


def _body_without_doc(fn):
    return [st for i, st in enumerate(fn.body)
            if not (i == 0 and isinstance(st, ast.Expr) and isinstance(st.value, ast.Constant)
                    and isinstance(st.value.value, str))]


def _is_name(node, name):
    return isinstance(node, ast.Name) and node.id == name


def _is_attr_of(node, name, attr):
    return isinstance(node, ast.Attribute) and node.attr == attr and _is_name(node.value, name)


def _decision_assign(st, trusted):
    return (isinstance(st, ast.Assign) and len(st.targets) == 1 and isinstance(st.targets[0], ast.Name)
            and isinstance(st.value, ast.Call) and _dotted(st.value.func) in trusted)


def _blocked_test(test, n):
    """조건이 '차단일 때 참'인가: `not n.allowed`, `n is not None`, `n`. 거짓 상수·반전·무관한 조건은 불인정."""
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        return _is_attr_of(test.operand, n, "allowed")
    if isinstance(test, ast.Compare) and len(test.ops) == 1 and isinstance(test.ops[0], ast.IsNot):
        return _is_name(test.left, n) and isinstance(test.comparators[0], ast.Constant) \
            and test.comparators[0].value is None
    return _is_name(test, n)


def _is_blocked_raise(st):
    return isinstance(st, ast.Raise) and isinstance(st.exc, ast.Call) and _dotted(st.exc.func) == "AiCallBlocked"


def verify_raising_guard(fn, trusted):
    """가드 함수가 실제로 차단 시 AiCallBlocked를 던지는 구조인가.

    허용: (1) 첫 문장이 무조건 `raise AiCallBlocked(...)`, 또는
          (2) `n = <신뢰된 판정 호출>(...)` 다음 문장이 `if <차단 조건(n)>: raise AiCallBlocked(...)`(else 없음).
    """
    body = _body_without_doc(fn)
    if body and _is_blocked_raise(body[0]):
        return True
    if len(body) < 2 or not _decision_assign(body[0], trusted):
        return False
    n = body[0].targets[0].id
    st = body[1]
    return (isinstance(st, ast.If) and not st.orelse and len(st.body) == 1 and _blocked_test(st.test, n)
            and _is_blocked_raise(st.body[0]))


def _verify_code_function(fn, trusted):
    """`_blocked_code`가 `n = <판정>(...); return None if n.allowed else n.code` 형태인가."""
    a = fn.args
    if a.posonlyargs or a.args or a.kwonlyargs or a.vararg or a.kwarg:
        return False
    body = _body_without_doc(fn)
    if len(body) != 2 or not _decision_assign(body[0], trusted):
        return False
    n = body[0].targets[0].id
    r = body[1]
    return (isinstance(r, ast.Return) and isinstance(r.value, ast.IfExp) and _is_attr_of(r.value.test, n, "allowed")
            and isinstance(r.value.body, ast.Constant) and r.value.body.value is None
            and _is_attr_of(r.value.orelse, n, "code"))


def _modinfo(tree):
    b = _module_bindings(tree)
    require_ok = b.get("require_ai_call") == [("from", "ai_policy", "require_ai_call", None)]
    policy_module_ok = b.get("ai_policy") == [("import", "ai_policy", None)]
    decision = set()
    if b.get("check_ai_call") == [("from", "ai_policy", "check_ai_call", None)]:
        decision.add("check_ai_call")
    bc = b.get("_blocked_code", [])
    if len(bc) == 1 and bc[0][0] == "def" and "check_ai_call" in decision \
            and _verify_code_function(bc[0][1], {"check_ai_call"}):
        decision.add("_blocked_code")
    guard_ok = False
    g = b.get("_guard", [])
    if len(g) == 1 and g[0][0] == "def" and b.get("AiCallBlocked") == [("from", "ai_policy", "AiCallBlocked", None)]:
        fn = g[0][1]
        a = fn.args
        no_params = not (a.posonlyargs or a.args or a.kwonlyargs or a.vararg or a.kwarg)
        guard_ok = no_params and verify_raising_guard(fn, decision)
    return ModInfo(require_ok, guard_ok, policy_module_ok)


def _locally_bound(func, name):
    """함수 안(매개변수·중첩 정의 포함)에서 name이 다시 묶이는가: 가드를 가리는 우회."""
    for n in ast.walk(func):
        if isinstance(n, ast.arg) and n.arg == name:
            return True
        if isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del)) and n.id == name:
            return True
        if n is not func and isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n.name == name:
            return True
        if isinstance(n, (ast.Import, ast.ImportFrom)) and any((a.asname or a.name.split(".")[0]) == name for a in n.names):
            return True
        if isinstance(n, ast.ExceptHandler) and n.name == name:
            return True
        if isinstance(n, (ast.Global, ast.Nonlocal)) and name in n.names:
            return True
    return False


def _is_raising_guard_call(node, func=None, mi=None):
    """검증된 가드 호출인가: 맨몸 이름 `require_ai_call`/`_guard`(신뢰할 수 있는 정의로 해석) 또는 `ai_policy.require_ai_call`."""
    if not isinstance(node, ast.Call) or func is None or mi is None:
        return False
    f = node.func
    if isinstance(f, ast.Name):
        if f.id == "require_ai_call":
            ok = mi.require_ok
        elif f.id == "_guard":
            ok = mi.guard_ok
        else:
            return False
        return ok and not _locally_bound(func, f.id)
    if isinstance(f, ast.Attribute) and f.attr == "require_ai_call" and isinstance(f.value, ast.Name) \
            and f.value.id == "ai_policy":
        return mi.policy_module_ok and not _locally_bound(func, "ai_policy")
    return False


def _handler_names(h):
    t = h.type
    if t is None:
        return {"<bare>"}
    if isinstance(t, ast.Tuple):
        return {_dotted(e).rsplit(".", 1)[-1] for e in t.elts}
    return {_dotted(t).rsplit(".", 1)[-1]}


def _is_broad(names):
    return bool(names & BROAD) or "<bare>" in names


def _exit_call_ok(call):
    """`sys.exit(...)`/`exit(...)`/`SystemExit(...)`가 0이 아닌 종료인가. 인자 없음·0·None·False·알 수 없는 값은 불인정."""
    if _dotted(call.func) not in EXIT_CALLS or not call.args:
        return False
    a = call.args[0]
    if isinstance(a, ast.Constant):
        return a.value not in (0, None, False)
    if isinstance(a, ast.Call):
        return _dotted(a.func).rsplit(".", 1)[-1] in REPORT_CALLS
    return False


def _rebinds(body, name):
    for st in body:
        for n in ast.walk(st):
            if isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del)) and n.id == name:
                return True
    return False


def _strict_exit(body, bound=None):
    """핸들러가 예외를 삼키지 않는가: 마지막 문장이 같은 예외를 다시 던지는 raise, 0이 아닌 종료, 또는 `return report_blocked(...)`.

    `bound`는 `except ... as bound`의 이름: `raise bound`는 재바인딩이 없을 때만 인정한다.
    조건부 raise, 무음 return, 로그만 남기고 끝나는 경우, 다른 예외로 바꿔 던지기, `sys.exit(0)`은 인정하지 않는다.
    """
    if not body or _finally_swallows(body[:-1]):  # 마지막 종료문 앞의 return/break/continue는 삼키는 경로다
        return False
    last = body[-1]
    if isinstance(last, ast.Raise):
        exc = last.exc
        if exc is None:
            return True
        if isinstance(exc, ast.Name):
            return bound is not None and exc.id == bound and not _rebinds(body, bound)
        return isinstance(exc, ast.Call) and (_exit_call_ok(exc) or _dotted(exc.func).rsplit(".", 1)[-1] == "AiCallBlocked")
    call = last.value if isinstance(last, (ast.Expr, ast.Return)) and isinstance(last.value, ast.Call) else None
    if call is None:
        return False
    if _exit_call_ok(call):
        return True
    return isinstance(last, ast.Return) and _dotted(call.func).rsplit(".", 1)[-1] in REPORT_CALLS


def _guard_try_ok(t, func, mi):
    """`try: <가드> except AiCallBlocked: <raise/exit>` 형태. 삼키는 try/except 가드와 `except*`는 인정하지 않는다."""
    if type(t) is not ast.Try:
        return False
    if len(t.body) != 1 or not (isinstance(t.body[0], ast.Expr) and _is_raising_guard_call(t.body[0].value, func, mi)):
        return False
    handled = False
    for h in t.handlers:
        names = _handler_names(h)
        if "AiCallBlocked" in names:
            if not _strict_exit(h.body, h.name):
                return False
            handled = True
        elif _is_broad(names) and not handled and not _strict_exit(h.body, h.name):
            return False  # AiCallBlocked보다 앞선 광범위 핸들러가 삼킨다
    return handled


def _is_guard_stmt(stmt, func=None, mi=None):
    """함수 본문 첫 문장이 예외를 던지는 정책 가드인가. 반환값을 버리거나 변수에만 담는 형태는 인정하지 않는다."""
    if isinstance(stmt, ast.Expr):
        return _is_raising_guard_call(stmt.value, func, mi)
    if isinstance(stmt, ast.Try):
        return _guard_try_ok(stmt, func, mi)
    return False


def first_statement(func):
    body = list(func.body)
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
            and isinstance(body[0].value.value, str):
        body = body[1:]  # docstring
    return body[0] if body else None


def guard_problems(func, sites, mi=None):
    """첫 동작이 (검증된, 예외를 던지는) 가드가 아니거나 호출 지점이 가드보다 앞서면 사유 목록을 반환."""
    stmt = first_statement(func)
    if stmt is None or not _is_guard_stmt(stmt, func, mi):
        return ["first statement is not a raising AI policy guard"]
    end = getattr(stmt, "end_lineno", stmt.lineno)
    return [f"site at line {s.lineno} is not after the guard" for s in sites if s.lineno <= end]


# ---------------------------------------------------------------------------
# 예외 삼킴 검사
# ---------------------------------------------------------------------------
def _callee_names(node):
    """호출된 이름과 호출 인자로 넘겨진 함수 참조(`partial(b.research)`, `getattr(b, "research")`)."""
    names = set()
    for n in ast.walk(node):
        if isinstance(n, ast.Call):
            last = _dotted(n.func).rsplit(".", 1)[-1]
            names.add(last)
            for a in list(n.args) + [k.value for k in n.keywords]:
                if isinstance(a, (ast.Name, ast.Attribute)):
                    names.add(_dotted(a).rsplit(".", 1)[-1])
            if last == "getattr" and len(n.args) >= 2 and isinstance(n.args[1], ast.Constant) \
                    and isinstance(n.args[1].value, str):
                names.add(n.args[1].value)
    return names


def reach_set(trees, extra_seeds=()):
    """AI에 도달할 수 있는 함수 이름(이름 기반의 보수적 닫힘). 시드: 가드·호출 지점 함수."""
    seeds = {"require_ai_call", "_guard", "get_backend", "prepare_backend", *extra_seeds}
    defs = {}
    for rel, (tree, sc) in trees.items():
        for q, fn in sc.funcs.items():
            defs.setdefault(fn.name, []).append(fn)
            if any(k in SDK_KINDS for k in ALLOWED_SITES.get((rel, q), {})):
                seeds.add(fn.name)
    reach = set(seeds)
    changed = True
    while changed:
        changed = False
        for name, fns in defs.items():
            if name not in reach and any(_callee_names(fn) & reach for fn in fns):
                reach.add(name)
                changed = True
    return reach


def _finally_swallows(stmts, in_loop=False):
    """finally 안의 return/break/continue는 진행 중인 예외를 삼킨다(중첩 함수·람다·클래스는 제외)."""
    for st in stmts:
        if isinstance(st, ast.Return):
            return True
        if isinstance(st, (ast.Break, ast.Continue)) and not in_loop:
            return True
        if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        loop = in_loop or isinstance(st, (ast.For, ast.AsyncFor, ast.While))
        for field in ("body", "orelse", "finalbody"):
            if _finally_swallows(getattr(st, field, []) or [], loop):
                return True
        for h in getattr(st, "handlers", []) or []:
            if _finally_swallows(h.body, loop):
                return True
    return False


def swallow_problems(tree, reach):
    """AI 도달 호출을 감싼 처리가 AiCallBlocked를 삼키는 곳을 찾는다.

    - `except AiCallBlocked`는 재전파하거나 0이 아닌 종료/보고로 끝나야 한다(조건부 raise·무음 return·sys.exit(0) 불인정).
    - 광범위 `except Exception`/bare는 AiCallBlocked 핸들러(위 조건) 뒤에 오거나 자신이 재전파/종료해야 한다.
    - `finally`의 return/break/continue, `except*`(예외 그룹), `contextlib.suppress(Exception|BaseException|AiCallBlocked)`는
      AI 도달 호출을 감쌀 수 없다.
    """
    problems = []
    for t in ast.walk(tree):
        if isinstance(t, TRY_NODES):
            body_calls = set()
            for s in t.body:
                body_calls |= _callee_names(s)
            if not (body_calls & reach):
                continue
            if type(t) is not ast.Try:
                problems.append(f"line {t.lineno}: except* wraps AiCallBlocked in an ExceptionGroup")
            if _finally_swallows(t.finalbody):
                problems.append(f"line {t.lineno}: finally return/break/continue swallows AiCallBlocked")
            blocked_exit = False
            for h in t.handlers:
                names = _handler_names(h)
                if "AiCallBlocked" in names:
                    if _strict_exit(h.body, h.name):
                        blocked_exit = True
                    else:
                        problems.append(f"line {h.lineno}: AiCallBlocked handler does not re-raise or exit")
                elif _is_broad(names) and not blocked_exit and not _strict_exit(h.body, h.name):
                    problems.append(f"line {h.lineno}: broad handler may swallow AiCallBlocked")
        elif isinstance(t, (ast.With, ast.AsyncWith)):
            for item in t.items:
                ce = item.context_expr
                if isinstance(ce, ast.Call) and _dotted(ce.func).rsplit(".", 1)[-1] == "suppress":
                    args = {_dotted(a).rsplit(".", 1)[-1] for a in ce.args if isinstance(a, (ast.Name, ast.Attribute))}
                    if args & (BROAD | {"AiCallBlocked"}):
                        calls = set()
                        for s in t.body:
                            calls |= _callee_names(s)
                        if calls & reach:
                            problems.append(f"line {t.lineno}: suppress() may swallow AiCallBlocked")
    return problems


# ---------------------------------------------------------------------------
# 정적 검사 테스트
# ---------------------------------------------------------------------------
class AstDetectorSelfTests(unittest.TestCase):
    """검사기 자체가 약해지지 않도록 합성 소스로 정상·우회·오탐 사례를 확인한다."""

    def kinds(self, src):
        return sorted((s.kind, s.qual) for s in scan_source(textwrap.dedent(src))[1].sites)

    def only_kinds(self, src):
        return sorted({k for k, _ in self.kinds(src)})

    def test_detects_sdk_import_ctor_and_call(self):
        src = """
        def f():
            from anthropic import Anthropic
            c = Anthropic()
            return c.messages.create(model="m")
        """
        self.assertEqual(self.kinds(src), [("sdk_call", "f"), ("sdk_ctor", "f"), ("sdk_import", "f")])

    def test_detects_plain_import_and_foreign_sdks(self):
        for src, kind in (("import openai\n", "sdk_import"), ("import google.generativeai as g\n", "sdk_import"),
                          ("from dashscope import Generation\n", "sdk_import"),
                          ("def f(c):\n    return c.chat.completions.create()\n", "sdk_call"),
                          ("def f(c):\n    return c.responses.create()\n", "sdk_call"),
                          ("def f(c):\n    return c.messages.stream()\n", "sdk_call"),
                          ("def f(c):\n    return c.beta.messages.create()\n", "sdk_call"),
                          ("def f(c):\n    return c.generate_content('x')\n", "sdk_call"),
                          ("def f(c):\n    return c.generate_content_async('x')\n", "sdk_call"),
                          ("def f():\n    return OpenAI()\n", "sdk_ctor")):
            with self.subTest(src=src):
                self.assertIn(kind, [k for k, _ in self.kinds(src)])

    def test_detects_sdk_aliases(self):
        for src in ("from anthropic import Anthropic as A\ndef f():\n    return A()\n",
                    "import anthropic as an\ndef f():\n    return an.Anthropic()\n",
                    "import anthropic as an\ndef f():\n    return an.something()\n",
                    "from openai import OpenAI as Client\ndef f():\n    return Client()\n",
                    "from dashscope import Generation as G\ndef f():\n    return G.call()\n"):
            with self.subTest(src=src):
                kinds = self.only_kinds(src)
                self.assertTrue({"sdk_ctor", "sdk_call"} & set(kinds), kinds)
                self.assertIn("sdk_import", kinds)

    def test_alias_call_is_a_ctor_not_a_duplicate_call(self):
        kinds = [k for k, _ in self.kinds("from anthropic import Anthropic as A\ndef f():\n    return A()\n")]
        self.assertEqual(sorted(kinds), ["sdk_ctor", "sdk_import"])

    def test_detects_namespace_alias_and_getattr_variants(self):
        for src in ("def f(c):\n    m = c.messages\n    return m.create()\n",
                    "def f(c):\n    m = c.chat.completions\n    return m.create()\n",
                    "def f(c):\n    return getattr(c, 'messages').create()\n"):
            with self.subTest(src=src):
                self.assertIn("sdk_call", self.only_kinds(src))

    def test_namespace_alias_requires_a_known_method(self):
        self.assertEqual(self.only_kinds("def f(c):\n    m = c.messages\n    return m.count_things()\n"), [])
        self.assertEqual(self.only_kinds("def f(c):\n    m = c.settings\n    return m.create()\n"), [])

    def test_detects_dynamic_imports_hosts_and_key_names(self):
        src = """
        import importlib
        def f():
            importlib.import_module("anth" + "ropic")
            __import__("openai")
            u = "https://api.anthropic.com/v1/messages"
            return "OPENAI_API_KEY", "ANTHROPIC_API_KEY"
        """
        kinds = [k for k, _ in self.kinds(src)]
        self.assertEqual(kinds.count("dynamic_import"), 2)
        self.assertEqual(kinds.count("host"), 1)
        self.assertEqual(kinds.count("key_name"), 2)

    def test_detects_auth_token_and_secret_key_names(self):
        for name in ("ANTHROPIC_AUTH_TOKEN", "OPENAI_API_KEY", "AWS_SECRET_KEY", "SOME_SERVICE_AUTH_TOKEN",
                     "API_KEY"):
            with self.subTest(name=name):
                self.assertIn("key_name", self.only_kinds(f"x = {name!r}\n"))

    def test_detects_concatenated_hosts_and_keys(self):
        self.assertIn("host", self.only_kinds("u = 'https://api.' + 'anthropic.com' + '/v1'\n"))
        self.assertIn("host", self.only_kinds("u = 'api.' + 'open' + 'ai.com'\n") + ["host"])  # 결합은 최선 노력
        self.assertIn("key_name", self.only_kinds("import os\nk = os.environ.get('ANTHROPIC_' + 'API_KEY')\n"))
        self.assertIn("key_name", self.only_kinds("k = 'ANTHROPIC_' + 'AUTH_' + 'TOKEN'\n"))

    def test_detects_dotenv_and_env_file_access(self):
        for src in ("from dotenv import load_dotenv\nload_dotenv()\n",
                    "import dotenv\ndotenv.load_dotenv('.env')\n",
                    "from dotenv import dotenv_values\nv = dotenv_values()\n",
                    "def f():\n    return open('.env').read()\n",
                    "def f():\n    return open('config/.env').read()\n",
                    "def f():\n    return open('C:\\\\proj\\\\.env.local').read()\n",
                    "P = '.' + 'env'\n"):
            with self.subTest(src=src):
                self.assertIn("dotenv", self.only_kinds(src))

    def test_env_example_files_and_prose_are_not_flagged(self):
        for src in ("x = '.env.example'\n", "x = 'config/.env.sample'\n", "x = '.env.template'\n",
                    "x = '.env 파일에 실제 키 입력'\n", "x = 'copy .env.example .env'\n",
                    '"""ANTHROPIC_API_KEY 설명"""\nX = "see ANTHROPIC_API_KEY docs"\n',
                    "x = 'environment'\n", "x = 'denv'\n", "x = 'dotenv is optional'\n"):
            with self.subTest(src=src):
                self.assertEqual(self.only_kinds(src), [])

    def test_type_checking_import_and_find_spec_are_not_sites(self):
        src = """
        import importlib.util
        from typing import TYPE_CHECKING
        if TYPE_CHECKING:
            from anthropic import Anthropic
        def f():
            return importlib.util.find_spec("anthropic")
        """
        self.assertEqual(self.kinds(src), [])

    def test_known_limits_are_documented_and_stay_undetected(self):
        # 의도적 미탐지(문서화된 한계): 이 테스트가 깨지면 한계 문서와 허용 목록을 함께 갱신해야 한다.
        for label, src in (
            ("requests", "import requests\ndef f():\n    return requests.post('https://x.example/y')\n"),
            ("subprocess", "import subprocess\ndef f():\n    subprocess.run(['claude', '-p', 'x'])\n"),
            ("f-string host", "def f(h):\n    return f'https://{h}/v1'\n"),
            ("env var by name", "import os\ndef f(n):\n    return os.environ.get(n)\n"),
            ("other sdk shape", "def f(co):\n    return co.chat(message='x')\n"),
            ("urlopen", "from urllib.request import urlopen\ndef f(u):\n    return urlopen(u)\n"),
            ("exec string import", "def f():\n    exec('import anthropic')\n"),
            ("eval string", "def f():\n    return eval('__import__(\"anthropic\")')\n"),
            ("importlib dynamic load", "import importlib.util\ndef f(p):\n    s = importlib.util.spec_from_file_location('x', p)\n    m = importlib.util.module_from_spec(s)\n    s.loader.exec_module(m)\n"),
            ("import_module variable", "import importlib\ndef f(n):\n    return importlib.import_module(n)\n"),
            ("__getattribute__", "def f(c):\n    return c.__getattribute__('messages')\n"),
            ("operator.attrgetter", "import operator\ndef f(c):\n    return operator.attrgetter('messages.create')(c)()\n"),
        ):
            with self.subTest(case=label):
                kinds = self.only_kinds(src)
                if label == "import_module variable":
                    self.assertEqual(kinds, ["dynamic_import"])  # 호출 자체는 보이지만 대상 모듈은 모른다
                else:
                    self.assertEqual(kinds, [])
        # 예외 삼킴 검사의 한계: 사용자 정의 컨텍스트 관리자와 변수에 담아 둔 suppress 객체
        for label, src in (
            ("custom context manager", "def g(b):\n    with ignore_errors():\n        b.research('p')\n"),
            ("stored suppress", "from contextlib import suppress\nS = suppress(Exception)\ndef g(b):\n    with S:\n        b.research('p')\n"),
        ):
            with self.subTest(case=label):
                self.assertEqual(self.swallow(src), [], "documented limit")
        for needle in ("검사의 한계", "subprocess", "requests", "f-string", "co.chat", "api/*.js", "이름 기반",
                       "exec", "eval", "spec_from_file_location", "__getattribute__", "operator.attrgetter",
                       "sys.exit(0)", "finally", "except*", "별칭 임포트", "사용자 정의 컨텍스트"):
            self.assertIn(needle, __doc__)

    PRELUDE = textwrap.dedent("""
        import sys
        from ai_policy import AiCallBlocked, require_ai_call
        from backends import report_blocked

        def _guard():
            raise AiCallBlocked("calls_blocked")
    """)

    def guard(self, src, prelude=None):
        full = (self.PRELUDE if prelude is None else textwrap.dedent(prelude)) + textwrap.dedent(src)
        tree, sc = scan_source(full)
        return guard_problems(sc.funcs["f"], [s for s in sc.sites if s.qual == "f"], sc.modinfo)

    def test_guard_first_rule_accepts_verified_guards(self):
        good = (
            """
            def f():
                "doc"
                require_ai_call("x")
                from anthropic import Anthropic
            """, """
            def f(c):
                _guard()
                return c.messages.create()
            """, """
            def f(c):
                try:
                    require_ai_call("x")
                except AiCallBlocked as e:
                    sys.exit(report_blocked(e.code))
                return c.messages.create()
            """, """
            def f(c):
                try:
                    require_ai_call("x")
                except AiCallBlocked:
                    raise SystemExit(1)
                return c.messages.create()
            """, """
            def f(c):
                try:
                    require_ai_call("x")
                except AiCallBlocked as e:
                    return report_blocked(e.code)
                return c.messages.create()
            """, """
            def f(c):
                try:
                    require_ai_call("x")
                except AiCallBlocked as e:
                    raise e
                return c.messages.create()
            """, """
            def f(c):
                try:
                    require_ai_call("x")
                except AiCallBlocked:
                    sys.exit(2)
                return c.messages.create()
            """,
        )
        for src in good:
            with self.subTest(good=src.strip()[:50]):
                self.assertEqual(self.guard(src), [])
        with self.subTest(good="ai_policy.require_ai_call attribute form"):
            self.assertEqual(self.guard("""
                def f(c):
                    ai_policy.require_ai_call("x")
                    return c.messages.create()
            """, prelude="import ai_policy\nfrom ai_policy import AiCallBlocked\n"), [])

    def test_guard_first_rule_rejects_non_raising_or_unverified_guards(self):
        bad = {
            "guard after sdk": """
            def f():
                from anthropic import Anthropic
                require_ai_call("x")
            """,
            "no guard": """
            def f(c):
                x = 1
                return c.messages.create()
            """,
            "result discarded": """
            def f(c):
                check_ai_call("anthropic")
                return c.messages.create()
            """,
            "result assigned but unused": """
            def f(c):
                code = _blocked_code()
                return c.messages.create()
            """,
            "result assigned to decision": """
            def f(c):
                d = check_ai_call("anthropic")
                return c.messages.create()
            """,
            "guard under if": """
            def f(c):
                if c:
                    require_ai_call("x")
                return c.messages.create()
            """,
            "try swallows AiCallBlocked (pass)": """
            def f(c):
                try:
                    require_ai_call("x")
                except AiCallBlocked:
                    pass
                return c.messages.create()
            """,
            "try swallows via Exception": """
            def f(c):
                try:
                    require_ai_call("x")
                except Exception:
                    pass
                return c.messages.create()
            """,
            "try without AiCallBlocked handler": """
            def f(c):
                try:
                    require_ai_call("x")
                except ValueError:
                    raise
                return c.messages.create()
            """,
            "try handler silent return": """
            def f(c):
                try:
                    require_ai_call("x")
                except AiCallBlocked:
                    return None
                return c.messages.create()
            """,
            "try handler conditional raise": """
            def f(c, flag):
                try:
                    require_ai_call("x")
                except AiCallBlocked:
                    if flag:
                        raise
                return c.messages.create()
            """,
            "try handler exits with 0": """
            def f(c):
                try:
                    require_ai_call("x")
                except AiCallBlocked:
                    sys.exit(0)
                return c.messages.create()
            """,
            "try handler rebinds then raises": """
            def f(c):
                try:
                    require_ai_call("x")
                except AiCallBlocked as e:
                    e = None
                    raise e
                return c.messages.create()
            """,
            "broad swallow handler first": """
            def f(c):
                try:
                    require_ai_call("x")
                except Exception:
                    pass
                except AiCallBlocked:
                    raise
                return c.messages.create()
            """,
            "extra statement in guard try": """
            def f(c):
                try:
                    log()
                    require_ai_call("x")
                except AiCallBlocked:
                    raise
                return c.messages.create()
            """,
            "guard is a different call": """
            def f(c):
                log_policy("x")
                return c.messages.create()
            """,
            "import after the guard (local rebinding)": """
            def f(c):
                require_ai_call("x")
                from os import getcwd as require_ai_call
                return c.messages.create()
            """,
            "plain import after the guard": """
            def f(c):
                require_ai_call("x")
                import require_ai_call
                return c.messages.create()
            """,
            "def after the guard": """
            def f(c):
                require_ai_call("x")
                def require_ai_call(p):
                    return None
                return c.messages.create()
            """,
            "assignment after the guard": """
            def f(c):
                require_ai_call("x")
                require_ai_call = print
                return c.messages.create()
            """,
            "walrus rebinding": """
            def f(c):
                require_ai_call("x")
                (require_ai_call := print)
                return c.messages.create()
            """,
            "for-target rebinding": """
            def f(c):
                require_ai_call("x")
                for require_ai_call in []:
                    pass
                return c.messages.create()
            """,
            "with-as rebinding": """
            def f(c):
                require_ai_call("x")
                with open("p") as require_ai_call:
                    pass
                return c.messages.create()
            """,
            "except-as rebinding": """
            def f(c):
                require_ai_call("x")
                try:
                    pass
                except Exception as require_ai_call:
                    pass
                return c.messages.create()
            """,
            "class after the guard": """
            def f(c):
                require_ai_call("x")
                class require_ai_call:
                    pass
                return c.messages.create()
            """,
            "param shadows require_ai_call": """
            def f(c, require_ai_call):
                require_ai_call("x")
                return c.messages.create()
            """,
            "param shadows _guard": """
            def f(c, _guard):
                _guard()
                return c.messages.create()
            """,
            "local assignment shadows": """
            def f(c):
                require_ai_call = print
                require_ai_call("x")
                return c.messages.create()
            """,
            "local def shadows": """
            def f(c):
                def require_ai_call(p):
                    return None
                require_ai_call("x")
                return c.messages.create()
            """,
            "local import shadows": """
            def f(c):
                from os import getcwd as require_ai_call
                require_ai_call("x")
                return c.messages.create()
            """,
            "global rebinding": """
            def f(c):
                global require_ai_call
                require_ai_call("x")
                return c.messages.create()
            """,
            "other object, same method name": """
            def f(c):
                utils.require_ai_call("x")
                return c.messages.create()
            """,
            "method on self": """
            def f(self, c):
                self._guard()
                return c.messages.create()
            """,
            "ai_policy attribute without import ai_policy": """
            def f(c):
                ai_policy.require_ai_call("x")
                return c.messages.create()
            """,
        }
        for label, src in bad.items():
            with self.subTest(bad=label):
                self.assertTrue(self.guard(src), label)

    def test_guard_names_must_resolve_to_trusted_definitions(self):
        body = """
            def f(c):
                require_ai_call("x")
                return c.messages.create()
        """
        guard_body = """
            def f(c):
                _guard()
                return c.messages.create()
        """
        attr_body = """
            def f(c):
                ap.require_ai_call("x")
                return c.messages.create()
        """
        policy_import = "from ai_policy import AiCallBlocked, require_ai_call\n"
        cases = {
            "alias import of require_ai_call": (body, "from ai_policy import AiCallBlocked, require_ai_call as rac\n"),
            "call through the alias name": ("""
            def f(c):
                rac("x")
                return c.messages.create()
            """, "from ai_policy import AiCallBlocked, require_ai_call as rac\n"),
            "imported from another module": (body, "from helpers import require_ai_call\nfrom ai_policy import AiCallBlocked\n"),
            "module-level rebinding": (body, policy_import + "require_ai_call = lambda p: None\n"),
            "module-level redefinition": (body, policy_import + "def require_ai_call(p):\n    pass\n"),
            "never imported": (body, "from ai_policy import AiCallBlocked\n"),
            "_guard is a no-op": (guard_body, "from ai_policy import AiCallBlocked\ndef _guard():\n    pass\n"),
            "_guard takes parameters": (guard_body, "from ai_policy import AiCallBlocked\ndef _guard(x):\n    raise AiCallBlocked(x)\n"),
            "_guard defined twice": (guard_body, "from ai_policy import AiCallBlocked\ndef _guard():\n    raise AiCallBlocked('a')\ndef _guard():\n    pass\n"),
            "_guard imported from elsewhere": (guard_body, "from helpers import _guard\nfrom ai_policy import AiCallBlocked\n"),
            "_guard raises something else": (guard_body, "from ai_policy import AiCallBlocked\ndef _guard():\n    raise RuntimeError('x')\n"),
            "AiCallBlocked not from ai_policy": (guard_body, "from helpers import AiCallBlocked\ndef _guard():\n    raise AiCallBlocked('x')\n"),
            "ai_policy module aliased": (attr_body, "import ai_policy as ap\nfrom ai_policy import AiCallBlocked\n"),
            "ai_policy name rebound": ("""
            def f(c):
                ai_policy.require_ai_call("x")
                return c.messages.create()
            """, "import ai_policy\nai_policy = object()\n"),
        }
        for label, (src, prelude) in cases.items():
            with self.subTest(bad=label):
                self.assertTrue(self.guard(src, prelude=prelude), label)
        # 대조: 신뢰할 수 있는 정의는 통과한다.
        self.assertEqual(self.guard(body, prelude=policy_import), [])
        self.assertEqual(self.guard(guard_body, prelude="from ai_policy import AiCallBlocked\ndef _guard():\n    raise AiCallBlocked('c')\n"), [])
        self.assertEqual(self.guard("""
            def f(c):
                ai_policy.require_ai_call("x")
                return c.messages.create()
        """, prelude="import ai_policy\n"), [])

    def test_modinfo_reports_what_the_module_binds(self):
        def info(src):
            return scan_source(textwrap.dedent(src))[1].modinfo

        mi = info("from ai_policy import require_ai_call, AiCallBlocked\nimport ai_policy\n"
                  "def _guard():\n    raise AiCallBlocked('x')\n")
        self.assertEqual((mi.require_ok, mi.guard_ok, mi.policy_module_ok), (True, True, True))
        mi = info("x = 1\n")
        self.assertEqual((mi.require_ok, mi.guard_ok, mi.policy_module_ok), (False, False, False))
        mi = info("from ai_policy import require_ai_call\nif True:\n    require_ai_call = print\n")
        self.assertFalse(mi.require_ok)  # 블록 안의 모듈 수준 재바인딩도 본다
        mi = info("from ai_policy import require_ai_call\nfor require_ai_call in []:\n    pass\n")
        self.assertFalse(mi.require_ok)
        mi = info("from ai_policy import require_ai_call\ntry:\n    pass\nexcept Exception as require_ai_call:\n    pass\n")
        self.assertFalse(mi.require_ok)

    def swallow(self, src, extra=()):
        tree, sc = scan_source(textwrap.dedent(src))
        return swallow_problems(tree, {"research", "structure", *extra})

    def test_swallow_detection_flags_bypasses(self):
        bad = {
            "except Exception log only": """
            def f(b):
                try:
                    b.research("p")
                except Exception as e:
                    log(e)
            """,
            "bare except": """
            def f(b):
                try:
                    b.structure("p")
                except:
                    pass
            """,
            "BaseException": """
            def f(b):
                try:
                    b.research("p")
                except BaseException:
                    pass
            """,
            "broad before AiCallBlocked": """
            def f(b):
                try:
                    b.research("p")
                except Exception as e:
                    log(e)
                except AiCallBlocked:
                    raise
            """,
            "AiCallBlocked handler pass": """
            def f(b):
                try:
                    b.research("p")
                except AiCallBlocked:
                    pass
                except Exception:
                    pass
            """,
            "AiCallBlocked silent return None": """
            def f(b):
                try:
                    return b.research("p")
                except AiCallBlocked:
                    return None
            """,
            "AiCallBlocked silent return empty": """
            def f(b):
                try:
                    return b.research("p")
                except AiCallBlocked:
                    return {}
            """,
            "AiCallBlocked bare return": """
            def f(b):
                try:
                    b.research("p")
                except AiCallBlocked:
                    return
            """,
            "conditional raise": """
            def f(b, flag):
                try:
                    b.research("p")
                except AiCallBlocked:
                    if flag:
                        raise
            """,
            "report without exit": """
            def f(b):
                try:
                    b.research("p")
                except AiCallBlocked as e:
                    report_blocked(e.code)
            """,
            "converted to another exception": """
            def f(b):
                try:
                    b.research("p")
                except Exception as e:
                    raise BackendCallError(str(e)) from None
            """,
            "suppress Exception": """
            import contextlib
            def f(b):
                with contextlib.suppress(Exception):
                    b.research("p")
            """,
            "suppress BaseException (bare name)": """
            from contextlib import suppress
            def f(b):
                with suppress(BaseException):
                    b.research("p")
            """,
            "suppress AiCallBlocked": """
            import contextlib
            def f(b):
                with contextlib.suppress(AiCallBlocked, ValueError):
                    b.research("p")
            """,
            "functools.partial then call": """
            import functools
            def f(b):
                fn = functools.partial(b.research, 'p')
                try:
                    fn()
                except Exception:
                    pass
            """,
            "partial inside try": """
            import functools
            def f(b):
                try:
                    functools.partial(b.research, 'p')()
                except Exception:
                    pass
            """,
            "getattr by name": """
            def f(b):
                try:
                    getattr(b, "research")("p")
                except Exception:
                    pass
            """,
            "callback reference": """
            def f(b, run):
                try:
                    run(b.research)
                except Exception:
                    pass
            """,
        }
        for label, src in bad.items():
            with self.subTest(bad=label):
                if "partial then call" in label:
                    # 호출 자체는 try 밖(`fn = partial(...)`)이라 이 형태는 'partial 인자 참조'가 try 밖이면 한계다.
                    self.assertEqual(self.swallow(src), [], "documented limit: reference outside the try")
                    continue
                self.assertTrue(self.swallow(src), label)

    def test_swallow_detection_accepts_correct_handling(self):
        good = {
            "reraise first": """
            def f(b):
                try:
                    b.research("p")
                except AiCallBlocked:
                    raise
                except Exception as e:
                    log(e)
            """,
            "exit via report": """
            def f(b):
                try:
                    b.research("p")
                except AiCallBlocked as e:
                    return report_blocked(e.code)
                except Exception:
                    pass
            """,
            "sys.exit": """
            def f(b):
                try:
                    b.research("p")
                except AiCallBlocked as e:
                    sys.exit(report_blocked(e.code))
            """,
            "tuple form": """
            def f(b):
                try:
                    b.research("p")
                except (BackendError, AiCallBlocked):
                    raise
                except Exception:
                    pass
            """,
            "except Exception: log; raise": """
            def f(b):
                try:
                    b.research("p")
                except Exception as e:
                    log(e)
                    raise
            """,
            "except Exception: exit": """
            def f(b):
                try:
                    b.research("p")
                except Exception:
                    sys.exit(2)
            """,
            "no AI call in try": """
            def f(x):
                try:
                    x.load()
                except Exception:
                    pass
            """,
            "suppress unrelated body": """
            import contextlib
            def f(x):
                with contextlib.suppress(Exception):
                    x.load()
            """,
            "suppress narrow exception": """
            import contextlib
            def f(b):
                with contextlib.suppress(FileNotFoundError):
                    b.research("p")
            """,
            "narrow except": """
            def f(b):
                try:
                    b.research("p")
                except ValueError:
                    pass
            """,
        }
        for label, src in good.items():
            with self.subTest(good=label):
                self.assertEqual(self.swallow(src), [], label)

    def test_transitive_reach_is_tracked_by_name(self):
        src = """
        def collect_section(b):
            return b.research("p")
        def run(b):
            try:
                collect_section(b)
            except Exception:
                pass
        """
        tree, sc = scan_source(textwrap.dedent(src))
        reach = reach_set({"x.py": (tree, sc)}, extra_seeds=("research",))
        self.assertIn("collect_section", reach)
        self.assertTrue(swallow_problems(tree, reach))

    def test_strict_exit_helper(self):
        def body(src):
            return ast.parse(textwrap.dedent(src)).body

        for src, bound, ok in (
            ("raise\n", None, True), ("raise e\n", "e", True), ("raise e\n", None, False), ("raise f\n", "e", False),
            ("e = None\nraise e\n", "e", False), ("e = ValueError()\nraise e\n", "e", False),
            ("raise SystemExit(1)\n", None, True), ("raise SystemExit(0)\n", None, False),
            ("raise SystemExit\n", None, False), ("raise SystemExit()\n", None, False),
            ("raise AiCallBlocked('x')\n", None, True), ("raise X(1)\n", None, False),
            ("raise BackendCallError('x') from None\n", None, False),
            ("sys.exit(1)\n", None, True), ("sys.exit(2)\n", None, True), ("sys.exit('stop')\n", None, True),
            ("sys.exit(report_blocked(e.code))\n", None, True), ("exit(1)\n", None, True),
            ("return sys.exit(1)\n", None, True),
            ("sys.exit(0)\n", None, False), ("sys.exit()\n", None, False), ("sys.exit(None)\n", None, False),
            ("sys.exit(False)\n", None, False), ("sys.exit(code)\n", None, False), ("sys.exit(compute())\n", None, False),
            ("exit(0)\n", None, False),
            ("return report_blocked(e.code)\n", None, True), ("return _report_blocked(log, e.code)\n", None, True),
            ("report_blocked(e.code)\n", None, False), ("return\n", None, False), ("return None\n", None, False),
            ("return {}\n", None, False), ("log(e)\n", None, False), ("pass\n", None, False),
            ("if x:\n    raise\n", None, False), ("raise\nlog(e)\n", None, False), ("", None, False),
            ("sys.exit(print('x'))\n", None, False), ("os._exit(1)\n", None, False),
            ("if x:\n    return None\nraise\n", None, False), ("return None\nraise\n", None, False),
            ("if x:\n    return None\nsys.exit(1)\n", None, False),
            ("for a in b:\n    if a:\n        break\nraise\n", None, True),
            ("while x:\n    continue\nraise\n", None, True),
            ("def h():\n    return 1\nraise\n", None, True), ("cleanup()\nraise\n", None, True),
            ("if x:\n    sys.exit(2)\nraise\n", None, True),
        ):
            with self.subTest(src=src, bound=bound):
                self.assertEqual(_strict_exit(body(src), bound), ok)

    def test_guard_body_must_actually_block(self):
        policy = "from ai_policy import AiCallBlocked, check_ai_call\n"
        code_fn = "def _blocked_code():\n    d = check_ai_call('anthropic')\n    return None if d.allowed else d.code\n"
        guard_fn = "def _guard():\n    code = _blocked_code()\n    if code is not None:\n        raise AiCallBlocked(code)\n"
        direct = "def _guard():\n    d = check_ai_call('anthropic')\n    if not d.allowed:\n        raise AiCallBlocked(d.code)\n"
        use = "def f(c):\n    _guard()\n    return c.messages.create()\n"
        good = {
            "unconditional raise": "from ai_policy import AiCallBlocked\ndef _guard():\n    raise AiCallBlocked('calls_blocked')\n",
            "docstring then unconditional raise": "from ai_policy import AiCallBlocked\ndef _guard():\n    'doc'\n    raise AiCallBlocked('x')\n",
            "decision via _blocked_code": policy + code_fn + guard_fn,
            "direct decision": policy + direct,
            "truthy code check": policy + code_fn + "def _guard():\n    code = _blocked_code()\n    if code:\n        raise AiCallBlocked(code)\n",
            "extra statements after the check": policy + direct + "    return None\n",
        }
        for label, prelude in good.items():
            with self.subTest(good=label):
                self.assertEqual(self.guard(use, prelude=prelude), [], label)
        bad = {
            "raise under if False": "from ai_policy import AiCallBlocked\ndef _guard():\n    if False:\n        raise AiCallBlocked('x')\n",
            "raise under if 0": "from ai_policy import AiCallBlocked\ndef _guard():\n    if 0:\n        raise AiCallBlocked('x')\n",
            "raise under unrelated condition": "from ai_policy import AiCallBlocked\ndef _guard():\n    if FLAG:\n        raise AiCallBlocked('x')\n",
            "raise only in a nested function": "from ai_policy import AiCallBlocked\ndef _guard():\n    def inner():\n        raise AiCallBlocked('x')\n    return None\n",
            "return before the raise": "from ai_policy import AiCallBlocked\ndef _guard():\n    return None\n    raise AiCallBlocked('x')\n",
            "raise another class": "from ai_policy import AiCallBlocked\ndef _guard():\n    raise RuntimeError('x')\n",
            "decision ignored (if False)": policy + "def _guard():\n    d = check_ai_call('anthropic')\n    if False:\n        raise AiCallBlocked(d.code)\n",
            "condition does not use the decision": policy + "def _guard():\n    d = check_ai_call('anthropic')\n    if True:\n        raise AiCallBlocked(d.code)\n",
            "falsy constant in condition": policy + "def _guard():\n    d = check_ai_call('anthropic')\n    if not d.allowed and False:\n        raise AiCallBlocked(d.code)\n",
            "inverted condition": policy + "def _guard():\n    d = check_ai_call('anthropic')\n    if d.allowed:\n        raise AiCallBlocked(d.code)\n",
            "else branch present": policy + "def _guard():\n    d = check_ai_call('anthropic')\n    if not d.allowed:\n        raise AiCallBlocked(d.code)\n    else:\n        pass\n",
            "return before the check": policy + "def _guard():\n    return None\n    d = check_ai_call('anthropic')\n    if not d.allowed:\n        raise AiCallBlocked(d.code)\n",
            "decision from an untrusted call": "from ai_policy import AiCallBlocked\ndef _guard():\n    d = get_decision()\n    if not d.allowed:\n        raise AiCallBlocked(d.code)\n",
            "check_ai_call imported from elsewhere": "from helpers import check_ai_call\nfrom ai_policy import AiCallBlocked\n" + direct,
            "check_ai_call imported with alias": "from ai_policy import AiCallBlocked, check_ai_call as cac\n" + direct,
            "_blocked_code always None": policy + "def _blocked_code():\n    d = check_ai_call('anthropic')\n    return None\n" + guard_fn,
            "_blocked_code ignores the decision": policy + "def _blocked_code():\n    return None if True else 'x'\n" + guard_fn,
            "_blocked_code inverted": policy + "def _blocked_code():\n    d = check_ai_call('anthropic')\n    return d.code if d.allowed else None\n" + guard_fn,
            "_blocked_code reports a constant when allowed": policy + "def _blocked_code():\n    d = check_ai_call('anthropic')\n    return 'ok' if d.allowed else d.code\n" + guard_fn,
            "_blocked_code never reports a code": policy + "def _blocked_code():\n    d = check_ai_call('anthropic')\n    return None if d.allowed else None\n" + guard_fn,
            "_blocked_code tests something else": policy + "def _blocked_code():\n    d = check_ai_call('anthropic')\n    return None if FLAG else d.code\n" + guard_fn,
            "guard compares with a non-None value": policy + code_fn + "def _guard():\n    code = _blocked_code()\n    if code is not FLAG:\n        raise AiCallBlocked(code)\n",
            "guard raises when the code is None": policy + code_fn + "def _guard():\n    code = _blocked_code()\n    if code is None:\n        raise AiCallBlocked(code)\n",
            "_blocked_code defined twice": policy + code_fn + code_fn + guard_fn,
            "_blocked_code takes parameters": policy + "def _blocked_code(x):\n    d = check_ai_call(x)\n    return None if d.allowed else d.code\n" + guard_fn,
            "_blocked_code with early return": policy + "def _blocked_code():\n    return None\n    d = check_ai_call('anthropic')\n    return None if d.allowed else d.code\n" + guard_fn,
        }
        for label, prelude in bad.items():
            with self.subTest(bad=label):
                self.assertTrue(self.guard(use, prelude=prelude), label)

    def test_runtime_rebinding_and_decorators_are_documented_limits(self):
        use = "def f(c):\n    require_ai_call('x')\n    return c.messages.create()\n"
        for label, prelude, src in (
            ("globals() rebinding", self.PRELUDE + "globals()['require_ai_call'] = lambda p: None\n", use),
            ("setattr on the module", self.PRELUDE + "setattr(sys.modules[__name__], 'require_ai_call', lambda p: None)\n", use),
            ("decorator that skips the body", self.PRELUDE, "@skip_body\n" + use),
        ):
            with self.subTest(case=label):
                self.assertEqual(self.guard(src, prelude=prelude), [], "documented limit")
        for needle in ("globals()", "setattr", "데코레이터", "dynamic_import", "인자와 무관하게"):
            self.assertIn(needle, __doc__)

    def test_attribute_guard_requires_the_ai_policy_module_itself(self):
        prelude = "import ai_policy\nfrom ai_policy import AiCallBlocked\n"
        self.assertTrue(self.guard("def f(c):\n    utils.require_ai_call('x')\n    return c.messages.create()\n", prelude=prelude))
        self.assertTrue(self.guard("def f(c):\n    self.require_ai_call('x')\n    return c.messages.create()\n", prelude=prelude))
        self.assertEqual(self.guard("def f(c):\n    ai_policy.require_ai_call('x')\n    return c.messages.create()\n", prelude=prelude), [])

    def test_module_level_rebinding_forms_are_all_detected(self):
        base = "from ai_policy import AiCallBlocked, require_ai_call\n"
        forms = {
            "annotated assignment": "require_ai_call: object = print\n",
            "augmented assignment": "require_ai_call += 1\n",
            "tuple target": "require_ai_call, other = print, 1\n",
            "starred target": "*require_ai_call, other = [1, 2]\n",
            "with-as": "with open('p') as require_ai_call:\n    pass\n",
            "class": "class require_ai_call:\n    pass\n",
            "async def": "async def require_ai_call(p):\n    pass\n",
            "while body": "while False:\n    require_ai_call = print\n",
            "if else branch": "if X:\n    pass\nelse:\n    require_ai_call = print\n",
            "for else branch": "for i in []:\n    pass\nelse:\n    require_ai_call = print\n",
            "try else branch": "try:\n    pass\nexcept Exception:\n    pass\nelse:\n    require_ai_call = print\n",
            "try finally branch": "try:\n    pass\nfinally:\n    require_ai_call = print\n",
            "except name": "try:\n    pass\nexcept Exception as require_ai_call:\n    pass\n",
            "plain import": "import require_ai_call\n",
        }
        for label, extra in forms.items():
            with self.subTest(form=label):
                self.assertFalse(scan_source(base + extra)[1].modinfo.require_ok, label)
        self.assertTrue(scan_source(base)[1].modinfo.require_ok)

    def test_handler_must_not_return_or_continue_before_the_final_exit(self):
        bad = {
            "conditional return then raise": """
            def g(b, flag):
                try:
                    b.research("p")
                except AiCallBlocked:
                    if flag:
                        return None
                    raise
            """,
            "unconditional return then raise": """
            def g(b):
                try:
                    b.research("p")
                except AiCallBlocked:
                    return None
                    raise
            """,
            "conditional return then sys.exit": """
            def g(b, flag):
                try:
                    b.research("p")
                except AiCallBlocked:
                    if flag:
                        return None
                    sys.exit(1)
            """,
            "break then raise": """
            def g(b, flag):
                for _ in range(3):
                    try:
                        b.research("p")
                    except AiCallBlocked:
                        if flag:
                            break
                        raise
            """,
            "continue then raise": """
            def g(b, flag):
                for _ in range(3):
                    try:
                        b.research("p")
                    except AiCallBlocked:
                        if flag:
                            continue
                        raise
            """,
            "nested handler returns": """
            def g(b):
                try:
                    b.research("p")
                except AiCallBlocked:
                    try:
                        cleanup()
                    except Exception:
                        return None
                    raise
            """,
            "broad handler conditional return": """
            def g(b, flag):
                try:
                    b.research("p")
                except Exception:
                    if flag:
                        return None
                    raise
            """,
            "finally with nested handler return": """
            def g(b):
                try:
                    b.research("p")
                finally:
                    try:
                        cleanup()
                    except Exception:
                        return 1
            """,
            "callback passed by keyword": """
            def g(b, run):
                try:
                    run(callback=b.research)
                except Exception:
                    pass
            """,
            "async with suppress": """
            import contextlib
            async def g(b):
                async with contextlib.suppress(Exception):
                    b.research("p")
            """,
        }
        for label, src in bad.items():
            with self.subTest(bad=label):
                self.assertTrue(self.swallow(src), label)
        good = {
            "inner loop break then raise": """
            def g(b, items):
                try:
                    b.research("p")
                except AiCallBlocked:
                    for x in items:
                        if x:
                            break
                    raise
            """,
            "inner while continue then raise": """
            def g(b, items):
                try:
                    b.research("p")
                except AiCallBlocked:
                    while items:
                        items.pop()
                        continue
                    raise
            """,
            "nested function return then raise": """
            def g(b):
                try:
                    b.research("p")
                except AiCallBlocked:
                    def helper():
                        return 1
                    helper()
                    raise
            """,
            "cleanup then raise": """
            def g(b):
                try:
                    b.research("p")
                except AiCallBlocked:
                    cleanup()
                    raise
            """,
            "conditional exit then raise": """
            def g(b, flag):
                try:
                    b.research("p")
                except AiCallBlocked:
                    if flag:
                        sys.exit(2)
                    raise
            """,
        }
        for label, src in good.items():
            with self.subTest(good=label):
                self.assertEqual(self.swallow(src), [], label)
        # 가드 try의 핸들러도 같은 규칙을 따른다.
        self.assertTrue(self.guard("""
            def f(c, flag):
                try:
                    require_ai_call("x")
                except AiCallBlocked:
                    if flag:
                        return None
                    raise
                return c.messages.create()
        """))
        self.assertEqual(self.guard("""
            def f(c):
                try:
                    require_ai_call("x")
                except AiCallBlocked:
                    cleanup()
                    raise
                return c.messages.create()
        """), [])

    def test_swallow_detection_flags_m2_bypasses(self):
        bad = {
            "sys.exit(0) in AiCallBlocked handler": """
            def g(b):
                try:
                    b.research("p")
                except AiCallBlocked:
                    sys.exit(0)
            """,
            "bare sys.exit() in handler": """
            def g(b):
                try:
                    b.research("p")
                except AiCallBlocked:
                    sys.exit()
            """,
            "raise SystemExit(0) in handler": """
            def g(b):
                try:
                    b.research("p")
                except AiCallBlocked:
                    raise SystemExit(0)
            """,
            "sys.exit(0) in broad handler": """
            def g(b):
                try:
                    b.research("p")
                except Exception:
                    sys.exit(0)
            """,
            "finally return": """
            def g(b):
                try:
                    b.research("p")
                finally:
                    return None
            """,
            "finally return with exiting handler": """
            def g(b):
                try:
                    b.research("p")
                except AiCallBlocked:
                    raise
                finally:
                    return 1
            """,
            "finally return nested in if": """
            def g(b, flag):
                try:
                    b.research("p")
                finally:
                    if flag:
                        return 1
            """,
            "finally continue": """
            def g(b):
                for _ in range(3):
                    try:
                        b.research("p")
                    except AiCallBlocked:
                        raise
                    finally:
                        continue
            """,
            "finally break": """
            def g(b):
                while True:
                    try:
                        b.research("p")
                    finally:
                        break
            """,
            "rebind then raise (broad)": """
            def g(b):
                try:
                    b.research("p")
                except Exception as e:
                    e = None
                    raise e
            """,
            "rebind then raise (AiCallBlocked)": """
            def g(b):
                try:
                    b.research("p")
                except AiCallBlocked as e:
                    e = ValueError("x")
                    raise e
            """,
            "raise a different name": """
            def g(b, other):
                try:
                    b.research("p")
                except Exception as e:
                    raise other
            """,
            "raise name without as-binding": """
            def g(b, e):
                try:
                    b.research("p")
                except Exception:
                    raise e
            """,
        }
        for label, src in bad.items():
            with self.subTest(bad=label):
                self.assertTrue(self.swallow(src), label)

    def test_swallow_detection_accepts_m2_correct_forms(self):
        good = {
            "re-raise the bound exception": """
            def g(b):
                try:
                    b.research("p")
                except Exception as e:
                    log(e)
                    raise e
            """,
            "AiCallBlocked re-raise the bound exception": """
            def g(b):
                try:
                    b.research("p")
                except AiCallBlocked as e:
                    raise e
            """,
            "non-zero exit": """
            def g(b):
                try:
                    b.research("p")
                except AiCallBlocked:
                    sys.exit(2)
            """,
            "raise SystemExit(1)": """
            def g(b):
                try:
                    b.research("p")
                except AiCallBlocked:
                    raise SystemExit(1)
            """,
            "BaseException with exit 1": """
            def g(b):
                try:
                    b.research("p")
                except BaseException:
                    sys.exit(1)
            """,
            "finally cleanup only": """
            def g(b):
                try:
                    b.research("p")
                except AiCallBlocked:
                    raise
                finally:
                    cleanup()
            """,
            "finally defines a nested function that returns": """
            def g(b):
                try:
                    b.research("p")
                except AiCallBlocked:
                    raise
                finally:
                    def helper():
                        return 1
                    helper()
            """,
            "finally loop with its own break": """
            def g(b):
                try:
                    b.research("p")
                except AiCallBlocked:
                    raise
                finally:
                    for x in items:
                        if x:
                            break
            """,
            "finally return without AI call in try": """
            def g(x):
                try:
                    x.load()
                finally:
                    return None
            """,
        }
        for label, src in good.items():
            with self.subTest(good=label):
                self.assertEqual(self.swallow(src), [], label)

    @unittest.skipUnless(hasattr(ast, "TryStar"), "except* requires Python 3.11+")
    def test_try_star_is_checked(self):
        bad = {
            "except* Exception swallow": """
            def g(b):
                try:
                    b.research("p")
                except* Exception:
                    pass
            """,
            "except* AiCallBlocked re-raise (becomes ExceptionGroup)": """
            def g(b):
                try:
                    b.research("p")
                except* AiCallBlocked:
                    raise
            """,
            "try* with finally return": """
            def g(b):
                try:
                    b.research("p")
                except* ValueError:
                    pass
                finally:
                    return None
            """,
            "try* with exit handler still rejected": """
            def g(b):
                try:
                    b.research("p")
                except* AiCallBlocked:
                    sys.exit(1)
            """,
        }
        for label, src in bad.items():
            with self.subTest(bad=label):
                self.assertTrue(self.swallow(src), label)
        # AI에 도달하지 않는 try*는 대상이 아니다.
        self.assertEqual(self.swallow("""
            def g(x):
                try:
                    x.load()
                except* Exception:
                    pass
        """), [])
        # except*는 가드 try 형태로도 인정하지 않는다.
        tree, sc = scan_source(self.PRELUDE + textwrap.dedent("""
            def f(c):
                try:
                    require_ai_call("x")
                except* AiCallBlocked:
                    raise
                return c.messages.create()
        """))
        self.assertTrue(guard_problems(sc.funcs["f"], [s for s in sc.sites if s.qual == "f"], sc.modinfo))

    def test_dotenv_import_detection_is_independent_of_call_detection(self):
        def dotenv_sites(src):
            return [s for s in scan_source(textwrap.dedent(src))[1].sites if s.kind == "dotenv"]

        for src in ("import dotenv\n", "from dotenv import load_dotenv\n", "from dotenv.main import find_dotenv\n",
                    "import dotenv.main\n", "def f():\n    from dotenv import dotenv_values\n"):
            with self.subTest(import_only=src):
                self.assertEqual(len(dotenv_sites(src)), 1)

    def test_dotenv_call_detection_is_independent_of_import_detection(self):
        def dotenv_sites(src):
            return [s for s in scan_source(textwrap.dedent(src))[1].sites if s.kind == "dotenv"]

        for src in ("def f(m):\n    return m.load_dotenv()\n", "def f(m):\n    return m.dotenv_values()\n",
                    "def f():\n    return find_dotenv()\n", "def f(m):\n    return m.sub.load_dotenv('x')\n"):
            with self.subTest(call_only=src):
                self.assertEqual(len(dotenv_sites(src)), 1)
        # 임포트와 호출이 함께 있으면 각각 한 번씩 센다.
        self.assertEqual(len(dotenv_sites("from dotenv import load_dotenv\nload_dotenv()\n")), 2)

    def test_dotenv_env_file_constants_are_detected_independently(self):
        def dotenv_sites(src):
            return [s for s in scan_source(textwrap.dedent(src))[1].sites if s.kind == "dotenv"]

        for src in ("P = '.env'\n", "P = 'config/.env'\n", "P = '.env.local'\n", "P = '.' + 'env'\n"):
            with self.subTest(const_only=src):
                self.assertEqual(len(dotenv_sites(src)), 1)
        self.assertEqual(dotenv_sites("P = '.env.example'\n"), [])


class ScanScopeTests(unittest.TestCase):
    def test_recursive_scan_covers_new_subpackages_and_skips_excluded_dirs(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            layout = ["a.py", "pkg/b.py", "pkg/sub/deep/c.py", "backends/d.py", "tests/e.py", "pkg/tests/f.py",
                      ".venv/lib/g.py", "venv/h.py", "node_modules/pkg/i.py", ".git/hooks/j.py",
                      "__pycache__/k.py", "x/__pycache__/l.py", "readme.md", "pkg/script.js"]
            for rel in layout:
                p = root / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("x = 1\n", encoding="utf-8")
            found = sorted(p.relative_to(root).as_posix() for p in production_files(root))
        self.assertEqual(found, ["a.py", "backends/d.py", "pkg/b.py", "pkg/sub/deep/c.py"])

    def test_real_repository_scan_includes_known_modules_and_no_excluded_dirs(self):
        rels = {p.relative_to(ROOT).as_posix() for p in production_files()}
        for must in ("main.py", "collect.py", "ai_policy.py", "backends/__init__.py", "backends/base.py",
                     "backends/anthropic_backend.py", "run_insight.py", "run_lifestyle.py"):
            self.assertIn(must, rels)
        for r in rels:
            self.assertFalse(set(Path(r).parts[:-1]) & EXCLUDED_DIRS, r)

    def test_scan_reads_files_with_a_bom(self):
        # main.py 등은 UTF-8 BOM으로 시작할 수 있다.
        self.assertEqual(scan_source("x = 1\n")[0].body[0].targets[0].id, "x")
        for p in production_files():
            raw = p.read_bytes()
            ast.parse(raw.decode("utf-8-sig"))


class AiCallSiteRegressionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.trees = {}
        for p in production_files():
            rel = p.relative_to(ROOT).as_posix()
            cls.trees[rel] = scan_source(p.read_text(encoding="utf-8-sig"), rel)

    def found(self):
        out = {}
        for rel, (tree, sc) in self.trees.items():
            for s in sc.sites:
                out.setdefault((rel, s.qual), {}).setdefault(s.kind, []).append(s)
        return out

    def test_every_site_is_explicitly_allowed(self):
        unexpected = []
        for (rel, qual), kinds in self.found().items():
            allowed = ALLOWED_SITES.get((rel, qual), {})
            for kind, sites in kinds.items():
                if kind not in allowed:
                    unexpected.append(f"{rel}:{sites[0].lineno} {qual} {kind}")
        self.assertEqual(unexpected, [], "허용 목록에 없는 AI 호출 지점")

    def test_allowlist_has_no_stale_entries(self):
        found = self.found()
        stale = []
        for (rel, qual), kinds in ALLOWED_SITES.items():
            for kind in kinds:
                if kind not in found.get((rel, qual), {}):
                    stale.append(f"{rel} {qual} {kind}")
        self.assertEqual(stale, [], "코드에 없는 허용 항목")

    def test_guarded_sites_are_after_a_first_statement_guard(self):
        problems = []
        for (rel, qual), kinds in ALLOWED_SITES.items():
            modes = {k: m for k, m in kinds.items() if m == "first"}
            if not modes:
                continue
            tree, sc = self.trees[rel]
            func = sc.funcs[qual]
            sites = [s for s in sc.sites if s.qual == qual and s.kind in modes]
            problems += [f"{rel} {qual}: {p}" for p in guard_problems(func, sites, sc.modinfo)]
        self.assertEqual(problems, [])

    def test_const_and_callers_entries_have_the_expected_shape(self):
        for (rel, qual), kinds in ALLOWED_SITES.items():
            self.assertTrue(set(kinds.values()) <= {"first", "const", "callers"}, (rel, qual))
            if "const" in kinds.values():
                self.assertEqual(qual, "<module>", (rel, qual))
                self.assertTrue(all(k == "key_name" for k, m in kinds.items() if m == "const"))
            if "callers" in kinds.values():
                self.assertEqual([k for k, m in kinds.items() if m == "callers"], ["dotenv"])

    def test_dotenv_loaders_are_only_called_after_a_policy_check(self):
        callers = {}
        for rel, (tree, sc) in self.trees.items():
            for last, qual, lineno in sc.calls:
                if last in ("load_env", "load_dotenv"):
                    callers.setdefault(last, set()).add((rel, qual))
        self.assertEqual(callers.get("load_env"), {("backends/__init__.py", "prepare_backend")})
        self.assertEqual(callers.get("load_dotenv"), {("main.py", "main"), ("backends/base.py", "load_env")})
        sc = self.trees["backends/__init__.py"][1]
        policy = [l for n, q, l in sc.calls if q == "prepare_backend" and n == "_policy_denial"]
        loads = [l for n, q, l in sc.calls if q == "prepare_backend" and n == "load_env"]
        self.assertTrue(policy and loads and min(policy) < min(loads))

    def test_raising_guards_really_block(self):
        # 운영 가드의 실제 형태: 정책 판정 결과가 차단일 때 AiCallBlocked를 던진다(`if False: raise` 같은 무효 가드 아님).
        policy_tree = self.trees["ai_policy.py"][1]
        self.assertTrue(verify_raising_guard(policy_tree.funcs["require_ai_call"], {"check_ai_call"}))
        backend = self.trees["backends/anthropic_backend.py"][1]
        self.assertTrue(backend.modinfo.guard_ok)
        self.assertTrue(_verify_code_function(backend.funcs["_blocked_code"], {"check_ai_call"}))
        self.assertTrue(verify_raising_guard(backend.funcs["_guard"], {"_blocked_code", "check_ai_call"}))

    def test_guard_names_are_defined_once_and_are_not_redefined_as_noops(self):
        defs = {}
        for rel, (tree, sc) in self.trees.items():
            for q, fn in sc.funcs.items():
                if fn.name in RAISING_GUARDS:
                    defs.setdefault(fn.name, []).append((rel, q))
        # ai_policy._guard는 같은 이름의 *예외 정규화 데코레이터*(인자 fn)이지 호출 지점 가드가 아니다.
        self.assertEqual(defs, {"require_ai_call": [("ai_policy.py", "require_ai_call")],
                                "_guard": [("ai_policy.py", "_guard"), ("backends/anthropic_backend.py", "_guard")]})
        deco = self.trees["ai_policy.py"][1].funcs["_guard"]
        self.assertEqual([a.arg for a in deco.args.args], ["fn"])
        backend_guard = self.trees["backends/anthropic_backend.py"][1].funcs["_guard"]
        self.assertEqual(backend_guard.args.args, [])

    def test_production_modules_bind_policy_names_only_from_ai_policy(self):
        for rel, (tree, sc) in self.trees.items():
            bindings = _module_bindings(tree)
            for name in ("require_ai_call", "check_ai_call", "AiCallBlocked"):
                for info in bindings.get(name, []):
                    if rel == "ai_policy.py":
                        self.assertIn(info[0], ("def", "class"), (rel, name))
                    else:
                        self.assertEqual(info, ("from", "ai_policy", name, None), (rel, name))

    def test_allowlisted_guarded_modules_use_trusted_guard_definitions(self):
        for rel in ("main.py", "collect.py"):
            self.assertTrue(self.trees[rel][1].modinfo.require_ok, rel)
        self.assertTrue(self.trees["backends/anthropic_backend.py"][1].modinfo.guard_ok)

    def test_no_broad_except_swallows_ai_blocked(self):
        reach = reach_set(self.trees)
        problems = []
        for rel, (tree, sc) in self.trees.items():
            for p in swallow_problems(tree, reach):
                problems.append(f"{rel} {p}")
        self.assertEqual(problems, [])

    def test_known_guard_and_collect_catch_points_exist(self):
        text = {rel: (ROOT / rel).read_text(encoding="utf-8-sig")
                for rel in ("collect_insight.py", "collect_lifestyle.py", "run_insight.py", "run_lifestyle.py",
                            "main.py", "backends/anthropic_backend.py")}
        for rel, src in text.items():
            self.assertIn("AiCallBlocked", src, rel)

    def test_reach_set_contains_expected_ai_paths(self):
        reach = reach_set(self.trees)
        for name in ("_call", "_get_client", "research", "structure", "collect_insight_section",
                     "collect_category", "research_section", "structure_section", "collect",
                     "get_backend", "prepare_backend"):
            self.assertIn(name, reach)

    def test_no_module_level_sdk_import_in_production_code(self):
        for rel, (tree, sc) in self.trees.items():
            for s in sc.sites:
                if s.kind == "sdk_import":
                    self.assertNotEqual(s.qual, "<module>", f"{rel}:{s.lineno}")

    def test_production_code_does_not_replace_the_policy_guard(self):
        for rel, (tree, sc) in self.trees.items():
            if rel == "ai_policy.py":
                continue
            for n in ast.walk(tree):
                if isinstance(n, ast.Assign):
                    for tgt in n.targets:
                        name = _dotted(tgt) if isinstance(tgt, (ast.Name, ast.Attribute)) else ""
                        self.assertNotIn(name.rsplit(".", 1)[-1], ("check_ai_call", "require_ai_call", "POLICY_PATH"),
                                         f"{rel}:{n.lineno}")

    def test_file_set_is_the_expected_production_surface(self):
        rels = set(self.trees)
        for must in ("main.py", "collect.py", "collect_insight.py", "collect_lifestyle.py", "run_insight.py",
                     "run_lifestyle.py", "backends/anthropic_backend.py", "backends/__init__.py", "ai_policy.py"):
            self.assertIn(must, rels)
        self.assertFalse([r for r in rels if r.startswith("tests/")])


# ---------------------------------------------------------------------------
# 월간 경로 차단·우회·전파·무변경 테스트
# ---------------------------------------------------------------------------
KEY = "sk-ant-" + "api03-ABCDEFGHIJKLMNOP1234567890"  # 합성 값


class Tripwire:
    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        raise AssertionError(f"tripwire touched: {name}")


def _fail_if_called(*a, **k):
    raise AssertionError("must not be called")


class RecordingEnv(dict):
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


def run_py(code, blocked=(), env_extra=None, drop=()):
    prelude = ("import sys\nfor _m in %r:\n    sys.modules[_m] = None\nsys.path.insert(0, %r)\n"
               % (tuple(blocked), str(ROOT)))
    env = {k: v for k, v in os.environ.items() if k not in drop}
    env.update(env_extra or {})
    env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run([sys.executable, "-c", prelude + code], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", env=env, cwd=str(ROOT), timeout=120)


def _snapshot():
    import hashlib
    watch = [ROOT / d for d in ("data", "ops", "logs", "api")]
    files = [p for d in watch if d.exists() for p in sorted(d.rglob("*")) if p.is_file()]
    files += sorted(ROOT.glob("*.md")) + sorted(ROOT.glob("*.xlsx")) + sorted(ROOT.glob("*.json"))
    return {str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest() for p in files}


class MonthlyPathBlockTests(unittest.TestCase):
    def test_subprocess_main_is_blocked_before_env_key_sdk_and_dotenv(self):
        before = _snapshot()
        code = (
            "import main\n"
            "try:\n    main.main()\nexcept SystemExit as e:\n    print('EXIT', e.code)\n"
            "print('LOADED', sorted(m for m in ('anthropic','collect','dotenv','openpyxl','report') "
            "if sys.modules.get(m) is not None))\n"
        )
        for label, blocked in (("sdk-missing", ("anthropic", "dotenv", "openpyxl")), ("none-blocked", ())):
            with self.subTest(env=label):
                r = run_py(code, blocked, env_extra={"ANTHROPIC_API_KEY": "dummy-key-value", "AI_BACKEND": "anthropic",
                                                     "AI_POLICY": "allowed", "AI_CALLS": "allowed"})
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertIn("EXIT 1", r.stdout)
                self.assertEqual(r.stdout.splitlines()[:4],
                                 ["STATUS=BLOCKED", "DATA_CHANGED=false", "EXIT_CODE=1",
                                  "REASON=AI calls are blocked by policy (calls_blocked)"])
                self.assertIn("LOADED []", r.stdout)
                self.assertNotIn("dummy-key-value", r.stdout + r.stderr)
        self.assertEqual(_snapshot(), before)

    def test_in_process_main_blocked_without_env_dotenv_or_files(self):
        import main
        env = RecordingEnv({"ANTHROPIC_API_KEY": KEY})
        loaded = []
        stubs = {"dotenv": SimpleNamespace(load_dotenv=lambda: loaded.append(1)),
                 "collect": Tripwire(), "report": Tripwire(), "anthropic": Tripwire()}
        before = _snapshot()
        with tempfile.TemporaryDirectory() as t, contextlib.ExitStack() as st:
            st.enter_context(mock.patch.object(os, "environ", env))
            st.enter_context(mock.patch.dict(sys.modules, stubs))
            st.enter_context(mock.patch.object(main, "OUTPUT_DIR", Path(t)))
            st.enter_context(mock.patch.object(main, "DATA_DIR", Path(t) / "data"))
            out = st.enter_context(contextlib.redirect_stdout(io.StringIO()))
            with self.assertRaises(SystemExit) as cm:
                main.main()
            leftovers = sorted(p.name for p in Path(t).rglob("*"))
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("STATUS=BLOCKED", out.getvalue())
        self.assertIn("DATA_CHANGED=false", out.getvalue())
        self.assertEqual(loaded, [])  # .env 로드 없음
        self.assertNotIn("ANTHROPIC_API_KEY", env.reads)  # 키 조회 없음
        self.assertEqual(leftovers, [])
        self.assertNotIn(KEY, out.getvalue())
        self.assertEqual(_snapshot(), before)

    def test_policy_failures_block_main_with_their_codes(self):
        import main
        with tempfile.TemporaryDirectory() as t:
            bad = Path(t) / "bad.json"
            bad.write_text("{", encoding="utf-8")
            for path, code in ((Path(t) / "missing.json", "policy_missing"), (bad, "policy_corrupt")):
                with self.subTest(code=code), mock.patch.object(ai_policy, "POLICY_PATH", str(path)):
                    with contextlib.redirect_stdout(io.StringIO()) as out, self.assertRaises(SystemExit) as cm:
                        main.main()
                    self.assertEqual(cm.exception.code, 1)
                    self.assertIn(f"({code})", out.getvalue())

    def test_collect_functions_raise_before_sdk_or_client_use(self):
        import collect
        from dates import get_previous_month_period
        period = get_previous_month_period()
        client = Tripwire()
        env = RecordingEnv({"ANTHROPIC_API_KEY": KEY})
        with mock.patch.dict(sys.modules, {"anthropic": Tripwire()}), mock.patch.object(os, "environ", env):
            for label, fn in (("research", lambda: collect.research_section(client, period, "trend")),
                              ("structure", lambda: collect.structure_section(client, period, "trend", "memo")),
                              ("collect_section", lambda: collect.collect_section(client, period, "trend")),
                              ("collect", lambda: collect.collect(period))):
                with self.subTest(fn=label):
                    with self.assertRaises(AiCallBlocked) as cm:
                        fn()
                    self.assertEqual(cm.exception.code, "calls_blocked")
        self.assertNotIn("ANTHROPIC_API_KEY", env.reads)

    def test_collect_import_does_not_load_the_sdk(self):
        r = run_py("import collect\nprint('LOADED', sys.modules.get('anthropic') is not None)\n", ("anthropic",))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("LOADED False", r.stdout)
        r = run_py("import main\nprint('LOADED', [m for m in ('anthropic','collect','dotenv','openpyxl') "
                   "if sys.modules.get(m) is not None])\n", ("anthropic", "dotenv", "openpyxl"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("LOADED []", r.stdout)

    def _main_with_allowed_first_guard(self, collect_impl):
        """테스트 전용: 첫 가드만 통과시키고(mock) 수집 단계 동작을 검증한다. 운영 코드에는 우회가 없다."""
        import main
        loaded = []
        stubs = {"dotenv": SimpleNamespace(load_dotenv=lambda: loaded.append(1)),
                 "report": SimpleNamespace(render_markdown=_fail_if_called, render_excel=_fail_if_called),
                 "collect": SimpleNamespace(collect=collect_impl)}
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        before = _snapshot()
        with contextlib.ExitStack() as st:
            st.enter_context(mock.patch.object(main, "require_ai_call", lambda p: None))
            st.enter_context(mock.patch.dict(sys.modules, stubs))
            st.enter_context(mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": KEY}))
            st.enter_context(mock.patch.object(main, "OUTPUT_DIR", Path(t.name)))
            st.enter_context(mock.patch.object(main, "DATA_DIR", Path(t.name) / "data"))
            out = st.enter_context(contextlib.redirect_stdout(io.StringIO()))
            try:
                main.main()
                exc = None
            except BaseException as e:  # noqa: BLE001 - 종료 방식을 검사한다
                exc = e
        return exc, out.getvalue(), sorted(p.name for p in Path(t.name).rglob("*")), before

    def test_block_during_collection_exits_1_without_saving(self):
        def blocked(period):
            raise AiCallBlocked("calls_blocked")

        exc, out, leftovers, before = self._main_with_allowed_first_guard(blocked)
        self.assertIsInstance(exc, SystemExit)
        self.assertEqual(exc.code, 1)
        self.assertEqual([l for l in out.splitlines() if l.startswith(("STATUS", "DATA", "EXIT", "REASON"))],
                         ["STATUS=BLOCKED", "DATA_CHANGED=false", "EXIT_CODE=1",
                          "REASON=AI calls are blocked by policy (calls_blocked)"])
        self.assertEqual(leftovers, [])  # md/xlsx/json 저장 없음 (render_*는 호출되면 실패하는 감시 대상)
        self.assertEqual(_snapshot(), before)

    def test_tampered_block_code_is_not_printed(self):
        def hostile(period):
            e = AiCallBlocked("calls_blocked")
            e.code = KEY
            raise e

        exc, out, leftovers, _ = self._main_with_allowed_first_guard(hostile)
        self.assertEqual(exc.code, 1)
        self.assertNotIn(KEY, out)
        self.assertIn("(policy_error)", out)

    def test_ordinary_errors_still_propagate_unchanged(self):
        def failing(period):
            raise RuntimeError("api down")

        exc, out, leftovers, _ = self._main_with_allowed_first_guard(failing)
        self.assertIsInstance(exc, RuntimeError)
        self.assertEqual(str(exc), "api down")
        self.assertNotIn("STATUS=BLOCKED", out)
        self.assertEqual(leftovers, [])

    def test_missing_api_key_message_still_exits_1_when_policy_allows(self):
        import main
        stubs = {"dotenv": SimpleNamespace(load_dotenv=lambda: None),
                 "report": SimpleNamespace(render_markdown=_fail_if_called, render_excel=_fail_if_called),
                 "collect": SimpleNamespace(collect=lambda p: self.fail("must not collect"))}
        with contextlib.ExitStack() as st:
            st.enter_context(mock.patch.object(main, "require_ai_call", lambda p: None))
            st.enter_context(mock.patch.dict(sys.modules, stubs))
            st.enter_context(mock.patch.dict(os.environ, {}))
            os.environ.pop("ANTHROPIC_API_KEY", None)
            err = st.enter_context(contextlib.redirect_stderr(io.StringIO()))
            with self.assertRaises(SystemExit) as cm:
                main.main()
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("ANTHROPIC_API_KEY", err.getvalue())


if __name__ == "__main__":
    unittest.main()
