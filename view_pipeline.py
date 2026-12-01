"""P6 수집·파싱 기반: 대상 발견 → 본문 파싱 → 분류, 모두 P5 Source Registry 판정 아래에서만 동작한다.

이 모듈은 **네트워크를 사용하지 않는다**. 문서(본문)는 호출자가 `Document`로 넘긴다(테스트에서는 fixture, 이후 단계에서는
P5 `SafeFetcher` 결과). P5 파일은 수정하지 않고 읽기 전용 API(`decide_source`/`decide_url`, `Target`)만 재사용한다.
`source_runner.COLLECTION_ENABLED`는 건드리지 않으며, 이 모듈에는 fetcher를 만들거나 호출하는 코드가 없다.

처리 순서(문서마다, 어느 하나라도 실패하면 그 문서만 차단하고 계속한다)
1. 출처·URL 판정(P5): 등록·활성·라이선스 승인·이용 범위(`use`)·URL 도메인이 같은 출처인지.
2. 이용 범위별 처리(허용된 데이터만 읽는다):
   - `link`: 본문을 **읽지 않는다**(파싱·해시 없음, 유형·크기 검사도 하지 않는다). 본문이 비어 있어도 URL 판정만 통과하면 허용된다.
   - `title`: 제목·발행일 메타만 읽는다(`parse_title_html`; 본문 문단은 수집하지 않는다). HTML이 아니거나 제목이 없으면 `parse_empty`.
   - `summary`/`excerpt`/`full_text`: 본문 전체를 파싱한다. 제목/본문이 비면 `parse_empty`.
3. 중복 제거: `link`=URL 키만, `title`=URL 키+제목 키, `summary` 이상=URL 키+본문 해시. 먼저 온 것을 남기고 나머지는 `duplicate`.
4. 이용 범위(`use`)만큼만 내보내고, **내보내는 그 텍스트만으로** View 분류·공통 태그·`region`을 산정한다:
   link=URL만(제목·본문·날짜·분류 모두 비움), title=제목, summary=제목+요약, excerpt=제목+발췌, full_text=제목+본문.
   (본문 해시는 `summary` 이상에서만 만들고, 그 내용은 어떤 필드에도 나가지 않는다.)
예외는 던지지 않고 `ItemResult`의 고정 코드로 답한다.

출력 문자열은 **일반 텍스트**다. HTML/Markdown에 넣을 때는 `view_output.to_html`/`to_markdown`을 거쳐야 한다(이스케이프 책임은 렌더링하는 쪽).
본문 추출: `<article>`/`<main>`이 있으면 그 안만, 없으면 문서에서 `nav`/`header`/`footer`/`aside`/`form` 등 제외 영역을 뺀 나머지.
`<p>`뿐 아니라 `<div>` 등 블록의 텍스트도 읽는다. 추출된 본문이 비면 `parse_empty`.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import urljoin

import article_keys
import view_region
import view_registry
from source_registry import USES, decide_source, decide_url
from source_runner import Target

MAX_BODY_BYTES = 1_000_000
MAX_DOCUMENTS = 200
MAX_LINKS = 100
SUMMARY_MAX = 300
EXCERPT_MAX = 1000
HTML_TYPES = ("text/html", "application/xhtml+xml")
_SKIP = frozenset({"script", "style", "noscript", "template", "svg", "iframe", "form", "button", "select", "textarea"})
_EXCLUDED = frozenset({"nav", "footer", "aside"})  # header는 article/main 밖에서만 제외한다
_MAIN = frozenset({"article", "main"})
_TRACKED = _SKIP | _EXCLUDED | _MAIN | {"header"}
_BLOCKS = frozenset({"p", "div", "li", "ul", "ol", "blockquote", "section", "article", "main", "h1", "h2", "h3", "h4", "h5", "h6",
                     "tr", "td", "th", "table", "br", "figure", "figcaption", "pre", "dd", "dt", "dl", "hr", "header", "footer", "aside", "nav"})
_CTRL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f\u202a-\u202e\u2066-\u2069\u200b-\u200f\ufeff]")
MIN_BLOCK_CHARS = 2
_WS = re.compile(r"\s+")


@dataclass(frozen=True)
class Document:
    source_id: str
    url: str
    content_type: str
    body: str


@dataclass(frozen=True)
class ParsedArticle:
    title: str
    text: str
    published: str  # 원문 표기 그대로(검증된 날짜 해석은 dates 모듈의 몫), 없으면 ""


class ParseFailure(ValueError):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class ItemResult:
    source_id: str
    url: str
    ok: bool
    code: str  # ok | 차단·실패 사유(P5 Registry 코드, source_mismatch, content_type_unsupported, too_large, parse_empty, duplicate, internal_error)
    title: str = ""
    summary: str = ""
    text: str = ""
    published: str = ""
    attribution: str = ""
    views: tuple = ()  # ViewMatch
    tags: tuple = ()
    region: str = "unknown"  # domestic | overseas | unknown (뷰와 별개의 축, 근거가 부족하면 unknown)


@dataclass(frozen=True)
class PipelineReport:
    code: str  # ok | invalid_input | too_many_documents
    results: tuple = ()


class _Extractor(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.meta_title = ""
        self.meta_published = ""
        self.doc_title = []
        self.h1_main = []
        self.h1_other = []
        self.main_blocks = []  # article/main 안의 블록
        self.other_blocks = []  # 제외 영역이 아닌 곳의 블록(article/main이 없을 때만 쓴다)
        self.saw_main = False
        self._stack = []
        self._buf = []
        self._title_tag = None  # title | h1 (제목 버퍼를 따로 모은다)

    # -- 문맥 -----------------------------------------------------------
    def _excluded(self):
        st = self._stack
        if any(t in _SKIP or t in _EXCLUDED for t in st):
            return True
        return "header" in st and not any(t in _MAIN for t in st)

    def _in_main(self):
        return any(t in _MAIN for t in self._stack)

    def _flush(self):
        text = _clean("".join(self._buf))
        self._buf = []
        tag, self._title_tag = self._title_tag, None
        if not text or self._excluded_at_flush:
            return
        if tag == "title":
            self.doc_title.append(text)
        elif tag == "h1":
            (self.h1_main if self._in_main() else self.h1_other).append(text)
        elif len(text) >= MIN_BLOCK_CHARS:
            (self.main_blocks if self._in_main() else self.other_blocks).append(text)

    _excluded_at_flush = False

    # -- 파서 콜백 --------------------------------------------------------
    def handle_starttag(self, tag, attrs):
        a = {k: (v or "") for k, v in attrs}
        if tag == "meta":
            key = (a.get("property") or a.get("name") or "").lower()
            if key == "og:title" and not self.meta_title:
                self.meta_title = a.get("content", "")
            elif key in ("article:published_time", "date", "pubdate") and not self.meta_published:
                self.meta_published = a.get("content", "")
            return
        if tag in _BLOCKS or tag == "title":
            self._close_block()
        if tag in _TRACKED:
            self._stack.append(tag)
            if tag in _MAIN:
                self.saw_main = True
        if tag in ("title", "h1"):
            self._title_tag = tag

    def handle_endtag(self, tag):
        if tag in _BLOCKS or tag == "title":
            self._close_block()
        if tag in _TRACKED and tag in self._stack:
            while self._stack and self._stack.pop() != tag:
                pass  # 닫는 태그가 어긋나도 해당 태그까지 되감는다

    def _close_block(self):
        self._excluded_at_flush = self._excluded()
        self._flush()

    def handle_data(self, data):
        if not any(t in _SKIP for t in self._stack):
            self._buf.append(data)

    def close(self):
        super().close()
        self._close_block()


def _clean(text: str) -> str:
    return _WS.sub(" ", _CTRL.sub("", unicodedata.normalize("NFC", text))).strip()


def parse_article_html(html) -> ParsedArticle:
    """HTML 본문에서 제목·본문 문단·발행일 표기를 뽑는다. 제목이나 본문이 없으면 ParseFailure('parse_empty')."""
    if type(html) is not str:
        raise ParseFailure("parse_invalid")
    p = _Extractor()
    failed = False
    try:
        p.feed(html)
        p.close()
    except Exception:
        failed = True
    if failed:
        raise ParseFailure("parse_invalid")
    title = _clean(p.meta_title) or (p.h1_main[0] if p.h1_main else "") or (p.h1_other[0] if p.h1_other else "") \
        or (p.doc_title[0] if p.doc_title else "")
    blocks = p.main_blocks if p.saw_main else p.other_blocks  # article/main이 있으면 그 안만 본다(비어 있으면 실패)
    text = "\n".join(blocks)
    if not title or not text:
        raise ParseFailure("parse_empty")
    return ParsedArticle(title[:300], text, _clean(p.meta_published)[:40])


class _Links(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.hrefs = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            href = dict(attrs).get("href")
            if href and len(self.hrefs) < MAX_LINKS * 4:
                self.hrefs.append(href)


def discover_targets(source_id, listing_url, listing_html) -> tuple:
    """목록 페이지 HTML에서 같은 출처의 기사 링크를 `Target`으로 추린다(정렬·중복 제거, 최대 MAX_LINKS).

    Registry가 허용하지 않는 출처·URL이면 빈 튜플이다. 네트워크 요청은 하지 않는다.
    """
    if type(source_id) is not str or type(listing_url) is not str or type(listing_html) is not str:
        return ()
    if not decide_source(source_id, "link").allowed or decide_url(listing_url, "link").source_id != source_id:
        return ()
    ex = _Links()
    failed = False
    try:
        ex.feed(listing_html)
        ex.close()
    except Exception:
        failed = True
    if failed:
        return ()
    found, seen = [], set()
    for href in ex.hrefs:
        url = urljoin(listing_url, href.strip())
        key = article_keys.url_key(url)
        if key is None or key in seen or url == listing_url:
            continue
        d = decide_url(url, "link")
        if d.allowed and d.source_id == source_id:
            seen.add(key)
            found.append(Target(source_id, url))
        if len(found) >= MAX_LINKS:
            break
    return tuple(found)


@dataclass(frozen=True)
class TitleInfo:
    title: str
    published: str


class _TitleExtractor(HTMLParser):
    """`title` 이용 전용: 제목과 발행일 메타만 모은다. 본문 문단은 저장하지 않는다."""

    _IGNORE = frozenset({"script", "style", "noscript", "template", "svg", "iframe"})
    _CHROME = frozenset({"nav", "footer", "aside", "header"})

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.meta_title = ""
        self.meta_published = ""
        self.doc_title = ""
        self.h1 = ""
        self._stack = []
        self._cap = None
        self._buf = []

    def handle_starttag(self, tag, attrs):
        a = {k: (v or "") for k, v in attrs}
        if tag == "meta":
            key = (a.get("property") or a.get("name") or "").lower()
            if key == "og:title" and not self.meta_title:
                self.meta_title = a.get("content", "")
            elif key in ("article:published_time", "date", "pubdate") and not self.meta_published:
                self.meta_published = a.get("content", "")
            return
        if tag in self._IGNORE or tag in self._CHROME or tag == "article" or tag == "main":
            self._stack.append(tag)
        if tag in ("title", "h1") and self._cap is None and not self._hidden():
            self._cap, self._buf = tag, []

    def _hidden(self):
        st = self._stack
        if any(t in self._IGNORE or t in ("nav", "footer", "aside") for t in st):
            return True
        return "header" in st and not any(t in ("article", "main") for t in st)

    def handle_endtag(self, tag):
        if tag == self._cap:
            text = _clean("".join(self._buf))
            if tag == "title" and not self.doc_title:
                self.doc_title = text
            elif tag == "h1" and not self.h1:
                self.h1 = text
            self._cap = None
        if tag in self._stack:
            while self._stack and self._stack.pop() != tag:
                pass

    def handle_data(self, data):
        if self._cap is not None:
            self._buf.append(data)


def parse_title_html(html) -> TitleInfo:
    """HTML에서 제목과 발행일 표기만 뽑는다(본문 문단은 읽지 않는다). 제목이 없으면 ParseFailure('parse_empty')."""
    if type(html) is not str:
        raise ParseFailure("parse_invalid")
    p = _TitleExtractor()
    failed = False
    try:
        p.feed(html)
        p.close()
    except Exception:
        failed = True
    if failed:
        raise ParseFailure("parse_invalid")
    title = _clean(p.meta_title) or p.h1 or p.doc_title
    if not title:
        raise ParseFailure("parse_empty")
    return TitleInfo(title[:300], _clean(p.meta_published)[:40])


def _blocked(doc, code):
    ok_doc = isinstance(doc, Document)
    return ItemResult(doc.source_id[:80] if ok_doc and type(doc.source_id) is str else "",
                      doc.url[:300] if ok_doc and type(doc.url) is str else "", False, code)


def _title_dedup_key(source_id: str, title: str):
    """`title` 이용 전용 제목 키(출처+정규화 제목). `article_keys.title_key`는 확정 발행일이 필요해 쓰지 않는다. 너무 짧은 제목은 키를 만들지 않는다."""
    norm = article_keys.key_text(title)
    if len(norm) < article_keys.MIN_TITLE_KEY_LEN:
        return None
    return "tt:" + hashlib.sha256((source_id + chr(0) + norm).encode("utf-8")).hexdigest()


def _body_hash(text: str) -> str:
    return hashlib.sha256(_clean(text).casefold().encode("utf-8")).hexdigest()


def _process_one(doc, use, seen_keys, seen_hashes) -> ItemResult:
    if not isinstance(doc, Document) or any(type(x) is not str for x in (doc.source_id, doc.url, doc.content_type, doc.body)):
        return _blocked(doc, "invalid_input")
    by_id = decide_source(doc.source_id, use)
    if not by_id.allowed:
        return _blocked(doc, by_id.code)
    by_url = decide_url(doc.url, use)
    if not by_url.allowed:
        return _blocked(doc, by_url.code)
    if by_url.source_id != doc.source_id:
        return _blocked(doc, "source_mismatch")
    if use == "link":  # 본문을 읽지 않는다: URL 키로만 중복을 판정한다
        key = article_keys.url_key(doc.url)
        if key is not None and key in seen_keys:
            return _blocked(doc, "duplicate")
        if key is not None:
            seen_keys.add(key)
        return ItemResult(doc.source_id, doc.url, True, "ok", attribution=by_url.attribution)
    if doc.content_type.split(";")[0].strip().lower() not in HTML_TYPES:
        return _blocked(doc, "content_type_unsupported")
    if len(doc.body.encode("utf-8", "replace")) > MAX_BODY_BYTES:
        return _blocked(doc, "too_large")
    try:
        if use == "title":  # 제목·발행일 메타만 읽는다
            meta = parse_title_html(doc.body)
            parsed = ParsedArticle(meta.title, "", meta.published)
        else:
            parsed = parse_article_html(doc.body)
    except ParseFailure as e:
        return _blocked(doc, e.code)
    key = article_keys.make_article_key(doc.url, parsed.title, None, doc.source_id)
    if use == "title":  # URL 키 + 제목 키
        title_key = _title_dedup_key(doc.source_id, parsed.title)
        if (key is not None and key in seen_keys) or (title_key is not None and title_key in seen_hashes):
            return _blocked(doc, "duplicate")
        if title_key is not None:
            seen_hashes.add(title_key)
    else:  # URL 키 + 본문 해시 (summary 이상에서만)
        digest = _body_hash(parsed.text)
        if (key is not None and key in seen_keys) or digest in seen_hashes:
            return _blocked(doc, "duplicate")
        seen_hashes.add(digest)
    if key is not None:
        seen_keys.add(key)
    # 이용 범위만큼만 내보내고, 분류·태그·지역도 내보내는 바로 그 텍스트만으로 계산한다.
    title = summary = text = published = ""
    if use != "link":
        title = parsed.title
        published = parsed.published
    if use in ("summary", "excerpt", "full_text"):
        summary = _clean(parsed.text)[:SUMMARY_MAX]
    if use == "excerpt":
        text = _clean(parsed.text)[:EXCERPT_MAX]
    elif use == "full_text":
        text = parsed.text
    scope = (title + "\n" + (text or summary)).strip()
    matches = view_registry.classify(scope)
    region = view_region.detect_region(scope)
    return ItemResult(doc.source_id, doc.url, True, "ok", title, summary, text, published,
                      by_url.attribution, matches, view_registry.tags_for(matches), region)


def process_documents(documents, use: str = "summary") -> PipelineReport:
    """Registry가 허용한 문서만 파싱·분류한다. 네트워크 없음, 예외 없음."""
    if type(use) is not str or use not in USES or not isinstance(documents, (list, tuple)):
        return PipelineReport("invalid_input")
    if len(documents) > MAX_DOCUMENTS:
        return PipelineReport("too_many_documents")
    seen_keys, seen_hashes, results = set(), set(), []
    for doc in documents:
        try:
            results.append(_process_one(doc, use, seen_keys, seen_hashes))
        except Exception:
            results.append(_blocked(doc, "internal_error"))
    return PipelineReport("ok", tuple(results))
