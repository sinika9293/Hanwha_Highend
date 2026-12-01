"""Anthropic 어댑터 — SDK 임포트·API 키·모델 환경변수 처리를 이 파일 안에 격리한다.

- 이 모듈을 임포트해도 anthropic SDK는 임포트되지 않는다 (호출 시점에 지연 임포트).
- 프롬프트·모델 기본값은 보호 파일 collect.py의 상수를 그대로 쓰되, 어댑터 안에서만 지연 로드한다
  (collect.py는 최상단에서 anthropic을 임포트하므로 SDK가 있을 때만 로드된다).
- 모든 진입점(available/_consts/_get_client/_call/research/structure)은 **첫 동작**으로 AI 정책
  (`ai_policy`)을 확인한다. 정책이 막으면 SDK 임포트·환경변수/API 키 접근·클라이언트 생성·`collect`
  임포트 전에 중단한다. schema v1에서는 항상 차단이다.
- 차단은 `AiCallBlocked`(고정 코드만 담음)로 나타나며 BackendError 계열로 변환·삼키지 않는다.
"""

from __future__ import annotations

import importlib.util
import os

from ai_policy import AiCallBlocked, check_ai_call

from .base import BackendCallError, BackendError, BackendUnavailable, mask_secrets

KEY_ENV = "ANTHROPIC_API_KEY"
PROVIDER_ID = "anthropic"


def _blocked_code() -> str | None:
    """정책이 막으면 고정 사유 코드, 허용이면 None. 환경·SDK·키를 읽지 않는다."""
    decision = check_ai_call(PROVIDER_ID)
    return None if decision.allowed else decision.code


def _guard() -> None:
    """호출 지점 가드: 정책이 막으면 AiCallBlocked. 반드시 `try` 밖 첫 동작으로 호출한다."""
    code = _blocked_code()
    if code is not None:
        raise AiCallBlocked(code)


def _load_collect_constants():
    import collect  # 지연 임포트: SDK가 있어야만 성공한다

    return collect


class AnthropicBackend:
    name = PROVIDER_ID

    def __init__(self, client_factory=None, environ=None, constants=None):
        self._client_factory = client_factory
        self._environ = os.environ if environ is None else environ
        self._constants = constants
        self._client = None

    def available(self) -> tuple[bool, str]:
        code = _blocked_code()  # 정책 확인이 SDK 탐색·API 키 조회보다 먼저다
        if code is not None:
            return False, f"AI calls are blocked by policy ({code})"
        if self._client_factory is None and importlib.util.find_spec("anthropic") is None:
            return False, "anthropic SDK is not installed (pip install -r requirements.txt)"
        if not self._environ.get(KEY_ENV):
            return False, f"{KEY_ENV} is not set"
        return True, "ok"

    def _consts(self):
        _guard()
        if self._constants is None:
            try:
                self._constants = _load_collect_constants()
            except ImportError as e:
                raise BackendUnavailable(f"anthropic SDK is not installed ({e.__class__.__name__})") from None
        return self._constants

    def _get_client(self):
        _guard()  # 캐시된 클라이언트가 있어도 매번 확인한다
        if self._client is None:
            ok, reason = self.available()
            if not ok:
                raise BackendUnavailable(reason)
            if self._client_factory is not None:
                self._client = self._client_factory()
            else:
                try:
                    from anthropic import Anthropic
                except ImportError:
                    raise BackendUnavailable("anthropic SDK is not installed") from None
                self._client = Anthropic()  # ANTHROPIC_API_KEY 환경변수를 SDK가 직접 사용
        return self._client

    def _call(self, **kwargs):
        _guard()  # try 밖: 아래 광범위한 예외 변환에 걸리지 않게 한다
        try:
            return self._get_client().messages.create(**kwargs)
        except (BackendError, AiCallBlocked):
            raise
        except Exception as e:
            raise BackendCallError(f"{type(e).__name__}: {mask_secrets(e, self._environ)}") from None

    def research(self, user_prompt: str, *, max_searches: int | None = None) -> str:
        _guard()
        c = self._consts()
        response = self._call(
            model=c.MODEL_RESEARCH,
            max_tokens=8000,
            system=c.RESEARCH_SYSTEM_PROMPT,
            tools=[
                {
                    "type": "web_search_20250305",
                    "name": "web_search",
                    "max_uses": max_searches if max_searches is not None else c.MAX_SEARCHES_PER_SECTION,
                    "user_location": {"type": "approximate", "country": "KR"},
                }
            ],
            messages=[{"role": "user", "content": user_prompt}],
        )
        return "\n\n".join(b.text for b in response.content if b.type == "text").strip()

    def structure(self, user_prompt: str, tool: dict) -> dict:
        _guard()
        c = self._consts()
        response = self._call(
            model=c.MODEL_STRUCTURE,
            max_tokens=8000,
            system=c.STRUCTURE_SYSTEM_PROMPT,
            tools=[tool],
            tool_choice={"type": "tool", "name": tool["name"]},
            messages=[{"role": "user", "content": user_prompt}],
        )
        for block in response.content:
            if block.type == "tool_use" and block.name == tool["name"]:
                return block.input
        raise BackendCallError(f"structure step returned no {tool['name']} tool call")
