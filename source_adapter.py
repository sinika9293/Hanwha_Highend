"""P9-1: 출처 Adapter 공통 계약 (순수 함수·데이터 형식만. 네트워크·파일·환경변수·AI 없음).

Adapter는 **이미 받아 온 응답 본문(bytes)** 을 표준 항목(`RawEntry`)으로 바꾸는 파서일 뿐이다. 조회(HTTP)·출처 허용 판정·robots·이용 범위는
이 모듈의 일이 아니다 — P5 `SafeFetcher`와 Source Registry가 맡고(`collection_pipeline`이 연결한다), Adapter는 그 결과만 받는다.

공통 데이터 계약
- `RawEntry`: 출처 식별자, URL(공개 URL 규칙 통과), 제목, 발행일 원문 표기, 요약, 본문, 원본 목록 URL(`origin_url`).
  없는 값은 `None`이며 Adapter가 만들어 내지 않는다.
- `AdapterResult`: 결과 코드 + 통과한 항목 + 거부된 항목(위치와 고정 코드). 실패해도 예외를 던지지 않는다.
- 고정 코드: `RESULT_CODES`(결과 전체), `ENTRY_CODES`(항목 거부 사유). 입력 값은 코드에 담지 않는다.

모든 Adapter 구현은 `SourceAdapter`를 따르고 `parse(source_id, payload, base_url=..., max_entries=...)` 하나만 구현한다.
"""

from __future__ import annotations

import html
import re
import unicodedata
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import urljoin

import public_validation

MAX_PAYLOAD_BYTES = 1_048_576
MAX_ENTRIES = 100
TITLE_MAX = 300
SUMMARY_MAX = 1000
BODY_MAX = 20000

RESULT_CODES = ("ok", "empty", "invalid_input", "payload_too_large", "payload_not_text", "parse_failed", "unsupported_format",
                "format_mismatch", "doctype_forbidden")
ENTRY_CODES = ("url_invalid", "title_invalid", "entry_not_object", "too_many_entries")

_CTRL = re.compile("[\x00-\x08\x0b-\x1f\x7f‪-‮⁦-⁩​-‏﻿]")
_WS = re.compile(r"\s+")


@dataclass(frozen=True)
class RawEntry:
    source_id: str
    url: str
    title: str
    published_raw: str | None = None
    summary: str | None = None
    body: str | None = None
    origin_url: str = ""


@dataclass(frozen=True)
class Rejected:
    index: int  # 입력 안에서의 순서(0부터)
    code: str  # ENTRY_CODES 중 하나


@dataclass(frozen=True)
class AdapterResult:
    code: str  # RESULT_CODES 중 하나
    entries: tuple = ()
    rejected: tuple = ()
    total_seen: int = 0


class _TextExtractor(HTMLParser):
    _SKIP = frozenset({"script", "style", "noscript", "template", "iframe", "svg"})

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in self._SKIP:
            self._skip += 1
        elif tag in ("br", "p", "div", "li", "tr", "h1", "h2", "h3", "h4"):
            self.parts.append(" ")

    def handle_endtag(self, tag):
        if tag in self._SKIP and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def clean_text(value, max_len: int) -> str | None:
    """HTML 조각·엔티티·제어문자·연속 공백을 정리한 한 줄 텍스트(없거나 비면 None). 길이는 `max_len`에서 자른다(내용을 덧붙이지 않는다)."""
    if value is None or not isinstance(value, str):
        return None
    text = value
    if "<" in text or "&" in text:
        p = _TextExtractor()
        try:
            p.feed(text)
            p.close()
            text = "".join(p.parts)
        except Exception:
            text = html.unescape(re.sub(r"<[^>]*>", " ", text))
    text = _WS.sub(" ", _CTRL.sub("", unicodedata.normalize("NFC", text))).strip()
    return text[:max_len] if text else None


