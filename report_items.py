"""P7-1: 기존 주간·구형 월간 데이터를 통합 Item으로 바꾸는 읽기 전용 어댑터와 주차→월 귀속 계산.

이 모듈은 **파일을 읽기만 한다**(쓰기·네트워크·AI·환경변수 없음). 기존 데이터에 없는 `date`/`source`/`region`/`tags`는 만들지 않는다:
없으면 `None`이고, 그 사실은 `Item.issues`에 코드로 남는다. 손상·누락은 보정하지 않고 `Problem`으로 기록한 뒤 해당 파일(또는 항목)만 건너뛴다.

원본 추적: 모든 Item은 `source_file`, 파일 안 위치(`ref` = `파일#bucket[.group][index]`), 원본 카테고리(`category`, 파일명 기준)와
원본 항목의 정규화 JSON 해시(`content_sha256`)를 가진다. 분류(View)·태그·지역 *추정*은 이 단계에서 하지 않는다(P7-2 이후).
`declared_region`은 파일이 스스로 선언한 값(`domestic`/`global`→`overseas`, 월간 항목의 `region` enum)일 뿐이다.

주차와 날짜의 분리
- `week.label`은 파일명·`week` 필드의 라벨(예 `2026-09-W3`)이고, 월 귀속에는 쓰지 않는다.
- 월 귀속의 근거는 파일의 `range_label`이 가리키는 실제 날짜이며, **그 범위 안의 일요일이 속한 달**이다(승인된 원칙).
- 라벨 규칙(그 달의 n번째 월요일이 시작하는 주)으로 계산한 날짜와 실제 날짜가 다르면 `label_date_conflict`를 기록하고 실제 날짜를 쓴다.
  `ops/legacy_weeks.json`에 승인된 예외 주차는 `approved_exception=True`로 표시하며, `legacy_aggregate`(월간 집계가 주간 라벨로 저장됨)는
  주간 시계열에서 제외(`series_eligible=False`)한다.
- 실제 날짜를 읽을 수 없을 때만 라벨 규칙 날짜로 귀속하고 `basis="label"`과 이슈 코드로 표시한다.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

import article_keys
import dates
import strict_json
import view_region
import view_registry

ROOT = Path(__file__).resolve().parent
DEFAULT_DATA_DIR = ROOT / "data"
DEFAULT_LEGACY_PATH = ROOT / "ops" / "legacy_weeks.json"

MAX_FILE_BYTES = 5_000_000
MAX_ITEMS_PER_FILE = 2000
DOMAINS = ("insight", "lifestyle")  # 내부 업무 구분(주거=insight, 라이프스타일=lifestyle)
BUCKETS = ("domestic", "global")
FACILITY_GROUPS = ("popular", "emerging")

_WEEKLY_FILE_RE = re.compile(r"^(\d{4}-\d{2}-W\d+)_([a-z_]+)\.json$")
_WEEK_LABEL_RE = re.compile(r"^(\d{4})-(\d{2})-W(\d+)$")
_MONTHLY_FILE_RE = re.compile(r"^(\d{4}-\d{2})_monthly\.json$")
_GLOBAL_CASE_FILE_RE = re.compile(r"^(\d{4}-\d{2})_global_case\.json$")
_RANGE_RE = re.compile(r"^(\d{4})년 (\d{1,2})월 (\d{1,2})일 ~ (?:(\d{4})년 )?(\d{1,2})월 (\d{1,2})일$")
_MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")

# 카테고리별 저장 형태(기존 데이터 확인 결과). 값: (스키마 종류, 제목 키, 항목에서 읽는 선택 필드, 있어야 정상인 필드)
_KIND_ARTICLE = "article"
_KIND_AMENITY = "amenity"
_KIND_FACILITY = "facility"
_KIND_GLOBAL_CASE = "global_case"
_TITLE_KEY = {_KIND_ARTICLE: "title", _KIND_AMENITY: "title", _KIND_FACILITY: "name", _KIND_GLOBAL_CASE: "project"}
_EXPECTED = {
    _KIND_ARTICLE: ("source", "source_url", "date"),
    _KIND_AMENITY: ("source", "source_url"),
    _KIND_FACILITY: ("source_url",),
    _KIND_GLOBAL_CASE: ("source_url",),
}


def kind_of(category: str) -> str:
    if category == "amenity":
        return _KIND_AMENITY
    if category == "facility":
        return _KIND_FACILITY
    if category == "global_case":
        return _KIND_GLOBAL_CASE
    return _KIND_ARTICLE  # trend + 라이프스타일 10개


# ---------------------------------------------------------------------------
# 데이터 형태
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class WeekInfo:
    label: str | None  # 파일의 주차 라벨(월간 파일은 None). 월 귀속에 쓰지 않는다.
    range_label: str | None
    start: date | None  # 실제 날짜(range_label 기준)
    end: date | None
    sunday: date | None  # 범위 안의 일요일 = 월 귀속 기준일
    attribution_month: str | None  # 'YYYY-MM' 또는 None(귀속 불가)
    basis: str  # range | label | monthly_file | none
    issues: tuple = ()
    label_start: date | None = None  # 라벨 규칙으로 계산한 날짜(비교용)
    label_end: date | None = None
    approved_exception: bool = False
    legacy_reason: str | None = None
    series_eligible: bool = False  # 주간 시계열에 쓸 수 있는가


@dataclass(frozen=True)
class Item:
    ref: str
    item_id: str
    content_sha256: str
    domain: str  # insight | lifestyle
    category: str  # 원본 분류(= 기존 ID, 파일명 기준)
    category_label: str
    schema_kind: str  # article | amenity | facility | global_case | legacy_monthly_*
    source_file: str
    bucket: str | None  # 파일이 선언한 구획: domestic | global (월간은 None)
    declared_region: str | None  # domestic | overseas (파일이 선언한 값만), 없으면 None
    group: str | None  # facility: popular | emerging
    index: int
    title: str
    summary: str | None
    source: str | None
    source_url: str | None
    date_raw: str | None
    published: date | None  # parse_published가 high/medium 신뢰도로 해석한 날짜만
    date_status: str  # ok | missing | unparsed | low_confidence
    facility_type: str | None
    trend_label: str | None
    location: str | None
    developer: str | None
    highlight: str | None
    region_text: str | None  # 구형 월간 global_case의 자유 서술 지역(해석하지 않고 보존)
    week: WeekInfo
    duplicate_of: str | None = None
    issues: tuple = ()
    derived_from_weeks: tuple = ()

    @property
    def attribution_month(self):
        return self.week.attribution_month

    @property
    def series_eligible(self):
        return self.week.series_eligible


@dataclass(frozen=True)
class Problem:
    file: str
    code: str
    detail: str = ""


@dataclass(frozen=True)
class FileReport:
    file: str
    category: str | None
    week: WeekInfo | None
    item_count: int
    skipped_items: int
    problems: tuple = ()


@dataclass(frozen=True)
class LoadResult:
    items: tuple
    files: tuple
    problems: tuple
    ignored: tuple  # 읽지 않은 파일 이름(기사 데이터가 아니거나 형식 불명)


# ---------------------------------------------------------------------------
# 주차·날짜 계산 (순수 함수)
# ---------------------------------------------------------------------------


def label_week_dates(label):
    """라벨 규칙: `YYYY-MM-Wn` = 그 달의 n번째 월요일에 시작하는 주(월~일). 그런 주가 없으면 None."""
    m = _WEEK_LABEL_RE.match(label) if type(label) is str else None
    if not m:
        return None
    year, month, n = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if not 1 <= month <= 12 or n < 1:
        return None
    first = date(year, month, 1)
    monday = first + timedelta(days=(7 - first.weekday()) % 7)  # 그 달의 첫 월요일
    monday += timedelta(days=7 * (n - 1))
    if monday.month != month:
        return None
    return monday, monday + timedelta(days=6)


def parse_range_label(text):
    """`2026년 9월 8일 ~ 9월 14일` → (start, end). 끝 연도가 없으면 시작 연도(월이 거꾸로 가면 다음 해). 해석 불가면 None."""
    m = _RANGE_RE.match(text.strip()) if type(text) is str else None
    if not m:
        return None
    sy, sm, sd, ey, em, ed = m.groups()
    try:
        start = date(int(sy), int(sm), int(sd))
        end_year = int(ey) if ey else (int(sy) if int(em) >= int(sm) else int(sy) + 1)  # 월이 거꾸로 가면 다음 해(연말-연초 주)
        end = date(end_year, int(em), int(ed))
    except ValueError:
        return None
    return (start, end) if end >= start else None


def attribution_for_range(start, end):
    """실제 날짜 범위의 월 귀속. (sunday, 'YYYY-MM' | None, 이슈 코드 튜플). 범위 안의 일요일이 속한 달이다."""
    issues = []
    days = (end - start).days + 1
    if days > 7:
        return None, None, ("range_not_a_week",)
    sundays = [start + timedelta(days=i) for i in range(days) if (start + timedelta(days=i)).isoweekday() == 7]
    if len(sundays) != 1:
        return None, None, ("no_sunday_in_range",)
    if not (start.isoweekday() == 1 and days == 7):
        issues.append("range_not_monday_to_sunday")
    sunday = sundays[0]
    return sunday, f"{sunday.year:04d}-{sunday.month:02d}", tuple(issues)


def week_info(label, range_label, legacy=None) -> WeekInfo:
    """주차 라벨과 range_label로 WeekInfo를 만든다. 실제 날짜가 우선이고 라벨 날짜는 비교·대체용이다."""
    legacy = legacy or {}
    entry = legacy.get(label) if type(label) is str else None
    reason = entry.get("reason") if isinstance(entry, dict) else None
    label_dates = label_week_dates(label)
    issues = []
    actual = parse_range_label(range_label)
    if range_label is None or range_label == "":
        issues.append("range_label_missing")
    elif actual is None:
        issues.append("range_label_unparsed")
    if label_dates is None:
        issues.append("label_week_not_in_month")

    start = end = sunday = None
    month = None
    basis = "none"
    if actual is not None:
        start, end = actual
        sunday, month, more = attribution_for_range(start, end)
        issues.extend(more)
        basis = "range" if month else "none"
        if label_dates is not None and (start, end) != label_dates:
            issues.append("label_date_conflict")
        if month and type(label) is str and label[:7] != month:
            issues.append("month_differs_from_label")
    elif label_dates is not None:  # 실제 날짜를 읽을 수 없을 때만 라벨 규칙으로 대체(표시함)
        start, end = label_dates
        sunday, month, _ = attribution_for_range(start, end)
        basis = "label" if month else "none"
        issues.append("attribution_from_label")
    aggregate = reason == "legacy_aggregate"
    if aggregate:
        issues.append("legacy_aggregate_excluded_from_series")
    return WeekInfo(
        label=label, range_label=range_label if type(range_label) is str else None, start=start, end=end, sunday=sunday,
        attribution_month=month, basis=basis, issues=tuple(dict.fromkeys(issues)),
        label_start=label_dates[0] if label_dates else None, label_end=label_dates[1] if label_dates else None,
        approved_exception=reason is not None, legacy_reason=reason,
        series_eligible=month is not None and not aggregate,
    )


def monthly_file_week(month_label, legacy_reason=None) -> WeekInfo:
    """구형 월간 파일: 월은 파일명에서 오고(basis=monthly_file), 주간 시계열에는 쓰지 않는다."""
    ok = type(month_label) is str and _MONTH_RE.match(month_label[:7] if len(month_label) >= 7 else "") is not None
    return WeekInfo(label=None, range_label=None, start=None, end=None, sunday=None,
                    attribution_month=month_label if ok else None, basis="monthly_file" if ok else "none",
                    issues=() if ok else ("month_label_invalid",), series_eligible=False, legacy_reason=legacy_reason)


# ---------------------------------------------------------------------------
# 항목 변환
# ---------------------------------------------------------------------------


def _s(value):
    """비어 있지 않은 문자열이면 그대로, 아니면 None. (보정하지 않는다)"""
    return value if type(value) is str and value.strip() else None


def _canon_sha(raw) -> str:
    return hashlib.sha256(json.dumps(raw, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _date_fields(raw_value):
    if raw_value is None or (type(raw_value) is str and not raw_value.strip()):
        return None, None, "missing"
    parsed = dates.parse_published(raw_value) if type(raw_value) is str else None
    if parsed is None:
        return (raw_value if type(raw_value) is str else None), None, "unparsed"
    if parsed.confidence not in dates.USABLE_CONFIDENCE:
        return raw_value, None, "low_confidence"
    return raw_value, parsed.date, "ok"


def _make_item(raw, *, kind, schema_kind, category, source_file, bucket, group, index, week, pointer, declared_region,
               derived_from_weeks=(), title_key=None):
    """원본 항목 하나를 Item으로. 제목이 없으면 (None, 이유)."""
    reg = view_registry.get_registry()
    view = reg.by_id(category)
    title = _s(raw.get(title_key or _TITLE_KEY.get(kind, "title")))
    if title is None:
        return None, "missing_title"
    issues = []
    for field_name in _EXPECTED.get(kind, ()):
        if _s(raw.get(field_name)) is None:
            issues.append(f"missing_{field_name}")
    url = _s(raw.get("source_url"))
    if url is not None and not url.lower().startswith(("http://", "https://")):
        issues.append("source_url_not_http")
    date_raw, published, date_status = _date_fields(raw.get("date"))
    if date_status in ("unparsed", "low_confidence"):
        issues.append(f"date_{date_status}")
    summary = _s(raw.get("summary")) or _s(raw.get("description")) or _s(raw.get("news"))
    if summary is None:
        issues.append("missing_summary")
    ref = f"{source_file}#{pointer}"
    item = Item(
        ref=ref, item_id="it1:" + hashlib.sha256(ref.encode("utf-8")).hexdigest()[:20], content_sha256=_canon_sha(raw),
        domain="insight" if view.domain == "housing" else "lifestyle", category=category, category_label=view.label,
        schema_kind=schema_kind, source_file=source_file, bucket=bucket, declared_region=declared_region, group=group,
        index=index, title=title, summary=summary, source=_s(raw.get("source")), source_url=url, date_raw=date_raw,
        published=published, date_status=date_status, facility_type=_s(raw.get("facility_type")),
        trend_label=_s(raw.get("trend")) if kind == _KIND_FACILITY else None, location=_s(raw.get("location")),
        developer=_s(raw.get("developer")), highlight=_s(raw.get("highlight")),
        region_text=_s(raw.get("region")) if schema_kind == "legacy_monthly_global_case" else None,
        week=week, issues=tuple(issues), derived_from_weeks=tuple(derived_from_weeks),
    )
    return item, None


def _mark_duplicates(items):
    """같은 파일 안의 중복에 `duplicate_of`를 단다(항목은 지우지 않는다).

    중복 = 원본 내용이 같거나, 같은 URL 키 + 같은 정규화 제목. 같은 URL을 근거로 한 서로 다른 항목(한 기사에서 시설 여러 개를
    뽑은 경우 등)은 중복이 아니므로 `shared_source_url` 이슈만 단다.
    """
    seen_content: dict = {}
    seen_url_title: dict = {}
    seen_url: dict = {}
    out = []
    for it in items:
        ukey = article_keys.url_key(it.source_url) if it.source_url else None
        norm_title = article_keys.key_text(it.title)
        first = seen_content.get((it.source_file, it.content_sha256))
        if first is None and ukey is not None:
            first = seen_url_title.get((it.source_file, ukey, norm_title))
        if first is not None:
            out.append(_replace(it, duplicate_of=first, issues=it.issues + ("duplicate_in_file",)))
            continue
        seen_content[(it.source_file, it.content_sha256)] = it.ref
        extra = ()
        if ukey is not None:
            seen_url_title[(it.source_file, ukey, norm_title)] = it.ref
            if (it.source_file, ukey) in seen_url:
                extra = ("shared_source_url",)
            else:
                seen_url[(it.source_file, ukey)] = it.ref
        out.append(_replace(it, issues=it.issues + extra) if extra else it)
    return out


def _replace(item, **changes):
    values = {f: getattr(item, f) for f in item.__dataclass_fields__}
    values.update(changes)
    return Item(**values)


def _declared(bucket):
    return {"domestic": "domestic", "global": "overseas"}.get(bucket)


def adapt_weekly_payload(file_name, payload, week, category, legacy_problems=None):
    """주간 파일 한 개의 payload를 Item들로. (items, skipped_count, problems)."""
    problems = []
    items = []
    skipped = 0
    kind = kind_of(category)
    for bucket in BUCKETS:
        block = payload.get(bucket)
        if block is None:
            problems.append(Problem(file_name, "bucket_missing", bucket))
            continue
        if kind == _KIND_FACILITY:
            if type(block) is not dict:
                problems.append(Problem(file_name, "bucket_invalid", bucket))
                continue
            groups = [(g, block.get(g)) for g in FACILITY_GROUPS]
            extra = set(block) - set(FACILITY_GROUPS)
            if extra:
                problems.append(Problem(file_name, "unknown_group", f"{bucket}:{sorted(extra)}"))
        else:
            groups = [(None, block)]
        for group, rows in groups:
            if rows is None:
                problems.append(Problem(file_name, "group_missing", f"{bucket}.{group}"))
                continue
            if type(rows) is not list:
                problems.append(Problem(file_name, "bucket_invalid", f"{bucket}.{group or ''}"))
                continue
            if len(rows) > MAX_ITEMS_PER_FILE:
                problems.append(Problem(file_name, "too_many_items", f"{bucket}.{group or ''}"))
                continue
            for index, raw in enumerate(rows):
                pointer = f"{bucket}{'.' + group if group else ''}[{index}]"
                if type(raw) is not dict:
                    skipped += 1
                    problems.append(Problem(file_name, "item_not_object", pointer))
                    continue
                item, why = _make_item(raw, kind=kind, schema_kind=kind, category=category, source_file=file_name, bucket=bucket,
                                       group=group, index=index, week=week, pointer=pointer, declared_region=_declared(bucket))
                if item is None:
                    skipped += 1
                    problems.append(Problem(file_name, "item_skipped_" + why, pointer))
                else:
                    items.append(item)
    return _mark_duplicates(items), skipped, problems


# ---------------------------------------------------------------------------
# 파일 읽기
# ---------------------------------------------------------------------------


def _load_json(path: Path):
    """(payload, problem_code). 크기 제한과 엄격한 JSON 규칙(중복 키·NaN 거부)을 적용한다."""
    try:
        if os.path.getsize(path) > MAX_FILE_BYTES:
            return None, "file_too_large"
        return strict_json.load_path(path), None
    except strict_json.StrictJsonError:
        return None, "json_invalid"
    except OSError:
        return None, "file_unreadable"


def load_legacy_weeks(path=None):
    """ops/legacy_weeks.json의 승인된 예외 주차({라벨: {reason}}). (registry, problem_code|None). 읽기만 한다."""
    path = Path(path or DEFAULT_LEGACY_PATH)
    if not path.exists():
        return {}, None
    payload, code = _load_json(path)
    if code or type(payload) is not dict or type(payload.get("weeks")) is not dict:
        return {}, "legacy_registry_invalid"
    out = {}
    for label, info in payload["weeks"].items():
        if isinstance(info, dict) and info.get("approved") is True and type(label) is str and _WEEK_LABEL_RE.match(label):
            reason = info.get("reason")
            out[label] = {"reason": reason if type(reason) is str and re.match(r"^[a-z_]{1,40}$", reason) else "legacy"}
    return out, None


def read_weekly_file(path, legacy=None):
    """주간 파일 하나 → (FileReport, items). 어떤 문제가 있어도 예외를 던지지 않는다."""
    path = Path(path)
    name = path.name
    m = _WEEKLY_FILE_RE.match(name)
    if not m:
        return FileReport(name, None, None, 0, 0, (Problem(name, "file_name_invalid"),)), ()
    label, category = m.groups()
    if view_registry.get_registry().by_id(category) is None:
        return FileReport(name, category, None, 0, 0, (Problem(name, "unknown_category", category),)), ()
    payload, code = _load_json(path)
    if code:
        return FileReport(name, category, None, 0, 0, (Problem(name, code),)), ()
    if type(payload) is not dict:
        return FileReport(name, category, None, 0, 0, (Problem(name, "payload_not_object"),)), ()
    problems = []
    if payload.get("week") != label:
        problems.append(Problem(name, "week_mismatch", f"file={label!r} payload={payload.get('week')!r}"))
    if payload.get("category") != category:
        problems.append(Problem(name, "category_mismatch", f"file={category!r} payload={payload.get('category')!r}"))
    if problems:  # 어느 쪽이 맞는지 추측하지 않는다 — 파일 전체를 건너뛴다
        return FileReport(name, category, None, 0, 0, tuple(problems)), ()
    week = week_info(label, payload.get("range_label"), legacy)
    items, skipped, item_problems = adapt_weekly_payload(name, payload, week, category)
    return FileReport(name, category, week, len(items), skipped, tuple(item_problems)), tuple(items)


def read_legacy_monthly_file(path):
    """구형 월간 파일(`YYYY-MM_monthly.json` 또는 `YYYY-MM_global_case.json`) → (FileReport, items). 주간 시계열에는 쓰지 않는다."""
    path = Path(path)
    name = path.name
    mm, gm = _MONTHLY_FILE_RE.match(name), _GLOBAL_CASE_FILE_RE.match(name)
    if not (mm or gm):
        return FileReport(name, None, None, 0, 0, (Problem(name, "file_name_invalid"),)), ()
    month = (mm or gm).group(1)
    week = monthly_file_week(month)
    payload, code = _load_json(path)
    if code:
        return FileReport(name, None, week, 0, 0, (Problem(name, code),)), ()
    if type(payload) is not dict:
        return FileReport(name, None, week, 0, 0, (Problem(name, "payload_not_object"),)), ()
    problems, items, skipped = [], [], 0
    if gm:  # 평면 구조 {market_overview, deals[], ...}
        rows = payload.get("deals")
        if type(rows) is not list:
            return FileReport(name, "global_case", week, 0, 0, (Problem(name, "deals_missing"),)), ()
        for index, raw in enumerate(rows):
            pointer = f"deals[{index}]"
            if type(raw) is not dict:
                skipped += 1
                problems.append(Problem(name, "item_not_object", pointer))
                continue
            declared = view_region.normalize_region(raw.get("region"))
            item, why = _make_item(raw, kind=_KIND_GLOBAL_CASE, schema_kind="legacy_monthly_global_case", category="global_case",
                                   source_file=name, bucket=None, group=None, index=index, week=week, pointer=pointer,
                                   declared_region=declared if declared != "unknown" else None, title_key="project")
            if item is None:
                skipped += 1
                problems.append(Problem(name, "item_skipped_" + why, pointer))
            else:
                items.append(item)
        return FileReport(name, "global_case", week, len(items), skipped, tuple(problems)), tuple(_mark_duplicates(items))
    status = payload.get("status")
    if status != "published":  # in_progress/coming_soon 파일은 자리표시(placeholder)이므로 읽지 않는다
        return FileReport(name, None, week, 0, 0, (Problem(name, "not_published", str(status)),)), ()
    source_weeks = payload.get("source_weeks")
    derived = tuple(w for w in source_weeks if type(w) is str) if type(source_weeks) is list else ()
    for category in ("amenity", "facility"):
        section = payload.get(category)
        rows = section.get("items") if isinstance(section, dict) else None
        if type(rows) is not list:
            problems.append(Problem(name, "section_missing", category))
            continue
        for index, raw in enumerate(rows):
            pointer = f"{category}.items[{index}]"
            if type(raw) is not dict:
                skipped += 1
                problems.append(Problem(name, "item_not_object", pointer))
                continue
            declared = view_region.normalize_region(raw.get("region"))
            item, why = _make_item(raw, kind=kind_of(category), schema_kind=f"legacy_monthly_{category}", category=category,
                                   source_file=name, bucket=None, group=None, index=index, week=week, pointer=pointer,
                                   declared_region=declared if declared != "unknown" else None, derived_from_weeks=derived,
                                   title_key="name")  # 구형 월간 amenity/facility 항목은 `name`/`description`을 쓴다
            if item is None:
                skipped += 1
                problems.append(Problem(name, "item_skipped_" + why, pointer))
            else:
                items.append(item)
    for section in ("trend", "listings"):  # 기사 항목 구조가 아니거나(원칙상) 포함하지 않는 섹션
        if section in payload:
            problems.append(Problem(name, "section_not_adapted", section))
    return FileReport(name, None, week, len(items), skipped, tuple(problems)), tuple(_mark_duplicates(items))


def load_weekly_items(data_dir=None, legacy_path=None, *, include_legacy_monthly=False) -> LoadResult:
    """data 디렉터리의 주간 기사 파일(`YYYY-MM-Wn_<카테고리>.json`)을 모두 읽어 Item으로 합친다(이름순, 결정적).

    구형 월간 파일은 `include_legacy_monthly=True`일 때만 읽는다(주간 시계열과 섞이지 않도록 `series_eligible=False`).
    """
    data_dir = Path(data_dir or DEFAULT_DATA_DIR)
    legacy, legacy_code = load_legacy_weeks(legacy_path)
    files, items, problems, ignored = [], [], [], []
    if legacy_code:
        problems.append(Problem("ops/legacy_weeks.json", legacy_code))
    try:
        names = sorted(p.name for p in data_dir.iterdir() if p.is_file() and p.suffix == ".json")
    except OSError:
        return LoadResult((), (), tuple(problems) + (Problem(str(data_dir), "data_dir_unreadable"),), ())
    for name in names:
        path = data_dir / name
        if _WEEKLY_FILE_RE.match(name):
            report, got = read_weekly_file(path, legacy)
        elif include_legacy_monthly and (_MONTHLY_FILE_RE.match(name) or _GLOBAL_CASE_FILE_RE.match(name)):
            report, got = read_legacy_monthly_file(path)
        else:
            ignored.append(name)
            continue
        files.append(report)
        items.extend(got)
        problems.extend(report.problems)
    return LoadResult(tuple(items), tuple(files), tuple(problems), tuple(ignored))


# ---------------------------------------------------------------------------
# 조회 보조 (순수 함수)
# ---------------------------------------------------------------------------


def month_weeks(files, month: str) -> tuple:
    """월에 귀속되는 (주차 라벨, 시작일) 목록(주간 시계열에 쓸 수 있는 것만, 중복 제거, 날짜순)."""
    found = {}
    for f in files:
        w = f.week
        if w is not None and w.series_eligible and w.attribution_month == month and w.start is not None:
            found[w.label] = w.start
    return tuple(sorted(found.items(), key=lambda kv: kv[1]))


def items_for_month(items, month: str) -> tuple:
    """월에 귀속되는 주간 Item(`series_eligible`만)."""
    return tuple(i for i in items if i.series_eligible and i.attribution_month == month)


def item_to_dict(item: Item) -> dict:
    """JSON 직렬화용 dict(날짜는 ISO 문자열). 순수 변환이며 원본을 바꾸지 않는다."""

    def conv(v):
        if isinstance(v, date):
            return v.isoformat()
        if isinstance(v, WeekInfo):
            return {f: conv(getattr(v, f)) for f in v.__dataclass_fields__}
        if isinstance(v, tuple):
            return [conv(x) for x in v]
        return v

    return {f: conv(getattr(item, f)) for f in item.__dataclass_fields__}
