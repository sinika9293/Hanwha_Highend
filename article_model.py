"""P9-3: 표준 Article 모델과 정규화·분류 연계 (순수 함수. 네트워크·파일·환경변수·AI 없음).

`RawEntry`(P9-1/2) → `Article`:
- 날짜: P3 `dates.parse_published`. high/medium만 쓰고, 해석 불가·low·미래 날짜는 `published=None`, `date_status="unusable"`(원문에 없으면 `"none"`).
  날짜를 추정하거나 오늘 날짜로 채우지 않는다.
- 중복: P3 `article_keys` — URL 키(`ak1:`)가 같거나, 제목 키(`tk1:`: 정규화 제목+확정 날짜+출처)가 같으면 먼저 온 것만 남긴다.
  `existing_keys`(이미 저장된 키)와도 대조한다.
- 분류: P6 `view_registry.classify`(주거 4 + 라이프스타일 10, 복수 분류), 공통 태그 `tags_for`, 국내/해외 `view_region.detect_region`.
  **이용 범위(`use`)가 허용하는 텍스트만** 분류에 쓰고, 저장 필드도 그만큼만 채운다(link=URL만, title=제목, summary=제목+요약, excerpt=발췌, full_text=제목+본문으로 분류하되 **본문은 저장하지 않는다**).
- 원문에 없는 정보(날짜·요약·지역)는 만들지 않는다.

기존 데이터 구조(`{domestic:[{title,summary,source,date}], overseas:[...]}`)와의 호환은 `to_legacy_item`/`legacy_category_items`가 맡는다.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta

import article_keys
import dates
import public_validation
import source_adapter
import view_region
import view_registry
from source_registry import USES

SUMMARY_STORE_MAX = 300
EXCERPT_STORE_MAX = 1000
DATE_STATUSES = ("ok", "unusable", "none")
DROP_CODES = ("duplicate_url", "duplicate_title", "entry_invalid")
_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ARTICLE_KEYS = frozenset({"id", "source_id", "url", "title", "summary", "published", "date_status", "region", "domains",
                           "views", "tags", "attribution", "use"})


class ArticleError(ValueError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Article:
    id: str  # url_key (ak1:...)
    source_id: str
    url: str
    title: str  # use=link이면 ""
    summary: str | None
    published: str | None  # ISO 날짜, 쓸 수 없으면 None
    date_status: str
    region: str  # domestic | overseas | unknown
    domains: tuple  # ("housing", "lifestyle") 중 해당하는 것
    views: tuple  # 분류 ID(복수 가능)
    tags: tuple
    attribution: str
    use: str


@dataclass(frozen=True)
class NormalizeResult:
    code: str  # ok | use_invalid
    articles: tuple = ()
    dropped: tuple = ()  # ((입력 순서, DROP_CODES 중 하나), ...)
    date_unusable: int = 0


def _cap(text, n):
    return text[:n] if text else None


def _scope_fields(entry, use):
    """(저장 제목, 저장 요약, 분류에 쓸 텍스트). 이용 범위 밖의 텍스트는 어디에도 나가지 않는다."""
    if use == "link":
        return "", None, ""
    if use == "title":
        return entry.title, None, entry.title
    if use == "summary":
        s = _cap(entry.summary, SUMMARY_STORE_MAX)
        return entry.title, s, f"{entry.title} {s or ''}".strip()
    if use == "excerpt":
        ex = _cap(entry.summary or entry.body, EXCERPT_STORE_MAX)
        return entry.title, ex, f"{entry.title} {ex or ''}".strip()
    body = entry.body or entry.summary or ""
    return entry.title, _cap(entry.summary, SUMMARY_STORE_MAX), f"{entry.title} {body}".strip()


def _normalized_date(raw, today: date):
    """(ISO 날짜 | None, date_status, ParsedDate | None)."""
    if raw is None:
        return None, "none", None
    parsed = dates.parse_published(raw)
    if parsed is None or parsed.confidence not in dates.USABLE_CONFIDENCE or parsed.date > today + timedelta(days=1):
        return None, "unusable", None
    return parsed.date.isoformat(), "ok", parsed


def normalize_entries(entries, *, use: str, attribution: str, today: date, existing_keys=frozenset(), registry=None) -> NormalizeResult:
    """RawEntry 목록 → Article 목록(입력 순서 유지). 예외 없이 고정 코드로 답한다."""
    if use not in USES or not isinstance(today, date):
        return NormalizeResult("use_invalid")
    reg = registry or view_registry.get_registry()
    seen_urls, seen_titles = set(existing_keys), set(existing_keys)
    articles, dropped, unusable = [], [], 0
    for i, e in enumerate(entries):
        if source_adapter.validate_entry(e) != "ok":
            dropped.append((i, "entry_invalid"))
            continue
        uk = article_keys.url_key(e.url)
        if uk is None or uk in seen_urls:
            dropped.append((i, "duplicate_url"))
            continue
        title, summary, text = _scope_fields(e, use)
        published, status, parsed = _normalized_date(e.published_raw if use != "link" else None, today)
        tk = article_keys.title_key(e.title, parsed, e.source_id) if use != "link" else None
        if tk is not None and tk in seen_titles:
            dropped.append((i, "duplicate_title"))
            continue
        seen_urls.add(uk)
        if tk is not None:
            seen_titles.add(tk)
        unusable += status == "unusable"
        matches = view_registry.classify(text, registry=reg) if text else ()
        articles.append(Article(
            id=uk, source_id=e.source_id, url=e.url, title=title, summary=summary, published=published, date_status=status,
            region=view_region.detect_region(text) if text else "unknown",
            domains=tuple(d for d in view_registry.DOMAINS if any(m.domain == d for m in matches)),
            views=tuple(m.view_id for m in matches), tags=view_registry.tags_for(matches, reg),
            attribution=attribution, use=use))
    return NormalizeResult("ok", tuple(articles), tuple(dropped), unusable)


def sort_articles(articles) -> list:
    """최신순(날짜 없음은 맨 뒤), 같으면 제목·id 순으로 고정해 결과가 항상 같다."""
    dated = sorted((a for a in articles if a.published), key=lambda a: (a.title, a.id))
    dated.sort(key=lambda a: a.published, reverse=True)
    return dated + sorted((a for a in articles if not a.published), key=lambda a: (a.title, a.id))


def article_to_dict(a: Article) -> dict:
    return {"id": a.id, "source_id": a.source_id, "url": a.url, "title": a.title, "summary": a.summary, "published": a.published,
            "date_status": a.date_status, "region": a.region, "domains": list(a.domains), "views": list(a.views),
            "tags": list(a.tags), "attribution": a.attribution, "use": a.use}


def article_from_dict(d, registry=None) -> Article:
    """저장된 dict를 엄격히 검증해 Article로 되돌린다. 어긋나면 ArticleError('article_invalid')."""
    def bad():
        raise ArticleError("article_invalid")
    if type(d) is not dict or set(d) != _ARTICLE_KEYS:
        bad()
    reg = registry or view_registry.get_registry()
    for k in ("id", "source_id", "url", "title", "attribution", "use"):
        if type(d[k]) is not str:
            bad()
    for k in ("summary", "published"):
        if d[k] is not None and type(d[k]) is not str:
            bad()
    if not d["id"].startswith(article_keys.URL_KEY_PREFIX) or d["use"] not in USES or d["date_status"] not in DATE_STATUSES:
        bad()
    if d["region"] not in view_region.REGIONS or (d["published"] is not None and not _ISO_DATE.match(d["published"])):
        bad()
    if (d["published"] is None) == (d["date_status"] == "ok"):
        bad()
    for k in ("domains", "views", "tags"):
        if type(d[k]) is not list or not all(type(x) is str for x in d[k]):
            bad()
    view_ids = {v.id: v for v in reg.views}
    if any(v not in view_ids for v in d["views"]) or any(t not in reg.tag_ids() for t in d["tags"]):
        bad()
    if list(d["domains"]) != [x for x in view_registry.DOMAINS if any(view_ids[v].domain == x for v in d["views"])]:
        bad()
    try:
        if public_validation.validate_url(d["url"]) != d["url"]:
            bad()
        if article_keys.url_key(d["url"]) != d["id"]:
            bad()
        if d["published"] is not None:
            date.fromisoformat(d["published"])
    except (ValueError, public_validation.ValidationError):
        bad()
    return Article(d["id"], d["source_id"], d["url"], d["title"], d["summary"], d["published"], d["date_status"], d["region"],
                   tuple(d["domains"]), tuple(d["views"]), tuple(d["tags"]), d["attribution"], d["use"])


def to_legacy_item(a: Article) -> dict:
    """기존 주간 데이터 항목 형태(`title`/`summary`/`source`/`date`) + `url`. 없는 값은 빈 문자열(원문에 없는 값을 만들지 않는다)."""
    return {"title": a.title, "summary": a.summary or "", "source": a.attribution, "date": a.published or "", "url": a.url}


def legacy_category_items(articles, view_id: str) -> dict:
    """한 분류의 기사를 기존 `{domestic:[...], overseas:[...]}` 구조로. 지역을 알 수 없는 기사는 추가 키 `unknown`에 둔다(기존 키에 섞지 않는다)."""
    out = {"domestic": [], "overseas": [], "unknown": []}
    for a in sort_articles(a for a in articles if view_id in a.views):
        out[a.region].append(to_legacy_item(a))
    return out