def make_entry(source_id, url, title, *, base_url: str = "", published_raw=None, summary=None, body=None, origin_url: str = ""):
    """원시 값 → (RawEntry | None, 거부 코드 | None). URL은 `base_url`로 절대화한 뒤 공개 URL 규칙(HTTPS, 쿼리·프래그먼트 없음 등)을 통과해야 한다."""
    if not isinstance(url, str) or not url.strip():
        return None, "url_invalid"
    try:
        absolute = urljoin(base_url, url.strip()) if base_url else url.strip()
        clean_url = public_validation.validate_url(absolute)
    except (public_validation.ValidationError, ValueError):
        return None, "url_invalid"
    clean_title = clean_text(title, TITLE_MAX + 1)
    if clean_title is None or len(clean_title) > TITLE_MAX:
        return None, "title_invalid"
    raw_date = clean_text(published_raw, 80) if published_raw is not None else None
    return RawEntry(source_id=source_id, url=clean_url, title=clean_title, published_raw=raw_date,
                    summary=clean_text(summary, SUMMARY_MAX), body=clean_text(body, BODY_MAX), origin_url=origin_url), None


def check_payload(payload):
    """응답 본문 점검. (텍스트 | None, 코드). bytes만 받고, 크기 제한을 넘거나 UTF-8이 아니면 거부한다."""
    if not isinstance(payload, (bytes, bytearray)):
        return None, "invalid_input"
    if len(payload) > MAX_PAYLOAD_BYTES:
        return None, "payload_too_large"
    try:
        return bytes(payload).decode("utf-8-sig"), None
    except UnicodeDecodeError:
        return None, "payload_not_text"


def validate_entry(entry) -> str:
    """Adapter 구현체가 만든 항목을 공통 계약으로 다시 검사한다(제3의 Adapter도 같은 규칙을 지키게 한다). 통과하면 'ok', 아니면 ENTRY_CODES 중 하나."""
    if not isinstance(entry, RawEntry):
        return "entry_not_object"
    if not all(isinstance(x, str) for x in (entry.source_id, entry.url, entry.title, entry.origin_url)):
        return "entry_not_object"
    for opt in (entry.published_raw, entry.summary, entry.body):
        if opt is not None and not isinstance(opt, str):
            return "entry_not_object"
    try:
        if public_validation.validate_url(entry.url) != entry.url:
            return "url_invalid"
    except (public_validation.ValidationError, ValueError):
        return "url_invalid"
    if not entry.title.strip() or len(entry.title) > TITLE_MAX or _CTRL.search(entry.title):
        return "title_invalid"
    return "ok"


class SourceAdapter:
    """모든 Adapter의 공통 인터페이스. 서브클래스는 `kind`와 `_parse`만 구현한다. `parse`는 어떤 입력에도 예외를 던지지 않는다."""

    kind = "base"

    def parse(self, source_id, payload, *, base_url: str = "", max_entries: int = MAX_ENTRIES) -> AdapterResult:
        if not isinstance(source_id, str) or not source_id or not isinstance(max_entries, int) or not 1 <= max_entries <= MAX_ENTRIES:
            return AdapterResult("invalid_input")
        text, code = check_payload(payload)
        if code:
            return AdapterResult(code)
        try:
            rows = self._parse(source_id, text, base_url)
        except _AdapterError as e:
            return AdapterResult(e.code)
        except Exception:
            return AdapterResult("parse_failed")
        return self._finish(rows, max_entries)

    def _parse(self, source_id, text, base_url):  # pragma: no cover - 서브클래스가 구현
        raise NotImplementedError

    @staticmethod
    def _finish(rows, max_entries) -> AdapterResult:
        """rows = [(RawEntry | None, 거부 코드 | None), ...] → 최대 `max_entries`건까지 통과시키고 나머지는 `too_many_entries`로 거부한다."""
        entries, rejected = [], []
        for i, (entry, code) in enumerate(rows):
            if entry is None:
                rejected.append(Rejected(i, code if code in ENTRY_CODES else "entry_not_object"))
            elif len(entries) >= max_entries:
                rejected.append(Rejected(i, "too_many_entries"))
            else:
                entries.append(entry)
        return AdapterResult("ok" if entries else "empty", tuple(entries), tuple(rejected), len(rows))


class _AdapterError(Exception):
    """Adapter 내부용: 결과 코드를 가진 예외(바깥으로 나가지 않는다)."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code
