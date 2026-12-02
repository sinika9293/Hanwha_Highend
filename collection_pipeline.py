"""P9-4: 수집 안전 게이트 + 파이프라인 (조회 → Adapter → 정규화·분류).

이 모듈은 **조회기를 만들지 않는다**. `SafeFetcher`를 import하거나 이름으로 부르지 않고(P5 AST 방어선 유지), 호출자가 넘긴 fetcher만 쓴다.
fetcher의 실제 종류 확인과 수집 스위치 확인은 P5 `source_runner.run_collection(())`이 맡는다 — 스위치가 꺼져 있으면(`COLLECTION_ENABLED=False`)
여기서 곧바로 `collection_disabled`로 끝나며 어떤 조회도, 설정 파일 읽기도 일어나지 않는다.

허용된 경우에도 feed마다 아래를 모두 통과해야 하고, 하나라도 실패하면 그 feed만 고정 코드로 막힌다(fail-closed):
1. P5 `decide_url(feed.url, use)` 허용 + 판정된 `source_id`가 설정의 `source_id`와 같음
   (미등록·비활성·라이선스 미확인·이용 범위 불일치·URL 불량은 Registry 코드 그대로).
2. 조회는 fetcher(= P5 SafeFetcher)만: HTTPS·공인 IP·DNS rebinding 방지·리다이렉트 재검증·robots·요청 제한은 거기서 적용된다.
3. 응답 본문을 Adapter로 파싱한 뒤, **기사 URL마다** 다시 `decide_url(entry.url, use)` — 같은 출처의 URL만 통과(다른 도메인 링크는 `entry_blocked`로 센다).
4. 저장 범위는 `use`가 정한다(`article_model`): 본문은 어떤 경우에도 저장하지 않는다.

기록(`FeedOutcome`)에는 고정 코드와 건수만 담는다. 기사 제목·본문·URL·응답 내용·예외 메시지는 담지 않는다.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

import article_model
import dates
import public_validation
import source_adapters
import source_runner
import strict_json
from pathlib import Path
from source_registry import USES, decide_url

FEEDS_PATH = Path(__file__).resolve().parent / "ops" / "source_feeds.json"
MAX_FEEDS = 20
MAX_BYTES = 65536
PIPELINE_CODES = ("ok", "collection_disabled", "fetcher_invalid", "invalid_input", "too_many_feeds", "internal_error")
_CODE_RE = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
_FEED_KEYS = frozenset({"source_id", "url", "kind", "use", "spec"})
_SPEC_KEYS = frozenset({"item_tag", "item_class", "title_class", "summary_class", "date_class"})


class FeedConfigError(ValueError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class FeedConfig:
    source_id: str
    url: str
    kind: str  # rss | atom | html_list
    use: str
    spec: object = None  # html_list일 때 ListSpec


@dataclass(frozen=True)
class FeedOutcome:
    source_id: str
    code: str  # ok 또는 고정 코드(Registry·fetch·Adapter 코드, source_mismatch, internal_error)
    entries_seen: int = 0
    accepted: int = 0
    dropped: int = 0  # 중복·항목 오류
    entry_blocked: int = 0  # Registry가 허용하지 않은 기사 URL
    date_unusable: int = 0


@dataclass(frozen=True)
class PipelineReport:
    code: str
    feeds: tuple = ()
    articles: tuple = ()


def _fail(code):
    raise FeedConfigError(code)


def parse_feed_configs(data) -> tuple:
    """검증된 dict → FeedConfig 튜플. 모르는 키·잘못된 값은 모두 거부한다."""
    if type(data) is not dict or set(data) != {"schema_version", "feeds"} or data["schema_version"] != 1 or type(data["feeds"]) is not list:
        _fail("schema_invalid")
    if len(data["feeds"]) > MAX_FEEDS:
        _fail("too_many_feeds")
    out, seen = [], set()
    for raw in data["feeds"]:
        if type(raw) is not dict or not {"source_id", "url", "kind", "use"} <= set(raw) <= _FEED_KEYS:
            _fail("schema_invalid")
        sid, url, kind, use = raw["source_id"], raw["url"], raw["kind"], raw["use"]
        if type(kind) is not str or kind not in source_adapters.KINDS or type(use) is not str or use not in USES:
            _fail("schema_invalid")
        try:
            public_validation.validate_id(sid)
            url = public_validation.validate_url(url)
        except (public_validation.ValidationError, ValueError, TypeError):
            _fail("schema_invalid")
        spec = None
        if kind == "html_list":
            s = raw.get("spec")
            if type(s) is not dict or not {"item_tag", "item_class"} <= set(s) <= _SPEC_KEYS:
                _fail("schema_invalid")
            try:
                spec = source_adapters.ListSpec(**s)
            except (ValueError, TypeError):
                _fail("schema_invalid")
        elif "spec" in raw:
            _fail("schema_invalid")
        if (sid, url) in seen:
            _fail("schema_invalid")
        seen.add((sid, url))
        out.append(FeedConfig(sid, url, kind, use, spec))
    return tuple(out)


def load_feed_configs(path=None) -> tuple:
    """`ops/source_feeds.json`을 읽는다. 읽기만 한다. 실패하면 FeedConfigError('feeds_unreadable' | 'schema_invalid' ...)."""
    try:
        data = strict_json.load_path(path or FEEDS_PATH, max_bytes=MAX_BYTES)
    except Exception:
        raise FeedConfigError("feeds_unreadable")
    return parse_feed_configs(data)


def _safe_code(value) -> str:
    return value if isinstance(value, str) and _CODE_RE.match(value) else "fetch_failed"


def _run_feed(feed: FeedConfig, fetcher, today, existing_keys: set):
    decision = decide_url(feed.url, feed.use)
    if not decision.allowed:
        return FeedOutcome(feed.source_id, decision.code), ()
    if decision.source_id != feed.source_id:
        return FeedOutcome(feed.source_id, "source_mismatch"), ()
    result = fetcher.fetch(feed.url, method="GET", use=feed.use)
    if not getattr(result, "ok", False):
        return FeedOutcome(feed.source_id, _safe_code(getattr(result, "code", None))), ()
    body = getattr(result, "body", None)
    adapter = source_adapters.get_adapter(feed.kind, feed.spec)
    base = getattr(result, "final_url", "") or feed.url
    parsed = adapter.parse(feed.source_id, body, base_url=base)
    if parsed.code not in ("ok", "empty"):
        return FeedOutcome(feed.source_id, parsed.code), ()
    allowed, blocked = [], 0
    for e in parsed.entries:
        d = decide_url(e.url, feed.use)
        if d.allowed and d.source_id == feed.source_id:
            allowed.append(e)
        else:
            blocked += 1
    norm = article_model.normalize_entries(allowed, use=feed.use, attribution=decision.attribution, today=today,
                                           existing_keys=frozenset(existing_keys))
    if norm.code != "ok":
        return FeedOutcome(feed.source_id, "internal_error"), ()
    existing_keys.update(a.id for a in norm.articles)
    return FeedOutcome(feed.source_id, "ok", parsed.total_seen, len(norm.articles),
                       len(norm.dropped) + len(parsed.rejected), blocked, norm.date_unusable), norm.articles


def run_pipeline(feeds, *, fetcher, today=None, existing_keys=frozenset()) -> PipelineReport:
    """승인된 feed만 조회·파싱·정규화한다. 수집 스위치가 꺼져 있으면 아무것도 하지 않는다. 예외를 던지지 않는다."""
    gate = source_runner.run_collection((), fetcher=fetcher)  # 스위치·fetcher 종류 확인만 (조회 없음)
    if not gate.enabled or gate.code == "collection_disabled":
        return PipelineReport("collection_disabled")
    if gate.code != "ok":
        return PipelineReport(gate.code if gate.code in PIPELINE_CODES else "internal_error")
    if not isinstance(feeds, (list, tuple)) or not all(isinstance(f, FeedConfig) for f in feeds):
        return PipelineReport("invalid_input")
    if len(feeds) > MAX_FEEDS:
        return PipelineReport("too_many_feeds")
    try:
        day = today or dates.today_kst()
        keys = set(existing_keys)
        outcomes, articles = [], []
        for feed in feeds:
            try:
                outcome, found = _run_feed(feed, fetcher, day, keys)
            except Exception:
                outcome, found = FeedOutcome(feed.source_id, "internal_error"), ()
            outcomes.append(outcome)
            articles.extend(found)
        return PipelineReport("ok", tuple(outcomes), tuple(article_model.sort_articles(articles)))
    except Exception:
        return PipelineReport("internal_error")
