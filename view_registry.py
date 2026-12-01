"""View Registry (P6): 14개 대분류(주거 4 + 라이프스타일 10)를 단일 파일에서 관리한다.

`ops/view_registry.json`이 유일한 원천이다. 이 모듈은 읽기 전용이며(파일 쓰기·네트워크·환경변수·AI 호출 없음),
기존 저장 구조를 바꾸지 않는다. 뷰 ID는 기존 데이터 키와 동일하다(주거: `schema.SECTION_KEYS`, 라이프스타일:
`lifestyle_schema.LIFESTYLE_CATEGORIES`) — 그래서 기존 `data/{week}_{key}.json`과 하위 호환된다. Registry가 기존 키·표시명과
어긋나면 로드 자체를 거부한다(기존 10개 라이프스타일 이름 임의 변경 방지).

파일 형식 (schema_version 1)
    {"schema_version": 1,
     "common_tags": {태그ID: 설명, ...},          # 주거·라이프스타일 교차 분석용 공통 태그 어휘
     "min_weak_hits": 2,                         # 약한 키워드만으로 분류하려면 필요한 서로 다른 약한 키워드 수
     "views": [{"id", "label", "domain": housing|lifestyle, "description", "tags": [...], "active": bool,
                "keywords": [강한 키워드: 하나만 있어도 분류, 모호하지 않은 어구],
                "weak_keywords": [약한 키워드: 일반어라 단독으로는 분류하지 않음 — 서로 다른 약한 키워드가 min_weak_hits개 이상일 때만],
                "exclude": [제외 어구: 분류 전에 본문에서 지운다(예: "시계열", "부동산 경매")]}]}

분류 규칙: 제외 어구를 지운 뒤, 긴 키워드부터 겹치지 않게 일치시킨다(`분양가`가 있으면 `분양`을 따로 세지 않는다).
강한 일치가 1개 이상이거나 서로 다른 약한 일치가 `min_weak_hits`개 이상이면 그 뷰로 분류한다.

분류 목적은 섞지 않는다: 도메인별로 키워드가 독립이며 `classify(text, domain=...)`는 해당 도메인 뷰만 본다.
공통 태그는 도메인과 무관한 어휘이므로, 양쪽 데이터를 `cross_tag_counts`로 교차 집계할 수 있다.
"""

from __future__ import annotations

import os
import re
import unicodedata
from dataclasses import dataclass

import strict_json

REGISTRY_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ops", "view_registry.json")
SCHEMA_VERSION = 1
DOMAINS = ("housing", "lifestyle")
EXPECTED_COUNTS = {"housing": 4, "lifestyle": 10}
ID_RE = re.compile(r"^[a-z][a-z0-9_]{1,39}$")
MAX_KEYWORDS = 40
MAX_TEXT = 20000

_TOP_KEYS = frozenset({"schema_version", "common_tags", "views", "min_weak_hits"})
_VIEW_KEYS = frozenset({"id", "label", "domain", "description", "keywords", "weak_keywords", "exclude", "tags", "active"})

CODES = (
    "registry_missing", "registry_corrupt", "schema_invalid", "duplicate_id", "domain_invalid", "count_mismatch",
    "legacy_mismatch", "tag_unknown", "keyword_invalid", "registry_error",
)


