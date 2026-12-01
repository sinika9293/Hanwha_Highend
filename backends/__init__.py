"""AI 백엔드 레지스트리와 실행 진입 헬퍼.

기본값은 비활성(none)이다. 등록된 백엔드는 none, anthropic 둘뿐이며
신규 공급자는 사용자 별도 승인 없이 추가하지 않는다.

AI 호출 정책(`ai_policy`)은 `none`이 아닌 모든 백엔드 선택의 첫 단계다. 정책이 막으면 `.env` 로드,
API 키 조회, SDK 임포트, 백엔드 생성보다 먼저 중단한다. schema v1에서는 항상 차단이다.
"""

from __future__ import annotations

from ai_policy import CODES, AiCallBlocked, check_ai_call

from .anthropic_backend import AnthropicBackend
from .base import (
    AIBackend,
    BackendCallError,
    BackendDisabled,
    BackendError,
    BackendUnavailable,
    UnknownBackend,
    load_env,
    mask_secrets,
    resolve_backend_name,
)
from .null_backend import NullBackend

BACKENDS = {"none": NullBackend, "anthropic": AnthropicBackend}


def _policy_denial(name) -> str | None:
    """`none`이 아닌 백엔드 이름에 대한 정책 판정. 막히면 고정 사유 코드, 허용이면 None."""
    decision = check_ai_call(name)
    return None if decision.allowed else decision.code


def get_backend(name: str | None = None) -> AIBackend:
    if name is None:
        name = resolve_backend_name()
    elif type(name) is str:
        name = name.strip().lower()
    if name != "none":
        code = _policy_denial(name)  # 레지스트리 조회·팩토리 호출보다 먼저
        if code is not None:
            raise AiCallBlocked(code)
    factory = BACKENDS.get(name)
    if factory is None:
        raise UnknownBackend(f"unknown AI_BACKEND {name!r} (allowed: {', '.join(sorted(BACKENDS))})")
    return factory()


def _report(log, status: str, changed: str, code: int, reason: str, *, fixed: bool = False) -> None:
    log(f"STATUS={status}")
    log(f"DATA_CHANGED={changed}")
    log(f"EXIT_CODE={code}")
    # fixed=True: 코드 안의 고정 문장만 담으므로 마스킹이 필요 없다 (마스킹은 환경의 API 키를 읽는다).
    log(f"REASON={reason if fixed else mask_secrets(reason)}")


_SKIPPED_REASON = "AI_BACKEND is unset or 'none'; nothing was collected or modified"


def _report_skipped(log) -> tuple:
    _report(log, "SKIPPED", "false", 0, _SKIPPED_REASON, fixed=True)
    return None, 0


def _report_blocked(log, code) -> tuple:
    # 출력 직전 재검증: 고정 코드(CODES)가 아니면 값을 출력하지 않고 policy_error로 치환한다.
    safe = code if type(code) is str and code in CODES else "policy_error"
    _report(log, "BLOCKED", "false", 1, f"AI calls are blocked by policy ({safe})", fixed=True)
    return None, 1


def report_blocked(code, log=print) -> int:
    """수집 도중 정책 차단(AiCallBlocked)을 prepare_backend와 같은 형식으로 보고한다. 종료 코드를 반환."""
    return _report_blocked(log, code)[1]


def prepare_backend(log=print):
    """실행 시작 시 백엔드를 결정한다. 반환: (backend | None, exit_code | None).

    - none        -> (None, 0)  STATUS=SKIPPED, 데이터 무변경
    - 정책 차단    -> (None, 1)  STATUS=BLOCKED, 데이터 무변경 (고정 사유 코드만)
    - 오류/사용불가 -> (None, 1)  STATUS=ERROR, 데이터 무변경
    - 사용 가능    -> (backend, None)

    백엔드 이름은 **프로세스 환경의 AI_BACKEND**에서만 읽는다. `.env`는 정책이 허용한 뒤에만 로드하므로
    `.env`의 값으로 정책 확인을 우회할 수 없고, 차단·none 경로에서는 `.env`와 API 키를 읽지 않는다.
    """
    name = resolve_backend_name()
    if name == "none":
        return _report_skipped(log)
    code = _policy_denial(name)
    if code is not None:
        return _report_blocked(log, code)

    load_env()  # 정책이 허용한 경우에만 (schema v1에서는 도달하지 않는다)
    name = resolve_backend_name()
    if name == "none":
        return _report_skipped(log)
    try:
        backend = get_backend(name)  # .env가 이름을 바꿨다면 새 이름도 정책을 다시 거친다
    except AiCallBlocked as e:
        return _report_blocked(log, e.code)
    except UnknownBackend as e:
        _report(log, "ERROR", "false", 1, str(e))
        return None, 1
    ok, reason = backend.available()
    if not ok:
        _report(log, "ERROR", "false", 1, f"AI_BACKEND={name}: {reason}")
        return None, 1
    return backend, None


__all__ = [
    "AIBackend", "AnthropicBackend", "BACKENDS", "BackendCallError", "BackendDisabled", "BackendError",
    "BackendUnavailable", "NullBackend", "UnknownBackend", "get_backend", "load_env", "mask_secrets",
    "prepare_backend", "report_blocked", "resolve_backend_name",
]
