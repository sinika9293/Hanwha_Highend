"""P7-6: 보고서 문서 구성·검증·직렬화·저장 (원자적 쓰기, 기존 파일 보호, 오류 복구).

저장 경로 규칙(`data_dir` = 저장소의 data 폴더 등 호출자가 정한 루트; 이 모듈은 `data_dir` 안에만 쓴다)
- 주간: `<data_dir>/analytics/weekly/<주차 라벨>.insight.json`, `.lifestyle.json`, `.cross.json`, `<주차 라벨>.report.md`
- 월간: `<data_dir>/analytics/monthly/<YYYY-MM>_report_insight.json`, `_report_lifestyle.json`, `_report_cross.json`, `<YYYY-MM>_report.md`
`data_dir` 바로 아래에는 파일을 만들지 않는다(기존 중복 판정 색인이 `data/YYYY-MM-Wn_*.json`을 읽기 때문). 하위 폴더는 그 색인에 걸리지 않는다.

저장 규칙
- 먼저 모든 문서를 검증·직렬화한다(검증 실패면 아무것도 쓰지 않는다).
- 기본은 **기존 파일을 덮어쓰지 않는다**(`overwrite=False`면 하나라도 이미 있으면 아무것도 쓰지 않고 `exists` 오류).
- 같은 폴더의 임시 파일에 쓰고 flush/fsync 한 뒤 교체한다. 여러 파일은 하나씩 확정하되 중간에 실패하면 이미 확정한 파일을 되돌린다
  (덮어쓴 경우 백업에서 복원, 새로 만든 경우 삭제). 임시·백업 파일은 성공/실패와 관계없이 정리한다.
- 확정 후 다시 읽어 해시와 JSON 구조를 확인한다(`verify_failed`면 되돌린다).
`no_data` 보고서는 저장하지 않는다(빈 보고서를 만들지 않는다).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import stat
import uuid
from dataclasses import dataclass
from pathlib import Path

import report_render
import view_registry
from backends import mask_secrets

try:  # 공급자 토큰 형식(정밀도 높음). URL 필드에는 이것만 적용한다. 없으면 전체 검사로 물러난다(더 엄격한 쪽).
    from backends.base import _TOKEN_PATTERNS as _VENDOR_TOKEN_PATTERNS
except ImportError:  # pragma: no cover
    _VENDOR_TOKEN_PATTERNS = None

SCHEMA_VERSION = 1
DOMAINS = ("insight", "lifestyle")
KINDS = ("insight", "lifestyle", "cross")
_WEEK_RE = re.compile(r"^\d{4}-\d{2}-W\d+$")
_MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")

_BASE_KEYS = {"schema_version", "report_type", "rules_version", "domain", "status", "generated_on", "notes"}
_DOMAIN_KEYS = _BASE_KEYS | {"as_of", "comparison", "completeness", "counts", "inputs", "issues", "keywords", "label_basis", "quality", "regions",
                             "score_note", "tags", "top_articles", "view_changes", "views", "cross_file"}
_WEEKLY_DOMAIN_KEYS = _DOMAIN_KEYS | {"week", "previous_week"}
_MONTHLY_DOMAIN_KEYS = _DOMAIN_KEYS | {"month", "previous_month"}
_CROSS_KEYS = _BASE_KEYS | {"reason", "unique_articles", "min_sample", "tags", "shared", "insight_only", "lifestyle_only", "unused", "common_keywords"}
_WEEKLY_CROSS_KEYS = _CROSS_KEYS | {"week"}
_MONTHLY_CROSS_KEYS = _CROSS_KEYS | {"month", "as_of", "overall", "previous_month", "tag_changes", "interpretation", "label_basis", "completeness", "inputs"}
_DOMAIN_STATUS = ("ok", "empty", "no_data")
_CROSS_STATUS = ("ok", "insufficient", "no_data")
_TYPES = ("weekly", "monthly", "weekly_cross", "monthly_cross")


class StoreError(Exception):
    """`failures`는 `rollback_failed`일 때만 있다: 되돌리지 못한 항목의 구조화 목록(경로, 백업 경로, 단계, 오류 종류)."""

    def __init__(self, code: str, detail: str = "", *, failures=None):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail
        self.failures = list(failures) if failures else []


@dataclass(frozen=True)
class PlannedFile:
    path: Path
    text: str
    kind: str  # insight | lifestyle | cross | markdown


# ---------------------------------------------------------------------------
# 경로
# ---------------------------------------------------------------------------


def weekly_paths(data_dir, label) -> dict:
    if type(label) is not str or not _WEEK_RE.match(label):
        raise StoreError("path_invalid", "week label")
    base = Path(data_dir) / "analytics" / "weekly"
    return {**{k: base / f"{label}.{k}.json" for k in KINDS}, "markdown": base / f"{label}.report.md"}


def monthly_paths(data_dir, month) -> dict:
    if type(month) is not str or not _MONTH_RE.match(month):
        raise StoreError("path_invalid", "month")
    base = Path(data_dir) / "analytics" / "monthly"
    return {**{k: base / f"{month}_report_{k}.json" for k in KINDS}, "markdown": base / f"{month}_report.md"}


# ---------------------------------------------------------------------------
# 문서 구성
# ---------------------------------------------------------------------------


def weekly_documents(out) -> dict:
    """`build_weekly_reports` 결과 → 저장용 문서 3종. 도메인 문서의 교차 사본은 빼고 `cross_file` 참조만 둔다(교차는 한 번만 저장)."""
    if not isinstance(out, dict) or out.get("status") != "ok":
        raise StoreError("no_data", "weekly report has no data")
    label = out["week"]["label"]
    names = weekly_paths(".", label)
    docs = {}
    for d in DOMAINS:
        doc = {k: v for k, v in out[d].items() if k != "cross_trends"}
        doc["cross_file"] = names["cross"].name
        docs[d] = doc
    cross = out["cross_trends"]
    docs["cross"] = {"schema_version": out["insight"]["schema_version"], "report_type": "weekly_cross", "rules_version": out["insight"]["rules_version"], "domain": "cross",
                     "generated_on": out["insight"]["generated_on"], "week": out["week"], "notes": out["insight"]["notes"], **cross}
    return docs


def monthly_documents(out) -> dict:
    if not isinstance(out, dict) or out.get("status") != "ok":
        raise StoreError("no_data", "monthly report has no data")
    month = out["month"]["label"]
    names = monthly_paths(".", month)
    docs = {}
    for d in DOMAINS:
        doc = dict(out[d])
        doc["cross_file"] = names["cross"].name
        docs[d] = doc
    docs["cross"] = dict(out["cross"])
    return docs


# ---------------------------------------------------------------------------
# 검증
# ---------------------------------------------------------------------------


def _fail(detail):
    raise StoreError("validation_failed", detail)


def validate_document(doc) -> dict:
    """문서 구조를 검사한다: 필수 키, 상태, 기간 라벨, 분류 체계(레지스트리 ID·명칭·순서), 숫자 범위, JSON 직렬화 가능성. 통과하면 그대로 돌려준다."""
    if not isinstance(doc, dict):
        _fail("not_object")
    if doc.get("schema_version") != SCHEMA_VERSION or type(doc.get("schema_version")) is not int:
        _fail("schema_version")
    rtype, domain, status = doc.get("report_type"), doc.get("domain"), doc.get("status")
    if rtype not in _TYPES:
        _fail("report_type")
    cross = rtype.endswith("_cross")
    if (cross and domain != "cross") or (not cross and domain not in DOMAINS):
        _fail("domain")
    if status not in (_CROSS_STATUS if cross else _DOMAIN_STATUS):
        _fail("status")
    weekly = rtype.startswith("weekly")
    period = doc.get("week" if weekly else "month")
    if not isinstance(period, dict) or not (_WEEK_RE if weekly else _MONTH_RE).match(str(period.get("label"))):
        _fail("period_label")
    full = status != "no_data"
    need = _BASE_KEYS | {"week" if weekly else "month"}
    if full:
        need = (_WEEKLY_CROSS_KEYS if weekly else _MONTHLY_CROSS_KEYS) if cross else (_WEEKLY_DOMAIN_KEYS if weekly else _MONTHLY_DOMAIN_KEYS)
    missing = need - set(doc)
    if missing:
        _fail("missing_keys:" + ",".join(sorted(missing)))
    if not isinstance(doc["notes"], list):
        _fail("notes")
    reg = view_registry.get_registry()
    if full and not cross:
        want = [v for v in reg.views if (v.domain == "housing") == (domain == "insight")]
        views = doc["views"]
        if [v.get("view_id") for v in views] != [v.id for v in want] or [v.get("label") for v in views] != [v.label for v in want]:
            _fail("views_not_registry")  # 분류 체계(ID·명칭·순서)는 바뀌지 않는다
        for v in views:
            if type(v.get("primary_articles")) is not int or v["primary_articles"] < 0 or not 0 <= v.get("share", -1) <= 1:
                _fail("view_numbers")
        c = doc["counts"]
        if any(type(c.get(k)) is not int or c[k] < 0 for k in ("items_in", "unique_articles", "merged_items")):
            _fail("counts")
        if c["items_in"] - c["merged_items"] != c["unique_articles"]:
            _fail("counts_inconsistent")
        scores = [a.get("score") for a in doc["top_articles"]]
        if any(type(s) is not int or not 0 <= s <= 100 for s in scores) or scores != sorted(scores, reverse=True):
            _fail("scores")
        if doc["comparison"].get("status") not in ("ok", "insufficient"):
            _fail("comparison")
    if full and cross:
        tag_ids = list(reg.tag_ids())
        if [r.get("tag") for r in doc["tags"]] != tag_ids:
            _fail("tags_not_registry")
        parts = doc["shared"] + doc["insight_only"] + doc["lifestyle_only"] + doc["unused"]
        if status == "ok" and sorted(parts) != sorted(tag_ids):
            _fail("tag_partition")
        if status == "insufficient" and parts:
            _fail("insufficient_with_interpretation")
        if rtype == "monthly_cross" and status == "insufficient" and doc["interpretation"].get("statements"):
            _fail("insufficient_with_statements")
    try:
        text = json.dumps(doc, ensure_ascii=False, allow_nan=False, sort_keys=True)
        if json.loads(text) != doc:
            _fail("not_json_roundtrip")
    except (TypeError, ValueError):
        _fail("not_json_serializable")
    return doc


_URL_KEYS = frozenset({"url", "source_url", "urls"})
MAX_UNSAFE_REPORTED = 5


def _is_url_key(key) -> bool:
    return isinstance(key, str) and (key in _URL_KEYS or key.endswith("_url"))


def _unsafe_string(value: str, is_url: bool) -> bool:
    """비밀정보처럼 보이는가. 기사 URL은 `?token=` 같은 쿼리 이름 때문에 오탐이 잦아 공급자 토큰 형식만 검사하고, 그 밖의 문자열은 전체 규칙으로 검사한다."""
    if is_url and _VENDOR_TOKEN_PATTERNS is not None:
        return any(p.search(value) for p in _VENDOR_TOKEN_PATTERNS)
    return mask_secrets(value, {}) != value


def find_unsafe_fields(doc) -> list:
    """비밀정보처럼 보이는 문자열의 JSON 경로 목록(예: `$.top_articles[0].titles[0]`). 값 자체는 돌려주지 않는다."""
    found: list = []

    def walk(node, path, is_url):
        if len(found) >= MAX_UNSAFE_REPORTED:
            return
        if isinstance(node, str):
            if _unsafe_string(node, is_url):
                found.append(path)
        elif isinstance(node, dict):
            for k, v in node.items():
                walk(v, f"{path}.{k}", _is_url_key(k))
        elif isinstance(node, (list, tuple)):
            for i, v in enumerate(node):
                walk(v, f"{path}[{i}]", is_url)

    walk(doc, "$", False)
    return found


def _assert_safe(doc):
    found = find_unsafe_fields(doc)
    if found:
        raise StoreError("unsafe_content", "secret-like text at " + ", ".join(found))


def serialize_document(doc) -> str:
    """검증 후 JSON 텍스트(들여쓰기 2, 키 정렬, 마지막 줄바꿈). 비밀정보처럼 보이는 문자열이 있으면 그 위치와 함께 거부한다."""
    validate_document(doc)
    _assert_safe(doc)
    return json.dumps(doc, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n"


def load_saved_document(path) -> dict:
    """저장된 JSON을 읽어 검증한다(무결성 확인용)."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise StoreError("read_failed", type(e).__name__) from None
    return validate_document(data)


