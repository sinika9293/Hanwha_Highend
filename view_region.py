"""국내외 구분(`region`): 뷰(`global_case` 등)와 별개의 축. 값은 `domestic` / `overseas` / `unknown` 중 하나다.

순수 함수만 있다(파일·네트워크·환경변수 없음). 근거가 부족하거나 국내·해외 신호가 섞여 있으면 `unknown`이다 — 추측하지 않는다.
기존 데이터는 읽기 전용으로만 해석한다(`legacy_regions`). 기존 저장 형식은 바꾸지 않는다:
- 월간 global_case: {"domestic": {"deals": [...]}, "overseas": {"deals": [...]}}
- 주간 global_case(및 lifestyle): {"domestic": [...], "global": [...]}   ← 해외 쪽 키가 `global`이다
- amenity/facility 월간 항목: 항목마다 {"region": "domestic"|"overseas"}
- 이전 월간 global_case 파일(실제로 존재): {"market_overview", "deals": [{"project", "region": "UAE 두바이 ..." (자유 서술), ...}]}
  → 항목의 `region`이 enum이면 그대로, 자유 서술이면 지명으로 추정(`detect_region`), 근거가 없으면 `unknown`.
"""

from __future__ import annotations

import re
import unicodedata

REGIONS = ("domestic", "overseas", "unknown")

# 지명·국가명 중심의 보수적인 목록. 일반어(예: 파리바게뜨와 겹치는 '파리')나 짧은 영문 약어는 넣지 않는다.
DOMESTIC_TERMS = (
    "국내", "한국", "서울", "강남", "서초", "압구정", "청담", "한남", "성수", "반포", "용산", "여의도", "잠실", "송파", "마포",
    "부산", "해운대", "제주", "인천", "대구", "대전", "광주", "세종", "경기도", "판교", "분당", "동탄", "화성시", "수원", "용인",
    "south korea", "korea", "seoul", "gangnam", "busan", "jeju",
)
OVERSEAS_TERMS = (
    "해외", "미국", "일본", "중국", "영국", "프랑스", "이탈리아", "스위스", "독일", "호주", "캐나다", "싱가포르", "홍콩", "태국",
    "베트남", "인도네시아", "코스타리카", "멕시코", "스페인", "포르투갈", "그리스", "튀르키예", "터키", "인도", "브라질", "카타르", "네덜란드", "오스트리아", "모로코", "말레이시아", "두바이", "아랍에미리트", "사우디", "뉴욕", "마이애미", "로스앤젤레스", "런던", "도쿄",
    "오사카", "방콕", "상하이", "시드니", "바르셀로나", "몰디브",
    "overseas", "united states", "usa", "japan", "china", "united kingdom", "france", "italy", "switzerland", "germany",
    "australia", "canada", "singapore", "hong kong", "thailand", "vietnam", "uae", "dubai", "saudi", "new york", "miami",
    "los angeles", "london", "tokyo", "osaka", "paris", "bangkok", "shanghai", "sydney", "maldives", "monaco", "toronto",
)
_ASCII = re.compile(r"^[\x20-\x7e]+$")


def _count(norm: str, terms) -> int:
    n = 0
    for t in terms:
        pat = re.escape(t)
        if _ASCII.match(t):
            pat = r"(?<![a-z0-9])" + pat + r"(?![a-z0-9])"
        if re.search(pat, norm):
            n += 1
    return n


def detect_region(text) -> str:
    """본문 속 지명·국가명으로 지역을 추정한다. 한쪽 신호만 있을 때만 값을 정하고, 없거나 섞이면 `unknown`."""
    if type(text) is not str or not text:
        return "unknown"
    norm = unicodedata.normalize("NFC", text[:20000]).casefold()
    d, o = _count(norm, DOMESTIC_TERMS), _count(norm, OVERSEAS_TERMS)
    if d and not o:
        return "domestic"
    if o and not d:
        return "overseas"
    return "unknown"


def normalize_region(value) -> str:
    """기존 데이터의 region 값(`domestic`/`overseas`)을 그대로 받아들이고, 그 외(`global` 포함 이전에 정규화되지 않은 값)는 `unknown`."""
    return value if type(value) is str and value in ("domestic", "overseas") else "unknown"


def region_of(value) -> str:
    """항목의 region 값을 해석한다: enum 값이면 그대로, 자유 서술이면 지명으로 추정, 그 외 `unknown`."""
    norm = normalize_region(value)
    return norm if norm != "unknown" else detect_region(value)


def legacy_regions(data) -> tuple:
    """기존 데이터 dict를 읽기 전용으로 훑어 (region, item) 쌍을 돌려준다. 입력은 바꾸지 않는다."""
    out = []
    if type(data) is not dict:
        return ()
    for key, region in (("domestic", "domestic"), ("overseas", "overseas"), ("global", "overseas")):
        block = data.get(key)
        if type(block) is dict:  # 월간 global_case: {"deals": [...]}
            block = block.get("deals")
        if type(block) is list:
            out.extend((region, item) for item in block if type(item) is dict)
    for key in ("items", "deals"):  # 월간 amenity/facility 항목, 이전 월간 global_case의 deals: 항목별 region 필드
        rows = data.get(key)
        if type(rows) is list:
            out.extend((region_of(i.get("region")), i) for i in rows if type(i) is dict)
    return tuple(out)
