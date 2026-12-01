"""출력 이스케이프 책임 분리.

`view_pipeline`이 돌려주는 `title`/`summary`/`text`는 **일반 텍스트**다(HTML·Markdown으로 안전하다는 뜻이 아니다).
화면·보고서에 넣는 쪽(P7)이 출력 형식에 맞는 함수를 반드시 거쳐야 한다. 두 함수는 서로 대체할 수 없다:

- `to_html`     — HTML 본문 또는 **따옴표로 감싼** 속성 값에 넣을 때. (URL 속성·따옴표 없는 속성·스크립트/스타일 안은 이 함수의 범위가 아니다.)
- `to_markdown` — Markdown **한 줄**(목록 항목·표 셀 포함)에 넣을 때. 결과를 다시 HTML로 이스케이프하지 않는다(역슬래시가 깨진다).

둘 다 원문 문자를 잃지 않는다: Markdown 렌더러가 역슬래시 이스케이프를 해석하면 원문 그대로 보인다.
이 모듈은 순수 함수만 가진다.
"""

from __future__ import annotations

import html
import re

BS = chr(92)  # 역슬래시

# 어디에 있든 Markdown(또는 그 안의 인라인 HTML·엔티티)으로 해석될 수 있는 문자. 역슬래시 자신과 `&`(엔티티), `<`(인라인 HTML)를 포함한다.
_MD_SPECIAL = re.compile(r"[" + re.escape(BS + "`*_{}[]()#+!|~<>&@") + r"]")
_LINE = re.compile("[" + chr(13) + chr(10) + chr(0x2028) + chr(0x2029) + "]+")  # 줄바꿈류(LS/PS 포함)
# 자동 링크: `scheme://...`의 콜론, `www.`의 점. (`@`는 위에서 이스케이프한다 — 이메일·멘션 자동 링크 방지)
_AUTOLINK_SCHEME = re.compile(r"(?i)([a-z][a-z0-9+.\-]*):(?=//)")
_AUTOLINK_WWW = re.compile(r"(?i)(?<![a-z0-9])(www)\.")
_LINE_START_DASH = re.compile(r"^(\s*)-")  # 글머리 기호·구분선
_LINE_START_ORDERED = re.compile(r"^(\s*\d{1,9})([.)])")  # `1.` / `1)` 순서 목록 (`)`는 위에서 이미 이스케이프된다)


def to_html(text) -> str:
    """HTML 본문·따옴표 속성 값에 넣을 수 있게 `& < > " '`를 이스케이프한다."""
    return html.escape(text if type(text) is str else "", quote=True)


def to_markdown(text) -> str:
    """Markdown 한 줄에 넣을 수 있게 이스케이프한다. 줄바꿈은 공백 하나로 바꾸고 앞뒤 공백을 지운다.

    - 특수문자(역슬래시, 백틱, `* _ { } [ ] ( ) # + ! | ~ < > & @`) 앞에 역슬래시를 붙인다.
    - 줄 시작의 `-`와 `1.` 형태 번호는 목록으로 해석되지 않게 이스케이프한다.
    - `https://…`의 콜론과 `www.`의 점을 이스케이프해 자동 링크가 만들어지지 않게 한다.
    역슬래시 이스케이프를 해석하는 렌더러에서는 원문과 같은 글자가 보인다.
    """
    if type(text) is not str:
        return ""
    out = _LINE.sub(" ", text).strip()
    out = _MD_SPECIAL.sub(lambda m: BS + m.group(0), out)
    out = _AUTOLINK_SCHEME.sub(lambda m: m.group(1) + BS + ":", out)
    out = _AUTOLINK_WWW.sub(lambda m: m.group(1) + BS + ".", out)
    out = _LINE_START_DASH.sub(lambda m: m.group(1) + BS + "-", out)
    out = _LINE_START_ORDERED.sub(lambda m: m.group(1) + BS + m.group(2), out)
    return out
