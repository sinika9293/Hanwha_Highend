"""출처 Registry (기본 차단, 표준 라이브러리 + P5-1 검증 모듈만 사용, 네트워크·환경변수 접근 없음).

`ops/source_registry.json`은 **비어 있는 상태로 시작**한다. 등록되지 않았거나, 비활성이거나, 라이선스가 불명·미승인이거나,
스키마 검증에 실패한 출처는 모두 차단한다. 파일 누락·손상·중복 키·알 수 없는 필드도 차단이다(fail-closed).
어떤 입력으로도 이 모듈이 출처를 활성화하지 않는다: 활성화는 Registry 파일을 승인된 PR로 바꿀 때만 가능하다.

파일 형식 (schema_version 1)
    {"schema_version": 1, "sources": [ <source>, ... ]}

    <source> = {
      "id": 소문자·숫자·밑줄 식별자,                      "name": 표시 이름(공개 안전 텍스트),
      "enabled": true|false,                               "domains": [공개 호스트명, ...]   (정확히 일치, 하위 도메인 불포함),
      "license": {"status": approved|pending|denied|unknown,
                  "type": public_domain|open_license|contract|terms_permit|unknown,
                  "evidence_url": https URL | "", "reviewed_on": YYYY-MM-DD | "", "reviewed_by": 증빙 참조 | ""},
      "permitted_use": [link|title|summary|excerpt|full_text, ...],
      "attribution": {"required": true|false, "text": 출처 표시 문구 | ""}
    }

교차 규칙 (위반하면 Registry 전체를 거부한다)
- `enabled: true`는 license.status == approved, license.type != unknown, 증빙 URL·검토일·검토자 모두 유효, permitted_use가
  비어 있지 않고 `attribution.required`이면 표시 문구가 있을 때만 허용한다.
- `status: approved`는 type이 unknown일 수 없고 증빙 3종이 모두 있어야 한다. denied/unknown은 enabled일 수 없다.
- `full_text`/`excerpt` 이용은 type이 public_domain·open_license·contract일 때만 허용한다(terms_permit 불가).
- 출처 ID와 도메인은 Registry 전체에서 유일해야 한다(모호한 소유권 거부). 한 출처라도 잘못되면 전체를 거부한다.

공개 링크 검사
`check_public_link(url)`은 `public_validation.validate_url`로 신규 기사 URL을 저장·공개 전에 검증한다. 부적합하면 빈 문자열과
사유 코드를 돌려주며, 호출자는 기사 데이터는 보존하고 링크만 비운다. 기존(레거시) 데이터는 이 모듈이 읽거나 바꾸지 않는다.
"""

from __future__ import annotations

import functools
import os
from dataclasses import dataclass
from urllib.parse import urlsplit

import strict_json
from public_validation import (
    ValidationError,
    validate_date,
    validate_enum,
    validate_hostname,
    validate_id,
    validate_ref,
    validate_text,
    validate_url,
)

REGISTRY_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ops", "source_registry.json")

SCHEMA_VERSION = 1
MAX_SOURCES = 200
MAX_DOMAINS = 10
NAME_MAX = 80
ATTRIBUTION_MAX = 160

LICENSE_STATUSES = ("approved", "pending", "denied", "unknown")
LICENSE_TYPES = ("public_domain", "open_license", "contract", "terms_permit", "unknown")
USES = ("link", "title", "summary", "excerpt", "full_text")
FULL_TEXT_LICENSES = frozenset({"public_domain", "open_license", "contract"})
RICH_USES = frozenset({"excerpt", "full_text"})

_TOP_KEYS = frozenset({"schema_version", "sources"})
_SOURCE_KEYS = frozenset({"id", "name", "enabled", "domains", "license", "permitted_use", "attribution"})
_LICENSE_KEYS = frozenset({"status", "type", "evidence_url", "reviewed_on", "reviewed_by"})
_ATTRIBUTION_KEYS = frozenset({"required", "text"})

CODES = (
    "registry_missing",
    "registry_corrupt",
    "registry_schema",
    "registry_error",
    "source_invalid",
    "source_unregistered",
    "source_disabled",
    "license_unverified",
    "use_not_permitted",
    "url_invalid",
)


