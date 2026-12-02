"""P9-2: 출처 유형별 Adapter (RSS/Atom, HTML 목록). 순수 파서 — 네트워크·파일·환경변수·AI 없음.

- `FeedAdapter`: RSS 2.0 / Atom 1.0. `<!DOCTYPE`·`<!ENTITY`가 있으면 파싱 전에 거부한다(외부 엔티티·엔티티 폭주 차단).
- `HtmlListAdapter`: **허용된 구조만** 읽는다. `ListSpec`이 항목 태그·클래스(및 제목/요약/날짜 클래스)를 선언하고, 그 밖의 구조는 읽지 않는다.
  스크립트·스타일은 무시하고, 항목 안의 첫 `<a href>`가 링크다. 날짜는 `<time datetime>` 또는 날짜 클래스의 텍스트.
- 새 출처는 이 모듈이 아니라 **Registry 승인 절차**(+ 승인된 feed 설정)로만 추가된다. 어떤 Adapter도 출처를 스스로 허용하지 않는다.
- 원문에 없는 값은 만들지 않는다(없으면 None).
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from html.parser import HTMLParser

from source_adapter import SourceAdapter, _AdapterError, clean_text, make_entry

KINDS = ("rss", "atom", "html_list")
_DOCTYPE = re.compile(r"<!\s*(DOCTYPE|ENTITY)", re.IGNORECASE)
_CLASS_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
_ITEM_TAGS = ("li", "article", "div", "tr")


def _local(tag) -> str:
    return tag.rsplit("}", 1)[-1].lower() if isinstance(tag, str) else ""


def _child_text(node, *names):
    for child in node:
        if _local(child.tag) in names:
            text = "".join(child.itertext())
            if text and text.strip():
                return text
    return None


class FeedAdapter(SourceAdapter):
    """RSS 2.0(`rss/channel/item`)와 Atom 1.0(`feed/entry`). `expect`가 있으면 다른 형식은 `format_mismatch`."""

    def __init__(self, expect: str | None = None):
        if expect not in (None, "rss", "atom"):
            raise ValueError("expect")
        self.expect = expect
        self.kind = expect or "feed"

    def _parse(self, source_id, text, base_url):
        if not text.lstrip().startswith("<"):
            raise _AdapterError("format_mismatch")
        if _DOCTYPE.search(text):
            raise _AdapterError("doctype_forbidden")
        try:
            root = ET.fromstring(text)
        except ET.ParseError:
            raise _AdapterError("parse_failed")
        root_name = _local(root.tag)
        if root_name == "rss":
            fmt = "rss"
            items = [i for ch in root if _local(ch.tag) == "channel" for i in ch if _local(i.tag) == "item"]
        elif root_name == "feed":
            fmt = "atom"
            items = [e for e in root if _local(e.tag) == "entry"]
        else:
            raise _AdapterError("unsupported_format")
        if self.expect and self.expect != fmt:
            raise _AdapterError("format_mismatch")
        return [self._item(source_id, node, fmt, base_url) for node in items]

    @staticmethod
    def _item(source_id, node, fmt, base_url):
        if fmt == "rss":
            link = _child_text(node, "link")
            date = _child_text(node, "pubdate", "date")
            summary = _child_text(node, "description")
            body = _child_text(node, "encoded")
        else:
            link = None
            for child in node:
                if _local(child.tag) == "link" and child.get("rel", "alternate") == "alternate" and child.get("href"):
                    link = child.get("href")
                    break
            date = _child_text(node, "published", "updated")
            summary = _child_text(node, "summary")
            body = _child_text(node, "content")
        return make_entry(source_id, link, _child_text(node, "title"), base_url=base_url, published_raw=date,
                          summary=summary, body=body, origin_url=base_url)


class ListSpec:
    """HTML 목록의 허용 구조 선언. 값은 고정 형식(영숫자·`_`·`-`)만 받는다."""

    def __init__(self, item_tag: str, item_class: str, title_class: str | None = None,
                 summary_class: str | None = None, date_class: str | None = None):
        if item_tag not in _ITEM_TAGS:
            raise ValueError("item_tag")
        for value in (item_class, title_class, summary_class, date_class):
            if value is not None and not (isinstance(value, str) and _CLASS_RE.match(value)):
                raise ValueError("class")
        if not item_class:
            raise ValueError("item_class")
        self.item_tag, self.item_class = item_tag, item_class
        self.title_class, self.summary_class, self.date_class = title_class, summary_class, date_class


class _ListParser(HTMLParser):
    _SKIP = frozenset({"script", "style", "noscript", "template", "iframe", "svg"})

    def __init__(self, spec: ListSpec):
        super().__init__(convert_charrefs=True)
        self.spec = spec
        self.rows = []
        self._item = None
        self._depth = 0
        self._skip = 0
        self._cap = None  # (field, tag, depth)
        self._buf = []

    def _classes(self, attrs):
        return set((dict(attrs).get("class") or "").split())

    def handle_starttag(self, tag, attrs):
        if tag in self._SKIP:
            self._skip += 1
            return
        if self._skip:
            return
        a = dict(attrs)
        if self._item is None:
            if tag == self.spec.item_tag and self.spec.item_class in self._classes(attrs):
                self._item, self._depth = {"link": None, "title": None, "summary": None, "date": None}, 1
            return
        if tag == self.spec.item_tag:
            self._depth += 1
        if self._cap:
            if tag == self._cap[1]:
                self._cap = (self._cap[0], self._cap[1], self._cap[2] + 1)
            return
        it, cls = self._item, self._classes(attrs)
        if tag == "a" and a.get("href") and it["link"] is None:
            it["link"] = a["href"]
            if self.spec.title_class is None and it["title"] is None:
                self._begin("title", tag)
                return
        if tag == "time" and a.get("datetime") and it["date"] is None:
            it["date"] = a["datetime"]
        elif self.spec.title_class and self.spec.title_class in cls and it["title"] is None:
            self._begin("title", tag)
        elif self.spec.summary_class and self.spec.summary_class in cls and it["summary"] is None:
            self._begin("summary", tag)
        elif self.spec.date_class and self.spec.date_class in cls and it["date"] is None:
            self._begin("date", tag)

    def _begin(self, field, tag):
        self._cap, self._buf = (field, tag, 1), []

    def handle_endtag(self, tag):
        if tag in self._SKIP:
            if self._skip:
                self._skip -= 1
            return
        if self._skip or self._item is None:
            return
        if self._cap and tag == self._cap[1]:
            field, ctag, depth = self._cap
            if depth <= 1:
                text = clean_text(" ".join(self._buf), 2000)
                if text and self._item[field] is None:
                    self._item[field] = text
                self._cap = None
            else:
                self._cap = (field, ctag, depth - 1)
        if tag == self.spec.item_tag:
            self._depth -= 1
            if self._depth <= 0:
                self.rows.append(self._item)
                self._item, self._cap = None, None

    def handle_data(self, data):
        if self._cap and not self._skip:
            self._buf.append(data)


class HtmlListAdapter(SourceAdapter):
    kind = "html_list"

    def __init__(self, spec: ListSpec):
        if not isinstance(spec, ListSpec):
            raise ValueError("spec")
        self.spec = spec

    def _parse(self, source_id, text, base_url):
        if "<" not in text:
            raise _AdapterError("format_mismatch")
        p = _ListParser(self.spec)
        p.feed(text)
        p.close()
        return [make_entry(source_id, r["link"], r["title"], base_url=base_url, published_raw=r["date"],
                           summary=r["summary"], origin_url=base_url) for r in p.rows]


def get_adapter(kind: str, spec: ListSpec | None = None) -> SourceAdapter:
    """설정의 `kind` → Adapter. 알 수 없는 종류는 ValueError(설정 검증에서 먼저 걸러진다)."""
    if kind in ("rss", "atom"):
        return FeedAdapter(kind)
    if kind == "html_list":
        return HtmlListAdapter(spec)  # spec이 없으면 ValueError
    raise ValueError("kind")