# ---------------------------------------------------------------------------
# 계획
# ---------------------------------------------------------------------------


def _plan(docs, paths, markdown) -> list:
    planned = [PlannedFile(paths[k], serialize_document(docs[k]), k) for k in KINDS]
    planned.append(PlannedFile(paths["markdown"], markdown, "markdown"))  # Markdown은 위에서 검사한 문서에서만 만들어지므로 따로 검사하지 않는다
    return planned


def plan_weekly(out, data_dir) -> list:
    docs = weekly_documents(out)
    for d in docs.values():
        validate_document(d)
    return _plan(docs, weekly_paths(data_dir, out["week"]["label"]), report_render.render_weekly_markdown(docs))


def plan_monthly(out, data_dir) -> list:
    docs = monthly_documents(out)
    for d in docs.values():
        validate_document(d)
    return _plan(docs, monthly_paths(data_dir, out["month"]["label"]), report_render.render_monthly_markdown(docs))


# ---------------------------------------------------------------------------
# 저장 루트 검증
# ---------------------------------------------------------------------------


def _is_link(path) -> bool:
    """심볼릭 링크 또는 Windows 정션/재해석 지점인가(존재하지 않으면 False)."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))


def validate_output_root(data_dir) -> Path:
    """저장 루트(`--out-dir`)를 검증한다. 거부: 문자열/경로가 아님, `..` 포함, 파일시스템 루트, 존재하지만 폴더가 아님,
    루트·`analytics`·`analytics/weekly|monthly` 중 이미 있는 것이 심볼릭 링크/정션(링크를 따라 의도한 트리 밖에 쓰는 것을 막는다).
    루트의 더 위쪽 경로 구성요소는 검사하지 않는다(운영체제 표준 경로가 링크인 경우가 있다)."""
    if not isinstance(data_dir, (str, os.PathLike)) or not str(data_dir).strip():
        raise StoreError("path_invalid", "out_dir missing")
    p = Path(data_dir)
    if ".." in p.parts:
        raise StoreError("path_invalid", "out_dir contains '..'")
    if p.parent == p:
        raise StoreError("path_invalid", "out_dir is a filesystem root")
    if p.exists() and not p.is_dir():
        raise StoreError("path_invalid", "out_dir is not a directory")
    for part in (p, p / "analytics", p / "analytics" / "weekly", p / "analytics" / "monthly"):
        if _is_link(part):
            raise StoreError("path_invalid", f"symlink or junction: {part.name}")
    return p


# ---------------------------------------------------------------------------
# 쓰기 (원자적, 기존 파일 보호, 복구)
# ---------------------------------------------------------------------------


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _tmp_name(path: Path) -> Path:
    return path.parent / f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"


def _write_temp(tmp: Path, data: bytes) -> None:
    with open(tmp, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())


def _commit(tmp: Path, final: Path, overwrite: bool) -> None:
    """임시 파일을 최종 이름으로 확정한다. 덮어쓰기 금지면 이미 있는 파일은 건드리지 않는다(원자적 생성)."""
    if overwrite:
        os.replace(tmp, final)
        return
    try:
        os.link(tmp, final)  # 이미 있으면 FileExistsError
    except FileExistsError:
        raise
    except OSError:
        # 하드 링크를 못 쓰는 파일시스템: 최종 이름을 배타적으로(O_EXCL) 먼저 만들어 선점한 뒤 그 자리에 교체한다.
        # 이름이 이미 있으면 FileExistsError — 존재 확인 후 교체(확인과 교체 사이의 틈)로 남의 파일을 덮어쓰지 않는다.
        fd = os.open(final, os.O_CREAT | os.O_EXCL | os.O_WRONLY)  # FileExistsError는 그대로 올린다
        os.close(fd)
        try:
            os.replace(tmp, final)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(final)  # 우리가 방금 만든 빈 자리표시 파일만 지운다
            raise
        return
    with contextlib.suppress(OSError):
        tmp.unlink()


def _cleanup(paths):
    for p in paths:
        with contextlib.suppress(OSError):
            Path(p).unlink()


def write_files(planned, *, overwrite=False) -> list:
    """계획된 파일들을 모두 쓰거나 아무것도 바꾸지 않는다(실패 시 되돌림). 반환: [{path, bytes, sha256}]."""
    planned = list(planned)
    if not planned:
        raise StoreError("nothing_to_write")
    finals = [Path(p.path) for p in planned]
    if len({str(f) for f in finals}) != len(finals):
        raise StoreError("path_invalid", "duplicate path")
    for f in finals:
        if f.is_dir() or (f.parent.exists() and not f.parent.is_dir()):
            raise StoreError("path_invalid", f.name)
        if _is_link(f) or _is_link(f.parent):  # 링크는 따라가지 않는다(대상 파일 보호, 트리 밖 쓰기 방지)
            raise StoreError("path_invalid", f"symlink or junction: {f.name}")
        if f.exists() and not overwrite:
            raise StoreError("exists", f.name)  # 아무것도 쓰기 전에 거부한다
    data = [p.text.encode("utf-8") for p in planned]
    temps: list = []
    backups: dict = {}
    done: list = []
    try:
        for f in finals:
            f.parent.mkdir(parents=True, exist_ok=True)
        for f, b in zip(finals, data):
            tmp = _tmp_name(f)
            temps.append(tmp)
            _write_temp(tmp, b)
        for f, tmp in zip(finals, temps):
            if overwrite and f.exists():  # overwrite=True일 때만: 되돌릴 수 있게 백업으로 옮긴 뒤 확정한다(덮어쓰지 않을 때는 남의 파일을 옮기지 않는다)
                bak = _tmp_name(f).with_suffix(".bak")
                os.replace(f, bak)
                backups[f] = bak
            try:
                _commit(tmp, f, overwrite)
            except FileExistsError:
                raise StoreError("exists", f.name) from None
            done.append(f)
        for f, b in zip(finals, data):  # 확정한 파일을 다시 읽어 확인
            if _sha(f.read_bytes()) != _sha(b):
                raise StoreError("verify_failed", f.name)
            if f.suffix == ".json":
                json.loads(f.read_text(encoding="utf-8"))
    except StoreError as e:
        failures = _rollback(finals, done, backups)
        _cleanup(temps)
        if failures:
            raise _rollback_error(failures, f"{e.code}:{e.detail}") from e
        raise e
    except (OSError, ValueError) as e:
        failures = _rollback(finals, done, backups)
        _cleanup(temps)
        if failures:
            raise _rollback_error(failures, f"write_failed:{type(e).__name__}") from e
        raise StoreError("write_failed", type(e).__name__) from None
    except BaseException as e:  # 중단(KeyboardInterrupt 등)은 그대로 다시 올리되, 되돌리지 못한 것이 있으면 노트로 남긴다
        failures = _rollback(finals, done, backups)
        _cleanup(temps)
        if failures:
            e.add_note(str(_rollback_error(failures, type(e).__name__)))
        raise
    _cleanup(list(backups.values()) + temps)
    return [{"path": str(f), "bytes": len(b), "sha256": _sha(b)} for f, b in zip(finals, data)]


def _rollback(finals, done, backups) -> list:
    """확정한 파일을 되돌린다: 새로 만든 파일은 지우고, 덮어쓰려고 백업으로 옮긴 파일은 백업에서 복원한다(백업까지만 하고 실패한 경우 포함).

    실패는 삼키지 않고 구조화해 돌려준다: [{"path", "backup", "step"("remove_new"|"restore"), "error"}].
    복원에 실패한 파일의 백업은 지우지 않는다(원본이 남아 있는 유일한 사본이다).
    """
    failures = []
    for f in reversed(finals):
        bak = backups.get(f)
        if f in done:
            try:
                f.unlink()
            except OSError as e:
                failures.append({"path": str(f), "backup": str(bak) if bak is not None else None, "step": "remove_new", "error": type(e).__name__})
        if bak is not None and Path(bak).exists():
            try:
                os.replace(bak, f)
            except OSError as e:
                failures.append({"path": str(f), "backup": str(bak), "step": "restore", "error": type(e).__name__})
    return failures


def _rollback_error(failures, cause) -> StoreError:
    """원래 오류(`cause`)와 되돌리지 못한 항목(경로·백업 경로)을 한 번에 담은 `rollback_failed` 오류."""
    parts = [f"{x['step']} {x['path']} (backup: {x['backup']}, {x['error']})" for x in failures]
    return StoreError("rollback_failed", f"cause={cause}; unrecovered: " + "; ".join(parts), failures=failures)


# ---------------------------------------------------------------------------
# 상위 API
# ---------------------------------------------------------------------------


def save_weekly(out, data_dir, *, overwrite=False) -> list:
    validate_output_root(data_dir)
    return write_files(plan_weekly(out, data_dir), overwrite=overwrite)


def save_monthly(out, data_dir, *, overwrite=False) -> list:
    validate_output_root(data_dir)
    return write_files(plan_monthly(out, data_dir), overwrite=overwrite)