class RegistryError(ValueError):
    """고정 코드만 담는 Registry 오류."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Source:
    id: str
    name: str
    enabled: bool
    domains: tuple
    license_status: str
    license_type: str
    evidence_url: str
    reviewed_on: str
    reviewed_by: str
    permitted_use: tuple
    attribution_required: bool
    attribution_text: str


@dataclass(frozen=True)
class Registry:
    sources: tuple

    def by_id(self, source_id):
        for s in self.sources:
            if s.id == source_id:
                return s
        return None

    def by_domain(self, host):
        for s in self.sources:
            if host in s.domains:
                return s
        return None


@dataclass(frozen=True)
class Decision:
    allowed: bool
    code: str  # 허용이면 "ok"
    source_id: str = ""
    attribution: str = ""  # 허용이고 출처 표시가 필요할 때만 값이 있다


# ---------------------------------------------------------------------------
# 파싱·검증
# ---------------------------------------------------------------------------


def _schema_error():
    return RegistryError("registry_schema")


def _exact(raw, keys):
    if not isinstance(raw, dict) or set(raw) != set(keys):
        raise _schema_error()


def _checked(fn, *args, **kwargs):
    """P5-1 검증기를 호출하고 실패를 고정 코드 오류로 바꾼다(입력 값·원인 체인을 남기지 않는다)."""
    failed = False
    result = None
    try:
        result = fn(*args, **kwargs)
    except ValidationError:
        failed = True
    if failed:
        raise _schema_error()
    return result


def _optional(value, fn):
    """빈 문자열은 '없음'으로 허용하고, 값이 있으면 검증한다."""
    if isinstance(value, str) and value == "":
        return ""
    return _checked(fn, value)


def _bool(value):
    if type(value) is not bool:
        raise _schema_error()
    return value


def _unique_enum_list(value, allowed, *, min_items=0, max_items=len(USES)):
    if type(value) is not list or not (min_items <= len(value) <= max_items):
        raise _schema_error()
    items = tuple(_checked(validate_enum, v, allowed) for v in value)
    if len(set(items)) != len(items):
        raise _schema_error()
    return items


def _parse_source(raw) -> Source:
    _exact(raw, _SOURCE_KEYS)
    source_id = _checked(validate_id, raw["id"])
    name = _checked(validate_text, raw["name"], max_length=NAME_MAX)
    enabled = _bool(raw["enabled"])

    domains_raw = raw["domains"]
    if type(domains_raw) is not list or not 1 <= len(domains_raw) <= MAX_DOMAINS:
        raise _schema_error()
    domains = tuple(_checked(validate_hostname, d) for d in domains_raw)
    if len(set(domains)) != len(domains):
        raise _schema_error()

    lic = raw["license"]
    _exact(lic, _LICENSE_KEYS)
    status = _checked(validate_enum, lic["status"], LICENSE_STATUSES)
    ltype = _checked(validate_enum, lic["type"], LICENSE_TYPES)
    evidence = _optional(lic["evidence_url"], validate_url)
    reviewed_on = _optional(lic["reviewed_on"], validate_date)
    reviewed_by = _optional(lic["reviewed_by"], validate_ref)

    uses = _unique_enum_list(raw["permitted_use"], USES)

    attr = raw["attribution"]
    _exact(attr, _ATTRIBUTION_KEYS)
    attr_required = _bool(attr["required"])
    attr_text = _checked(validate_text, attr["text"], max_length=ATTRIBUTION_MAX, allow_empty=True)

    # 교차 규칙
    if status == "approved" and (ltype == "unknown" or not (evidence and reviewed_on and reviewed_by)):
        raise _schema_error()
    if attr_required and not attr_text:
        raise _schema_error()
    if (set(uses) & RICH_USES) and ltype not in FULL_TEXT_LICENSES:
        raise _schema_error()
    if enabled and (status != "approved" or ltype == "unknown" or not uses):
        raise _schema_error()

    return Source(source_id, name, enabled, domains, status, ltype, evidence, reviewed_on, reviewed_by,
                  uses, attr_required, attr_text)


def parse_registry(data) -> Registry:
    """이미 파싱된 JSON 객체를 검증한다. 어떤 출처라도 잘못이면 전체를 거부한다."""
    _exact(data, _TOP_KEYS)
    version = data["schema_version"]
    if type(version) is not int or version != SCHEMA_VERSION:
        raise _schema_error()
    raw_sources = data["sources"]
    if type(raw_sources) is not list or len(raw_sources) > MAX_SOURCES:
        raise _schema_error()
    sources = tuple(_parse_source(r) for r in raw_sources)
    ids = [s.id for s in sources]
    domains = [d for s in sources for d in s.domains]
    if len(set(ids)) != len(ids) or len(set(domains)) != len(domains):
        raise _schema_error()
    return Registry(sources)


def _read(path) -> Registry:
    if not os.path.isfile(path):
        raise RegistryError("registry_missing")
    failed = False
    data = None
    try:
        data = strict_json.load_path(path)
    except strict_json.StrictJsonError:
        failed = True
    if failed:
        raise RegistryError("registry_corrupt")
    return parse_registry(data)


def _fail_closed(fn):
    """예외를 고정 RegistryError 코드로 통일한다. 새 예외는 except 밖에서 던져 원인 체인을 남기지 않는다."""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        code = "registry_error"
        try:
            return fn(*args, **kwargs)
        except RegistryError as e:
            code = e.code if e.code in CODES else "registry_error"
        except Exception:
            code = "registry_error"
        raise RegistryError(code)

    return wrapper


@_fail_closed
def load_registry() -> Registry:
    """고정 `REGISTRY_PATH`의 Registry를 읽어 검증한다(경로 인자 없음). 실패하면 RegistryError."""
    return _read(REGISTRY_PATH)


# ---------------------------------------------------------------------------
# 판정 (모두 예외를 던지지 않고 Decision으로 답한다)
# ---------------------------------------------------------------------------


def _blocked(code, source_id=""):
    return Decision(False, code, source_id)


def _decide(registry, source, use) -> Decision:
    if not source.enabled:
        return _blocked("source_disabled", source.id)
    if source.license_status != "approved" or source.license_type == "unknown":
        return _blocked("license_unverified", source.id)  # 검증 단계에서 이미 걸러지지만 방어적으로 한 번 더 본다
    if use not in source.permitted_use:
        return _blocked("use_not_permitted", source.id)
    return Decision(True, "ok", source.id, source.attribution_text if source.attribution_required else "")


def decide_source(source_id, use: str = "link") -> Decision:
    """출처 ID와 이용 방식에 대한 허용 여부. Registry가 비었거나 미등록·비활성·미승인이면 차단이다."""
    if type(use) is not str or use not in USES:
        return _blocked("use_not_permitted")
    failed_code = None
    try:
        sid = validate_id(source_id)
    except ValidationError:
        failed_code = "source_invalid"
    if failed_code:
        return _blocked(failed_code)
    try:
        registry = load_registry()
    except RegistryError as e:
        return _blocked(e.code)
    source = registry.by_id(sid)
    if source is None:
        return _blocked("source_unregistered")
    return _decide(registry, source, use)


def decide_url(url, use: str = "link") -> Decision:
    """기사 URL의 호스트가 Registry에 등록된(정확히 일치) 허용 출처인지 판정한다."""
    if type(use) is not str or use not in USES:
        return _blocked("use_not_permitted")
    clean, reason = check_public_link(url)
    if not clean:
        return _blocked("url_invalid")
    try:
        registry = load_registry()
    except RegistryError as e:
        return _blocked(e.code)
    host = urlsplit(clean).hostname or ""
    source = registry.by_domain(host)
    if source is None:
        return _blocked("source_unregistered")
    return _decide(registry, source, use)


def is_source_enabled(source_id) -> bool:
    return decide_source(source_id).allowed


# ---------------------------------------------------------------------------
# 공개 링크 검사
# ---------------------------------------------------------------------------


def check_public_link(url) -> tuple:
    """신규 기사 URL이 공개 가능한지 검사한다. 반환: (공개해도 되는 URL | "", 사유).

    사유: "ok" | "empty" | "public_url:<검증 코드>". 부적합하면 URL 대신 ""를 돌려주고 호출자는 기사 데이터를 보존한다.
    입력 값은 사유에 담지 않는다.
    """
    if url is None or url == "":
        return "", "empty"
    if not isinstance(url, str):
        return "", "public_url:not_a_string"
    code = None
    clean = ""
    try:
        clean = validate_url(url)
    except ValidationError as e:
        code = e.code
    if code is not None:
        return "", f"public_url:{code}"
    return clean, "ok"


def public_link(url) -> str:
    return check_public_link(url)[0]