class ViewRegistryError(ValueError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code if code in CODES else "registry_error"


@dataclass(frozen=True)
class View:
    id: str
    label: str
    domain: str
    description: str
    keywords: tuple
    weak_keywords: tuple
    exclude: tuple
    tags: tuple
    active: bool


@dataclass(frozen=True)
class ViewRegistry:
    views: tuple
    common_tags: tuple  # ((tag_id, description), ...)
    min_weak_hits: int = 2

    def by_id(self, view_id):
        for v in self.views:
            if v.id == view_id:
                return v
        return None

    def domain_views(self, domain: str, *, active_only: bool = True) -> tuple:
        return tuple(v for v in self.views if v.domain == domain and (v.active or not active_only))

    def tag_ids(self) -> tuple:
        return tuple(t for t, _ in self.common_tags)


@dataclass(frozen=True)
class ViewMatch:
    view_id: str
    domain: str
    score: int
    keywords: tuple


def _fail(code):
    raise ViewRegistryError(code)


def _text(value, *, max_len=300):
    if type(value) is not str or not value.strip() or len(value) > max_len or value != value.strip():
        _fail("schema_invalid")
    return value


def _norm(text: str) -> str:
    return unicodedata.normalize("NFC", text).casefold()


def _keyword_list(items, *, required):
    if type(items) is not list or (required and not items) or len(items) > MAX_KEYWORDS:
        _fail("keyword_invalid")
    seen = set()
    for k in items:
        if type(k) is not str or not 2 <= len(k) <= 40 or k != k.strip() or _norm(k) in seen:
            _fail("keyword_invalid")
        seen.add(_norm(k))
    return items


def _parse_view(raw, tag_ids) -> View:
    if type(raw) is not dict or set(raw) != _VIEW_KEYS:
        _fail("schema_invalid")
    vid = raw["id"]
    if type(vid) is not str or not ID_RE.match(vid):
        _fail("schema_invalid")
    if raw["domain"] not in DOMAINS:
        _fail("domain_invalid")
    if type(raw["active"]) is not bool:
        _fail("schema_invalid")
    keywords = _keyword_list(raw["keywords"], required=True)
    weak = _keyword_list(raw["weak_keywords"], required=False)
    exclude = _keyword_list(raw["exclude"], required=False)
    if {_norm(k) for k in keywords} & {_norm(k) for k in weak}:
        _fail("keyword_invalid")  # 강한 키워드와 약한 키워드는 겹칠 수 없다
    tags = raw["tags"]
    if type(tags) is not list or not tags or len(set(tags)) != len(tags):
        _fail("schema_invalid")
    if any(type(t) is not str or t not in tag_ids for t in tags):
        _fail("tag_unknown")
    return View(vid, _text(raw["label"], max_len=40), raw["domain"], _text(raw["description"], max_len=300),
                tuple(keywords), tuple(weak), tuple(exclude), tuple(tags), raw["active"])


def _check_legacy(views):
    """기존 데이터 키·표시명과의 호환을 강제한다(주거 4개 키, 라이프스타일 10개 키와 명칭, 순서)."""
    from lifestyle_schema import LIFESTYLE_CATEGORIES
    from schema import SECTION_KEYS

    housing = [v.id for v in views if v.domain == "housing"]
    if housing != list(SECTION_KEYS):
        _fail("legacy_mismatch")
    life = {v.id: v.label for v in views if v.domain == "lifestyle"}
    if list(life) != list(LIFESTYLE_CATEGORIES) or life != dict(LIFESTYLE_CATEGORIES):
        _fail("legacy_mismatch")


def parse_registry(data) -> ViewRegistry:
    if type(data) is not dict or set(data) != _TOP_KEYS or data["schema_version"] != SCHEMA_VERSION \
            or type(data["schema_version"]) is not int:
        _fail("schema_invalid")
    min_weak = data["min_weak_hits"]
    if type(min_weak) is not int or not 2 <= min_weak <= 5:
        _fail("schema_invalid")
    tags = data["common_tags"]
    if type(tags) is not dict or not tags:
        _fail("schema_invalid")
    for t, desc in tags.items():
        if not ID_RE.match(t):
            _fail("schema_invalid")
        _text(desc, max_len=80)
    raw_views = data["views"]
    if type(raw_views) is not list or not raw_views:
        _fail("schema_invalid")
    views = tuple(_parse_view(r, tags) for r in raw_views)
    if len({v.id for v in views}) != len(views):
        _fail("duplicate_id")
    if len({v.label for v in views}) != len(views):
        _fail("duplicate_id")
    for domain, count in EXPECTED_COUNTS.items():
        if sum(1 for v in views if v.domain == domain) != count:
            _fail("count_mismatch")
    _check_legacy(views)
    return ViewRegistry(views, tuple(tags.items()), min_weak)


def load_view_registry() -> ViewRegistry:
    """고정 경로의 Registry를 읽고 검증한다. 실패하면 ViewRegistryError(고정 코드)."""
    code = "registry_error"
    try:
        if not os.path.isfile(REGISTRY_PATH):
            code = "registry_missing"
        else:
            try:
                data = strict_json.load_path(REGISTRY_PATH)
            except strict_json.StrictJsonError:
                code = "registry_corrupt"
            else:
                return parse_registry(data)
    except ViewRegistryError as e:
        code = e.code
    except Exception:
        code = "registry_error"
    raise ViewRegistryError(code)


_cache = None


def get_registry() -> ViewRegistry:
    global _cache
    if _cache is None:
        _cache = load_view_registry()
    return _cache


# ---------------------------------------------------------------------------
# 분류·태그 (순수 함수)
# ---------------------------------------------------------------------------

_ASCII = re.compile(r"^[ -~]+$")


def _mask(norm: str, phrases) -> str:
    for ph in phrases:
        norm = norm.replace(_norm(ph), " " * len(ph))
    return norm


def _scan(norm: str, keywords) -> tuple:
    """긴 키워드부터 겹치지 않게 찾는다. 찾은 자리는 지워 짧은 키워드가 같은 자리를 다시 세지 못하게 한다(점수 중복 방지)."""
    hits = []
    for k in sorted(keywords, key=len, reverse=True):
        kn = _norm(k)
        pattern = re.escape(kn)
        if _ASCII.match(kn):  # 영문 키워드는 단어 경계 (짧은 토큰의 부분 일치 오탐 방지)
            pattern = r"(?<![a-z0-9])" + pattern + r"(?![a-z0-9])"
        if re.search(pattern, norm):
            hits.append(k)
            norm = re.sub(pattern, lambda m: " " * len(m.group(0)), norm)
    return tuple(hits), norm


def classify(text, domain=None, registry=None) -> tuple:
    """텍스트가 해당하는 뷰를 점수순으로 돌려준다(복수 분류 허용, 없으면 빈 튜플). 비활성 뷰는 제외한다.

    제외 어구를 지운 뒤, 강한 키워드 1개 이상 또는 서로 다른 약한 키워드 `min_weak_hits`개 이상이면 분류한다.
    """
    if type(text) is not str or not text:
        return ()
    if domain is not None and domain not in DOMAINS:
        return ()
    reg = registry or get_registry()
    base = _norm(text[:MAX_TEXT])
    out = []
    for v in reg.views:
        if not v.active or (domain is not None and v.domain != domain):
            continue
        norm = _mask(base, v.exclude)
        strong, norm = _scan(norm, v.keywords)
        weak, _ = _scan(norm, v.weak_keywords)
        if strong or len(weak) >= reg.min_weak_hits:
            out.append(ViewMatch(v.id, v.domain, len(strong) * 2 + len(weak), strong + weak))
    out.sort(key=lambda m: (-m.score, m.view_id))
    return tuple(out)


def tags_for(matches, registry=None) -> tuple:
    """분류 결과의 공통 태그(중복 제거, Registry 어휘 순서)."""
    reg = registry or get_registry()
    found = set()
    for m in matches:
        v = reg.by_id(m.view_id)
        if v:
            found.update(v.tags)
    return tuple(t for t in reg.tag_ids() if t in found)


def cross_tag_counts(items_by_domain, registry=None) -> dict:
    """{domain: [텍스트, ...]} → {태그: {domain: 건수}}. 양쪽 도메인에 모두 나타난 태그만 `shared`에 담는다."""
    reg = registry or get_registry()
    counts = {t: {d: 0 for d in DOMAINS} for t in reg.tag_ids()}
    for domain, texts in items_by_domain.items():
        if domain not in DOMAINS:
            continue
        for text in texts:
            for tag in tags_for(classify(text, domain, reg), reg):
                counts[tag][domain] += 1
    return {"counts": counts, "shared": tuple(t for t, c in counts.items() if all(c[d] > 0 for d in DOMAINS))}
