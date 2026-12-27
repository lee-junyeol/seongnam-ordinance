#!/usr/bin/env python3
"""Self-contained incremental ELIS syncer for 경기도 성남시 자치법규 (v2 hardened)."""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
import zipfile
from collections import Counter, defaultdict
from datetime import date, datetime, timezone
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urlencode
from urllib.request import Request, urlopen
from xml.etree import ElementTree as ET
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup, Comment, NavigableString, Tag

ELIS = "https://www.elis.go.kr"
LIST_URL = ELIS + "/alrpop/locgovAlrPopup?ctpvCd=41&sggCd=130"
SEARCH_URL = ELIS + "/locgovalr/locgovSeAlrList"
REPEALED_LIST_URL = ELIS + "/allalr/allAlrList"
ATT_ZIP_URL = ELIS + "/allalr/attZipDown"
ATT_ONE_URL = ELIS + "/allalr/attListDown"
ATT_CALL_RE = re.compile(r"fnAttListDown\('(\d+)',\s*'(\d+)',\s*'(\d+)'\)")
OPERATIVE_SECTION_RE = re.compile(r"^#{2,3}\s+(?:제\s*\d+\s*조|전문\b)")
PARTIAL_COMMENCEMENT_RE = re.compile(
    r"일부\s*시행|부분\s*시행|각\s*호의\s*구분에\s*따른\s*날부터\s*시행|시행일을\s*달리"
)
PARTIAL_PROVISO_RE = re.compile(
    r"다만\s*,?[^.\n]*(?:부터\s*시행한다|시행한다|시행일은)"
)
PARTIAL_PROVISION_SPECIFIC_RE = re.compile(
    r"(?:제\s*\d+\s*조(?:\s*의\s*\d+)?|별표|별지|개정\s*규정|신설\s*규정|삭제\s*규정)"
    r"[^.\n]{0,80}(?:는|은)\s*[^.\n]{0,80}(?:부터\s*시행한다|시행한다)"
)
COMMENCEMENT_SENTENCE_RE = re.compile(r"[^.\n]*시행한다\.?")
COMMENCEMENT_DATE_EXPR_RE = re.compile(
    r"(?:\d{4}\s*년\s*\d{1,2}\s*월\s*\d{1,2}\s*일|공포\s*한\s*날|발령\s*한\s*날|"
    r"공포\s*후\s*\d+\s*(?:년|개월|일)|발령\s*후\s*\d+\s*(?:년|개월|일)|"
    r"고시\s*한\s*날|규칙으로\s*정하는\s*날|대통령령으로\s*정하는\s*날)"
)
LEADING_COMMENCEMENT_HEAD_RE = re.compile(
    r"(?m)^\s*제\s*\d+\s*조\s*\([^)]*시행일[^)]*\)\s*"
)
REPEAL_EVIDENCE_RE = re.compile(
    r"부칙\s*[<〈\[(][^>〉\])]*폐지|폐지한다|타법폐지|일괄폐지|유효기간"
)
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".tif", ".tiff", ".webp"}
MAX_ATTACHMENT_BYTES = 50 * 1024 * 1024
USER_AGENT = "SNLaw-Sync/2.0 (official document archive)"
MIN_ACTIVE_ROWS_GUARD = 800
SCHEMA_VERSION = "1.1.0"

ALL_KINDS = ("조례", "규칙", "의회규칙", "훈령", "예규")
REGION_PREFIX = Path("경기도") / "성남시"
POPUP_RE = re.compile(r"lawPopup(?:Nw)?\('[^']*','[^']*','[^']*','(\d+)','(\d+)'\)")
SEARCH_DETAIL_RE = re.compile(r"fnSrchDtls\('(\d+)',\s*'(\d+)'\)")

DATE_BASE = r"\d{4}[.-]\d{1,2}[.-]\d{1,2}"
DATE_FLEX = r"\d{4}\s*[.-]\s*\d{1,2}\s*[.-]\s*\d{1,2}"
EFFECTIVE_RE = re.compile(rf"\[\s*시행\s+({DATE_BASE})\s*\]")
PROMULGATION_BASE_RE = re.compile(
    rf"({DATE_BASE})\.?\s*(조례|의회규칙|규칙|훈령|예규)\s*제?\s*(\d+)\s*호"
)
PROMULGATION_EXT_RE = re.compile(
    rf"({DATE_FLEX})\.?\s*(의회조례|의회규칙|의회훈령|의회예규|조례|규칙|훈령|예규|지침)\s*제?\s*(\d+)\s*호"
)
CHANGE_PAREN_RE = re.compile(
    r"\(\s*(폐지제정|일부개정|전부개정|타법개정|일괄개정|타법폐지|일괄폐지|제정|폐지|개정)\s*\)"
)
CHANGE_PREFIX_RE = re.compile(
    r"(폐지제정|일부개정|전부개정|타법개정|일괄개정|타법폐지|일괄폐지|제정|폐지|개정)\s*\("
)
KIND_CANONICAL_MAP = {
    "의회조례": "조례",
    "의회규칙": "의회규칙",
    "의회훈령": "훈령",
    "의회예규": "예규",
    "조례": "조례",
    "규칙": "규칙",
    "훈령": "훈령",
    "예규": "예규",
}
ARTICLE_RE_SRC = r"제\s*(\d+)\s*조(?:\s*의\s*(\d+))?"
ARTICLE_HEAD_RE = re.compile(rf"^\s*{ARTICLE_RE_SRC}")
ARTICLE_HEADING_RE = re.compile(
    r"^\s*제\s*\d+\s*조(?:\s*의\s*\d+)?(?:\([^)]*\))?"
)
DELETE_MARK_SRC = (
    r"(?:[<〈〔\[(]\s*)?(?:본(?:조|항|호|목)\s*)?삭\s*제"
    r"(?:\s*[<〈\[]?\s*[\d.,\-]+)*\s*[>〉〕\])]?\.?"
)
DELETED_HEADING_RE = re.compile(
    rf"(?m)^[^\S\n]*{ARTICLE_RE_SRC}\s*{DELETE_MARK_SRC}(?=[ \t]*(?:\n|$))"
)
CHAPTER_RE = re.compile(r"^제\s*\d+\s*(편|장|절|관)\b")
ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

EPOCH_FLOOR_SECONDS = 0
GIT_AUTHOR_NAME = "SNLaw Bot"
GIT_AUTHOR_EMAIL = "snlaw@local"
GIT_BIN_FALLBACK = "/Library/Developer/CommandLineTools/usr/bin/git"


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def parse_iso(text: str) -> str:
    parts = text.strip().replace(".", "-").split("-")
    return date(*map(int, parts)).isoformat()


def _is_valid_iso(text: str | None) -> bool:
    if not text or not ISO_DATE_RE.match(text):
        return False
    try:
        date.fromisoformat(text)
        return True
    except ValueError:
        return False


def today_kst() -> str:
    return datetime.now(ZoneInfo("Asia/Seoul")).date().isoformat()


def now_kst_iso() -> str:
    return datetime.now(ZoneInfo("Asia/Seoul")).isoformat(timespec="seconds")


def body_url(doc_id: str, version: str) -> str:
    return ELIS + "/alrpop/alrDtlsPop?" + urlencode({"alrNo": doc_id, "histNo": version})


def make_soup(raw: bytes) -> BeautifulSoup:
    return BeautifulSoup(raw, "html.parser", from_encoding="utf-8")


def sanitize_segment(name: str) -> str:
    cleaned = name.replace("\r", " ").replace("\n", " ").replace("\t", " ")
    cleaned = cleaned.replace("/", "_").replace("\\", "_")
    cleaned = " ".join(cleaned.split())
    if not cleaned or cleaned in {".", ".."}:
        raise ValueError(f"invalid path segment: {name!r}")
    return cleaned


def doc_relpath(doc: dict) -> str:
    kind = sanitize_segment(doc["official_kind"])
    name = sanitize_segment(doc["name"])
    return (REGION_PREFIX / kind / name / "본문.md").as_posix()


def resolve_git_bin() -> str:
    candidates: list[str] = []
    which_git = shutil.which("git")
    if which_git:
        candidates.append(which_git)
    if GIT_BIN_FALLBACK not in candidates:
        candidates.append(GIT_BIN_FALLBACK)
    for candidate in candidates:
        if not Path(candidate).exists():
            continue
        try:
            proc = subprocess.run(
                [candidate, "--version"],
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError:
            continue
        if proc.returncode == 0:
            return candidate
    raise RuntimeError("no working git executable found")


def run_git(
    git_bin: str,
    args: list[str],
    *,
    cwd: Path,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        [git_bin, *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc


def detect_kind(name: str) -> str:
    for kind in ("조례", "규칙"):
        if name.endswith(kind):
            return kind
    return "기타(유형 미확인)"


def read_version_meta(text: str) -> dict:
    start = EFFECTIVE_RE.search(text)
    pub = PROMULGATION_BASE_RE.search(text)
    return {
        "effective": parse_iso(start.group(1)) if start else None,
        "promulgated": parse_iso(pub.group(1)) if pub else None,
        "official_kind": pub.group(2) if pub else None,
        "number": pub.group(3) if pub else None,
        "repealed": bool(re.search(r"\(\s*(?:일괄|타법)?폐지\s*\)", text)),
        "version_text": " ".join(text.split()),
    }


def extract_details(raw: bytes, doc_id: str) -> tuple[str, dict, object, dict]:
    page = make_soup(raw)
    title = page.select_one("#bdtSrch .title-area strong.tit")
    info = page.select_one("#bdtSrch .title-area p.txt")
    body = page.select_one("#bdtSrch .cont-area.no-scroll")
    if title is None or info is None or body is None:
        raise ValueError(f"missing ELIS version header or content for {doc_id}")
    history: dict[str, dict] = {}
    for a in page.select('a[onclick*="lawPopupNw"]'):
        m = POPUP_RE.search(a.get("onclick", ""))
        if m and m.group(1) == doc_id:
            history[m.group(2)] = read_version_meta(a.get("title") or a.get_text(" ", strip=True))
    return (
        title.get_text(strip=True),
        read_version_meta(info.get_text(" ", strip=True)),
        body,
        history,
    )


def eligible_version(current: dict, as_of: str) -> str:
    if current.get("effective") and current.get("promulgated"):
        if not (_is_valid_iso(current["effective"]) and _is_valid_iso(current["promulgated"])):
            return "version_unknown"
        if current["effective"] <= as_of and current["promulgated"] <= as_of:
            return "repealed" if current.get("repealed") else "active"
        return "future"
    return "version_unknown"


def earlier_version(history: dict, version: str, as_of: str) -> str | None:
    options = []
    for number, meta in history.items():
        if int(number) >= int(version):
            continue
        if meta.get("promulgated") and meta["promulgated"] > as_of:
            continue
        if meta.get("effective") and meta["effective"] > as_of:
            continue
        options.append((int(number), number, meta))
    if not options:
        return None
    _, number, meta = max(options)
    return number if eligible_version(meta, as_of) == "active" else None


def dom_text(node) -> str:
    parts: list[str] = []

    def walk(child) -> None:
        if isinstance(child, Comment):
            return
        if isinstance(child, NavigableString):
            parts.append(str(child))
            return
        if child.name in {"script", "style"}:
            return
        if child.name in {"p", "div", "li", "br"} and parts and not parts[-1].endswith("\n"):
            parts.append("\n")
        for element in child.children:
            walk(element)

    walk(node)
    return "".join(parts).strip()


def _extract_article_starts(text: str, node, first_heading_text: str) -> list[int]:
    first_pos = text.find(first_heading_text)
    if first_pos < 0:
        return [0]
    starts = {0}
    search_from = first_pos + len(first_heading_text)
    for deleted in DELETED_HEADING_RE.finditer(text, search_from):
        starts.add(deleted.start())
    for extra in node.select("strong.color-jo")[1:]:
        label = extra.get_text()
        if ARTICLE_HEAD_RE.match(label):
            pos = text.find(label, search_from)
            if pos >= 0:
                starts.add(pos)
    return sorted(starts)


def _format_article_segment(segment: str, heading_level: str) -> str:
    seg = segment.strip()
    if not seg:
        return ""
    match = ARTICLE_HEADING_RE.match(seg)
    if not match:
        return seg
    heading = " ".join(match.group(0).split())
    rest = seg[match.end() :].strip()
    if rest:
        return f"{heading_level} {heading}\n{rest}"
    return f"{heading_level} {heading}"


def _parse_promulgation_ext(
    version_text: str,
) -> tuple[str | None, str | None, str | None]:
    matches = list(PROMULGATION_EXT_RE.finditer(version_text or ""))
    if not matches:
        return None, None, None
    raw_date, raw_kind, raw_num = matches[-1].groups()
    compact_date = re.sub(r"\s+", "", raw_date)
    try:
        prom_iso = parse_iso(compact_date)
    except ValueError:
        prom_iso = None
    return prom_iso, raw_kind, raw_num


def _extract_change(version_text: str, fallback: str = "") -> str:
    text = version_text or ""
    paren_matches = list(CHANGE_PAREN_RE.finditer(text))
    if paren_matches:
        return paren_matches[-1].group(1)
    prefix_matches = list(CHANGE_PREFIX_RE.finditer(text))
    if prefix_matches:
        return prefix_matches[-1].group(1)
    return (fallback or "").strip()


def parse_elis_document(
    raw: bytes,
    row: dict,
    info: dict,
    version: str,
    as_of: str,
    *,
    is_current: bool = True,
) -> dict:
    doc_id = str(row["id"])
    title, meta, body, history = extract_details(raw, doc_id)
    children = body.find_all(recursive=False)

    has_chapters = False
    for node in children:
        text = dom_text(node).replace("\r\n", "\n").replace("\r", "\n")
        if not text:
            continue
        if node.select_one("strong.color-jo") or node.select("a[id^=attList]"):
            continue
        locator = node.get("id") or ""
        if locator.startswith("BUC") or text.startswith("부칙"):
            continue
        if CHAPTER_RE.match(text):
            has_chapters = True
            break

    article_level = "###" if has_chapters else "##"
    sections: list[str] = []
    attachments: list[dict] = []
    seen_attachments: set[tuple[str, str]] = set()

    for node in children:
        locator = node.get("id") or ""
        att_links = node.select("a[id^=attList]")
        if att_links:
            for a in att_links:
                att_id = str(a.get("id") or "")
                label = " ".join(a.get_text(" ", strip=True).split())
                if not label:
                    continue
                key = (att_id, label)
                if key in seen_attachments:
                    continue
                seen_attachments.add(key)
                attachments.append(
                    {
                        "id": att_id,
                        "label": label,
                        "href": str(a.get("href") or ""),
                    }
                )
            continue

        text = dom_text(node).replace("\r\n", "\n").replace("\r", "\n").strip()
        if not text:
            continue

        strong = node.select_one("strong.color-jo")
        art_match = ARTICLE_HEAD_RE.match(strong.get_text()) if strong else None
        if strong and art_match:
            heading_text = strong.get_text()
            if int(art_match.group(1)) == 0:
                pos = text.find(heading_text)
                preamble = (
                    text[pos + len(heading_text) :].strip()
                    if pos >= 0
                    else text
                )
                sections.append(f"## 전문\n{preamble}" if preamble else "## 전문")
                continue
            starts = _extract_article_starts(text, node, heading_text)
            for start, end in zip(starts, starts[1:] + [len(text)]):
                formatted = _format_article_segment(
                    text[start:end], article_level
                )
                if formatted:
                    sections.append(formatted)
        elif locator.startswith("BUC") or text.startswith("부칙"):
            lines = text.split("\n", 1)
            head_line = " ".join(lines[0].split())
            rest = lines[1].strip() if len(lines) > 1 else ""
            sections.append(f"## {head_line}\n{rest}" if rest else f"## {head_line}")
        elif chap_match := CHAPTER_RE.match(text):
            level = "##" if chap_match.group(1) in {"편", "장"} else "###"
            sections.append(f"{level} {' '.join(text.split())}")
        else:
            sections.append(text)

    if attachments:
        att_lines = "\n".join(f"- {att['label']}" for att in attachments)
        sections.append(f"## 별표·서식\n{att_lines}")

    version_text = meta.get("version_text", "")
    ext_prom, ext_kind, ext_num = _parse_promulgation_ext(version_text)
    promulgation_kind = ext_kind or meta.get("official_kind") or row["kind"]
    official_kind = (
        KIND_CANONICAL_MAP.get(promulgation_kind)
        or KIND_CANONICAL_MAP.get(meta.get("official_kind") or "")
        or row["kind"]
    )
    promulgated = (
        ext_prom
        or meta.get("promulgated")
        or (row.get("amendment_date") if is_current else None)
        or None
    )
    effective = meta.get("effective") or None
    number = ext_num or meta.get("number") or None
    change = _extract_change(
        version_text, row.get("change", "") if is_current else ""
    )
    status = "폐지" if meta.get("repealed") else "시행"
    source_url = info.get("url") or body_url(doc_id, version)

    return {
        "id": doc_id,
        "version": str(version),
        "name": " ".join(title.split()),
        "official_kind": official_kind,
        "promulgation_kind": promulgation_kind,
        "institution": "경기도 성남시",
        "department": (row.get("department") or "").strip(),
        "promulgated": promulgated,
        "effective": effective,
        "number": str(number) if number is not None else None,
        "change": change,
        "status": status,
        "as_of": as_of,
        "history_count": len(history),
        "sha256": info["sha256"],
        "source_url": source_url,
        "attachments": attachments,
        "sections": sections,
        "has_chapters": has_chapters,
        "version_text": version_text,
    }


def format_yaml_value(value) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    text = str(value)
    if ISO_DATE_RE.match(text):
        return text
    if any(ch in text for ch in ("\n", "\r", "\t")):
        return json.dumps(text, ensure_ascii=False)
    return "'" + text.replace("'", "''") + "'"


def render_markdown(doc: dict) -> str:
    frontmatter_items = [
        ("자치법규명", doc["name"]),
        ("자치법규종류", doc["official_kind"]),
        ("지자체기관명", doc["institution"]),
        ("소관부서", doc["department"] or None),
        ("공포일자", doc["promulgated"]),
        ("공포번호", doc["number"]),
        ("시행일자", doc["effective"]),
        ("제개정구분", doc["change"] or None),
        ("상태", doc["status"]),
        ("기준일", doc["as_of"]),
        ("elis_alr_no", doc["id"]),
        ("elis_hist_no", doc["version"]),
        ("연혁건수", doc["history_count"]),
        ("원문_sha256", doc["sha256"]),
        ("출처", doc["source_url"]),
    ]
    lines = ["---"]
    for key, value in frontmatter_items:
        lines.append(f"{key}: {format_yaml_value(value)}")
    lines.append("---")

    parts = ["\n".join(lines), f"# {doc['name']}"]
    parts.extend(section for section in doc["sections"] if section)
    return "\n\n".join(parts) + "\n"


def kst_iso_timestamp(iso_date: str | None) -> str:
    if not iso_date or not ISO_DATE_RE.match(iso_date):
        return "1970-01-01T09:00:00+09:00"
    dt = datetime.fromisoformat(f"{iso_date}T09:00:00+09:00")
    if int(dt.timestamp()) < EPOCH_FLOOR_SECONDS:
        return "1970-01-01T09:00:00+09:00"
    return f"{iso_date}T09:00:00+09:00"


def _format_commit_message(doc: dict, *, previous_path: str | None = None) -> str:
    label = doc["change"] or "현행"
    prom_kind = doc.get("promulgation_kind") or doc["official_kind"]
    number = f"{prom_kind} 제{doc['number']}호" if doc["number"] else "미상"
    lines = [
        f"{doc['official_kind']}: {doc['name']} ({label})",
        "",
        f"공포일자: {doc['promulgated'] or '미상'}",
        f"공포번호: {number}",
        f"시행일자: {doc['effective'] or '미상'}",
        f"소관부서: {doc['department'] or '미상'}",
        f"ELIS: {doc['source_url']}",
    ]
    if previous_path:
        lines.append(f"이전경로: {previous_path}")
    return "\n".join(lines)


def _ordered_kind_counts(counts: Counter) -> dict[str, int]:
    ordered = {k: counts[k] for k in ALL_KINDS if counts.get(k)}
    for kind, count in sorted(counts.items()):
        if kind not in ordered:
            ordered[kind] = count
    return ordered


def _norm_key(name: str) -> str:
    return unicodedata.normalize("NFC", name).casefold()


def _decode_zip_fullpath(info: zipfile.ZipInfo) -> str:
    if info.flag_bits & 0x800:
        decoded = info.filename
    else:
        try:
            decoded = info.filename.encode("cp437").decode("cp949")
        except (UnicodeEncodeError, UnicodeDecodeError):
            try:
                decoded = info.filename.encode("cp437").decode("euc-kr")
            except (UnicodeEncodeError, UnicodeDecodeError):
                decoded = info.filename
    return decoded.replace("\\", "/")


def extract_zip_entries_safe(zip_bytes: bytes) -> dict:
    """Safely read every ZIP entry via ZipInfo and assign collision-free names (N-01).

    - Validates full archive CRC via ``testzip()`` before returning any entry.
    - ALWAYS reads bytes using ``zf.read(info)`` (never by filename string).
    - Uses NFC+casefold normalization to detect duplicate entry names, basename
      collisions, extracted ``.md`` stem collisions, and original ``.md`` vs
      extracted ``.md`` collisions.
    - Preserves exact legacy filenames when no collisions exist.
    """
    raw_entries: list[dict] = []
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        bad = zf.testzip()
        if bad is not None:
            raise zipfile.BadZipFile(f"corrupt ZIP entry CRC: {bad}")
        idx = 0
        for info in zf.infolist():
            if info.is_dir():
                continue
            idx += 1
            data = zf.read(info)
            zip_full = _decode_zip_fullpath(info)
            decoded_base = _decode_zip_filename(info)
            sha = digest(data)
            raw_entries.append(
                {
                    "entry_index": idx,
                    "entry_id": f"e{idx:03d}_{sha[:12]}",
                    "zip_original_name": zip_full,
                    "decoded_basename": decoded_base,
                    "size": len(data),
                    "sha256": sha,
                    "data": data,
                }
            )

    # First pass: count normalized collisions across original names, basenames, stems.
    orig_full_counts = Counter(_norm_key(e["zip_original_name"]) for e in raw_entries)
    base_counts = Counter(_norm_key(e["decoded_basename"]) for e in raw_entries)
    stem_counts = Counter(_norm_key(Path(e["decoded_basename"]).stem) for e in raw_entries)
    md_target_keys = Counter(
        _norm_key(f"{Path(e['decoded_basename']).stem}.md") for e in raw_entries
    )
    all_orig_norm_keys = Counter(_norm_key(e["decoded_basename"]) for e in raw_entries)

    used_keys: set[str] = set()
    resolved_entries: list[dict] = []
    collisions_detected = 0
    max_allocation_attempts = 1000

    for e in raw_entries:
        base = e["decoded_basename"]
        p = Path(base)
        stem = p.stem
        suffix = p.suffix
        is_orig_md = suffix.lower() == ".md"
        reasons: list[str] = []

        if orig_full_counts[_norm_key(e["zip_original_name"])] > 1:
            reasons.append("duplicate_zip_entry_name")
        if base_counts[_norm_key(base)] > 1:
            reasons.append("duplicate_basename_or_casefold")
        if stem_counts[_norm_key(stem)] > 1:
            reasons.append("duplicate_extracted_md_stem")
        if md_target_keys[_norm_key(f"{stem}.md")] > 1 and "duplicate_extracted_md_stem" not in reasons:
            reasons.append("duplicate_extracted_md_stem")
        if is_orig_md or _norm_key(f"{stem}.md") in all_orig_norm_keys:
            reasons.append("original_md_collides_with_extracted_md")

        if not reasons:
            fname = base
            md_name = f"{stem}.md"
            if (
                _norm_key(fname) in used_keys
                or _norm_key(md_name) in used_keys
                or _norm_key(fname) == _norm_key(md_name)
            ):
                reasons.append("normalized_path_collision")

        if reasons:
            collisions_detected += 1
            tag = f"e{e['entry_index']:03d}_{e['sha256'][:8]}"
            allocated = False
            for attempt in range(max_allocation_attempts):
                extra = "" if attempt == 0 else f"_{attempt}"
                fname = f"{stem}__{tag}{extra}{suffix}"
                md_name = (
                    f"{stem}__{tag}{extra}__extract.md"
                    if is_orig_md
                    else f"{stem}__{tag}{extra}.md"
                )
                if (
                    _norm_key(fname) not in used_keys
                    and _norm_key(md_name) not in used_keys
                    and _norm_key(fname) != _norm_key(md_name)
                ):
                    allocated = True
                    break
            if not allocated:
                raise RuntimeError(
                    f"unable to allocate unique collision-free attachment path for {base!r}"
                )

        used_keys.add(_norm_key(fname))
        used_keys.add(_norm_key(md_name))
        resolved_entries.append(
            {
                **e,
                "filename": fname,
                "md_filename": md_name,
                "name_collision_resolved": bool(reasons),
                "collision_reasons": reasons,
            }
        )

    manifest_payload = sorted(
        [[r["filename"], int(r["size"]), str(r["sha256"])] for r in resolved_entries]
    )
    manifest_sha = digest(
        json.dumps(manifest_payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    )
    return {
        "manifest_sha256": manifest_sha,
        "entries": resolved_entries,
        "collisions_detected": collisions_detected,
    }


def compute_attachment_manifest(files: list[dict]) -> str:
    """Deterministic SHA-256 over sorted (filename, size, sha256) tuples."""
    canonical = sorted(
        [
            [str(f["filename"]), int(f["size"]), str(f["sha256"])]
            for f in files
        ]
    )
    payload = json.dumps(canonical, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return digest(payload)


def inspect_zip_manifest(zip_bytes: bytes) -> tuple[str, list[tuple[str, int, str]]]:
    """Decode ZIP entries safely via ZipInfo and return (manifest_sha256, sorted tuples)."""
    extracted = extract_zip_entries_safe(zip_bytes)
    entries = sorted(
        (r["filename"], int(r["size"]), str(r["sha256"])) for r in extracted["entries"]
    )
    return extracted["manifest_sha256"], entries


def _parse_frontmatter_and_body(md_text: str) -> tuple[dict[str, str | None], str]:
    """Parse YAML frontmatter written by render_markdown and split legal body."""
    m = re.match(r"\A---\n(.*?)\n---\n\n?(.*)\Z", md_text, re.S)
    if not m:
        return {}, md_text.strip()
    fm: dict[str, str | None] = {}
    for line in m.group(1).splitlines():
        if ":" not in line:
            continue
        key, val = line.split(":", 1)
        val = val.strip()
        if val == "null":
            fm[key.strip()] = None
        elif val.startswith("'") and val.endswith("'") and len(val) >= 2:
            fm[key.strip()] = val[1:-1].replace("''", "'")
        elif val.startswith('"') and val.endswith('"'):
            try:
                fm[key.strip()] = str(json.loads(val))
            except ValueError:
                fm[key.strip()] = val[1:-1]
        else:
            fm[key.strip()] = val
    return fm, m.group(2).strip()


def compute_substantive_content_hash(doc: dict) -> str:
    """Canonical SHA-256 of substantive legal content, independent of as_of / CSRF (N-06)."""
    body_parts = [f"# {doc['name']}"]
    body_parts.extend(s for s in doc.get("sections", []) if s)
    body_text = "\n\n".join(body_parts).strip()
    payload = {
        "id": str(doc["id"]),
        "version": str(doc["version"]),
        "name": doc["name"],
        "official_kind": doc["official_kind"],
        "department": (doc.get("department") or "").strip() or None,
        "promulgated": doc.get("promulgated") or None,
        "effective": doc.get("effective") or None,
        "number": str(doc["number"]) if doc.get("number") not in (None, "") else None,
        "change": (doc.get("change") or "").strip() or None,
        "status": doc["status"],
        "body": body_text,
    }
    return digest(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    )


def compute_substantive_hash_from_markdown(md_text: str) -> str:
    """Compute identical substantive SHA-256 directly from rendered Markdown bytes."""
    fm, body_text = _parse_frontmatter_and_body(md_text)
    payload = {
        "id": str(fm.get("elis_alr_no") or ""),
        "version": str(fm.get("elis_hist_no") or ""),
        "name": fm.get("자치법규명") or "",
        "official_kind": fm.get("자치법규종류") or "",
        "department": (fm.get("소관부서") or "").strip() or None,
        "promulgated": fm.get("공포일자") or None,
        "effective": fm.get("시행일자") or None,
        "number": str(fm.get("공포번호")) if fm.get("공포번호") not in (None, "") else None,
        "change": (fm.get("제개정구분") or "").strip() or None,
        "status": fm.get("상태") or "",
        "body": body_text,
    }
    return digest(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    )


def render_history_readme(
    *,
    as_of: str,
    institution: str,
    total_documents: int,
    total_versions: int,
    total_renames: int,
    counts_by_kind: dict[str, int],
    version_counts_by_kind: dict[str, int],
    repealed_documents_count: int = 0,
    repealed_total_versions: int = 0,
    repealed_counts_by_kind: dict[str, int] | None = None,
    attachments_summary: dict | None = None,
    archive_attachments_summary: dict | None = None,
) -> str:
    rep_counts = repealed_counts_by_kind or {}
    rows = []
    for kind in ALL_KINDS:
        rows.append(
            f"| {kind} | {counts_by_kind.get(kind, 0)}건 "
            f"| {version_counts_by_kind.get(kind, 0)}판본 "
            f"| {rep_counts.get(kind, 0)}건 |"
        )
    table = "\n".join(rows)
    att_sum = archive_attachments_summary or attachments_summary or {}
    att_docs = att_sum.get("docs_with_attachments", 0)
    att_files = att_sum.get("total_files", 0)
    att_mb = att_sum.get("total_bytes", 0) / (1024 * 1024)
    return f"""# {institution} 자치법규 ({as_of} 기준 전체 연혁·폐지·별표)

`legalize-kr/ordinance-kr` 호환 경로 규칙으로 정리한 {institution} 자치법규 저장소입니다.

- **현행 자치법규**: **{total_documents}건** (**{total_versions}개 연혁 판본**, 제명·분류 변경 추적 **{total_renames}건**)
- **폐지된 자치법규**: **{repealed_documents_count}건** (**{repealed_total_versions}개 연혁 판본**, 폐지 전 최종 본문 + 폐지 부칙 병합 보존)
- **별표·서식 첨부**: **{att_docs}건** 자치법규, **{att_files}개 파일** (원본 + Markdown 텍스트/표 추출본, 총 {att_mb:.1f} MB)

> **주의**: 본 저장소의 `tools/check_pr.py`는 경량 PR 구조·인용 점검기이며, 원문 HTML 기반 Lean 4 정형 검증 파이프라인(`SNLaw`)을 대체하지 않습니다.

## 수록 현황

| 자치법규 종류 | 현행 건수 | 현행 연혁 판본 | 폐지 건수 |
| :--- | ---: | ---: | ---: |
{table}
| **합계** | **{total_documents}건** | **{total_versions}판본** | **{repealed_documents_count}건** |

## 디렉토리 구조

```text
경기도/성남시/{{자치법규종류}}/{{자치법규명}}/본문.md
경기도/성남시/{{자치법규종류}}/{{자치법규명}}/별표/{{파일명}}.{{hwp|hwpx|pdf|txt|...}}
경기도/성남시/{{자치법규종류}}/{{자치법규명}}/별표/{{파일명}}.md
경기도/성남시/폐지/{{자치법규종류}}/{{자치법규명}}/본문.md
```

- `자치법규종류`: `조례`, `규칙`, `의회규칙`, `훈령`, `예규` (ELIS 본문 헤더 기준 분류)
- 폐지 자치법규는 ELIS 폐지 목록 및 본문 부칙·시행일 검증 통과 후에만 `폐지/` 하위로 이동하며, 충돌·미래·누락은 `HOLD`로 보류합니다.
- 제명 개정·분류 변경·폐지 시 이전 경로(`본문.md` 및 `별표/`)를 새 경로로 이동하고 모든 인덱스 경로·해시·출력을 갱신합니다.
- 과거 연혁(1980~2000년대 구판) 일부는 ELIS 원천 헤더에 `[시행 ...]`이 미기재되어 `시행일자: null`로 보존합니다.

## 릴리스 태그 안내

- `as-of-2026-12-19`: 현행 950건 및 과거 연혁 3,693판본 초기 스냅샷 (폐지·별표 추가 이전)
- `as-of-2026-12-19-full`: 현행 950건 + 폐지 275건 + 별표·서식 2,230파일(원본·추출본) 스냅샷

## 자동 동기화 및 PR 검증 (GitHub Actions)

- **일일 ELIS 동기화** (`.github/workflows/sync-elis.yml`): `main` 직접 push 없이 격리 스테이징 브랜치(`sync/elis-*`)에서 실행하고 `pytest` · `verify_archive.py` · `check_pr.py` 통과 시 PR을 생성합니다. 매주 월요일에는 `--verify-hashes`로 동일 `histNo` 원문·첨부 manifest 변경까지 검사합니다.
- **PR 검증 CI** (`.github/workflows/pr-check.yml`): `main` 대상 PR에서 `tools/test_tools.py`, `tools/verify_archive.py`, `tools/check_pr.py`를 실행합니다.

## 활용 예시

```bash
# 로컬 증분 동기화 미리보기
python tools/sync_elis.py --dry-run

# 전체 아카이브 무결성 전수 검사
python tools/verify_archive.py --repo-dir .

# 동일 판본 원문 정정·첨부 교체 정밀 검사
python tools/sync_elis.py --dry-run --verify-hashes --limit 10
```

## 출처 및 참고

- 원천 데이터: 행정안전부 자치법규정보시스템(ELIS) 공개 본문·연혁·폐지 목록·별표 첨부 (`https://www.elis.go.kr`)
- 장기 참조 시에는 움직이는 `main` 대신 고정 commit SHA 또는 태그와 `(elis_alr_no, elis_hist_no, raw_sha256)` 조합을 사용하세요.
"""


class HttpClient:
    def __init__(self, min_interval: float = 0.35, timeout: float = 20.0):
        self.min_interval = max(0.0, float(min_interval))
        self.timeout = timeout
        self._next_time = 0.0

    def get_with_headers(self, url: str) -> tuple[bytes, dict[str, str]]:
        for attempt in range(3):
            delay = self._next_time - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            self._next_time = time.monotonic() + self.min_interval
            try:
                req = Request(url, headers={"User-Agent": USER_AGENT})
                with urlopen(req, timeout=self.timeout) as resp:
                    headers = {k.lower(): v for k, v in resp.headers.items()}
                    return resp.read(), headers
            except HTTPError as err:
                retry = err.code in {408, 429, 500, 502, 503, 504}
                if not retry or attempt == 2:
                    raise RuntimeError(f"HTTP {err.code} for {url}") from None
                backoff = err.headers.get("Retry-After", "")
                if backoff.isdecimal() and int(backoff) > 30:
                    raise RuntimeError(f"HTTP {err.code}, Retry-After {backoff}s") from None
                time.sleep(max(2**attempt, int(backoff) if backoff.isdecimal() else 0))
            except (URLError, TimeoutError, HTTPException):
                if attempt == 2:
                    raise RuntimeError(f"network request failed for {url}") from None
                time.sleep(2**attempt)
        raise RuntimeError(f"retries exhausted for {url}")

    def get(self, url: str) -> bytes:
        data, _ = self.get_with_headers(url)
        return data


def _parse_popup_rows(raw: bytes) -> list[dict]:
    page = make_soup(raw)
    region = page.select_one('input[name="ctpvSggCd"]')
    if region is None or region.get("value") != "41130":
        raise ValueError("ELIS listing does not identify region 41130")
    rows = []
    for link in page.select("td.a-l a[onclick]"):
        match = POPUP_RE.search(link["onclick"])
        if not match:
            raise ValueError("unrecognized ELIS detail link")
        doc_id, version = match.groups()
        if not doc_id.startswith("41130"):
            raise ValueError("unexpected institution in ELIS list")
        cells = link.find_parent("tr").find_all("td", recursive=False)
        name = link.get_text(strip=True)
        rows.append(
            {
                "id": doc_id,
                "listed_version": version,
                "name": name,
                "department": cells[3].get_text(strip=True),
                "amendment_date": cells[4].get_text(strip=True),
                "kind": detect_kind(name),
            }
        )
    if not rows:
        raise ValueError("empty ELIS inventory")
    return rows


def _paginate(fetch_fn, page_size: int) -> list[dict]:
    rows: list[dict] = []
    expected = None
    page = 1
    while expected is None or len(rows) < expected:
        total, actual, batch = fetch_fn(page)
        if expected is None:
            expected = total
        needed = max(0, min(page_size, expected - len(rows)))
        if actual != page or total != expected or len(batch) != needed:
            raise ValueError(f"inconsistent pagination on page {page}")
        rows.extend(batch)
        page += 1
    return rows


def fetch_elis_inventory(http: HttpClient) -> tuple[list[dict], list[dict]]:
    popup_rows = _parse_popup_rows(http.get(LIST_URL))
    listed = {(r["id"], r["listed_version"]): dict(r) for r in popup_rows}

    def fetch_search_page(page_number: int) -> tuple[int, int, list[dict]]:
        url = SEARCH_URL + "?" + urlencode(
            {"ctpvCd": 41, "sggCd": 130, "pageSize": 100, "curPage": page_number}
        )
        parsed = make_soup(http.get(url))
        batch = []
        for link in parsed.select(".col-table.only-pc td.a-l a[onclick]"):
            m = SEARCH_DETAIL_RE.search(link["onclick"])
            if not m:
                raise ValueError("unrecognized ELIS search detail link")
            doc_id, version = m.groups()
            if not doc_id.startswith("41130"):
                raise ValueError("unexpected institution in ELIS search list")
            cells = link.find_parent("tr").find_all("td", recursive=False)
            tag = cells[0].select_one(".tagset")
            batch.append(
                {
                    "id": doc_id,
                    "listed_version": version,
                    "name": link.get_text(strip=True),
                    "listed_label": tag.get_text(strip=True) if tag else "",
                    "amendment_date": cells[1].get_text(strip=True),
                    "change": cells[2].get_text(strip=True),
                    "kind": cells[3].get_text(strip=True),
                    "department": cells[4].get_text(strip=True),
                    "evidence_url": url,
                }
            )
        cnt_el = parsed.select_one("#listCnt")
        cur_el = parsed.select_one("#curPage")
        if cnt_el is None or cur_el is None or not str(cnt_el.get("value", "")).strip().isdigit() or not str(cur_el.get("value", "")).strip().isdigit():
            raise RuntimeError(f"ELIS search page {page_number} missing numeric pagination fields")
        return (
            int(cnt_el["value"]),
            int(cur_el["value"]),
            batch,
        )

    search_rows = _paginate(fetch_search_page, 100)
    search_only = []
    for r in search_rows:
        key = (r["id"], r["listed_version"])
        if key in listed:
            listed[key].update(r)
        else:
            search_only.append(r)

    chosen_active: dict[str, dict] = {}
    chosen_scheduled: dict[tuple[str, str], dict] = {}
    for row in list(listed.values()) + search_only:
        if row.get("kind") not in ALL_KINDS:
            continue
        label = row.get("listed_label")
        doc_id = str(row["id"])
        if label == "예":
            chosen_scheduled[(doc_id, str(row["listed_version"]))] = {
                "id": doc_id,
                "version": str(row["listed_version"]),
                "name": row["name"],
                "kind": row["kind"],
                "amendment_date": row.get("amendment_date"),
                "change": row.get("change", ""),
                "source_url": body_url(doc_id, str(row["listed_version"])),
            }
            continue
        if label != "현":
            continue
        existing = chosen_active.get(doc_id)
        if existing is None or int(row["listed_version"]) > int(existing["listed_version"]):
            chosen_active[doc_id] = row

    active_rows = sorted(
        chosen_active.values(), key=lambda r: (str(r["id"]), int(r["listed_version"]))
    )
    scheduled_rows = sorted(
        chosen_scheduled.values(), key=lambda r: (r["id"], int(r["version"]))
    )
    if len(active_rows) < MIN_ACTIVE_ROWS_GUARD:
        raise RuntimeError(
            f"ELIS active row count too low ({len(active_rows)} < {MIN_ACTIVE_ROWS_GUARD}); aborting"
        )
    return active_rows, scheduled_rows


def fetch_elis_repealed_map(http: HttpClient) -> dict[str, dict]:
    def fetch_page(page_number: int) -> tuple[int, int, list[dict]]:
        url = REPEALED_LIST_URL + "?" + urlencode(
            {
                "ctpvCd": "41",
                "sggCd": "130",
                "nwYn": "0",
                "estrevSe": "04",
                "pageSize": "100",
                "curPage": str(page_number),
            }
        )
        parsed = make_soup(http.get(url))
        batch: list[dict] = []
        for tr in parsed.select(".col-table.only-pc tbody tr"):
            cells = tr.find_all("td", recursive=False)
            if len(cells) < 6:
                continue
            link = cells[1].select_one("a[onclick]")
            if not link:
                continue
            m = SEARCH_DETAIL_RE.search(link.get("onclick", ""))
            if not m:
                continue
            doc_id, ver = m.groups()
            if not doc_id.startswith("41130"):
                continue
            tag = cells[1].select_one(".tagset")
            label = tag.get_text(strip=True) if tag else ""
            copy = BeautifulSoup(str(link), "html.parser").select_one("a")
            if copy:
                for badge in copy.select(".tagset"):
                    badge.decompose()
                name = " ".join(copy.get_text(" ", strip=True).split())
            else:
                name = " ".join(link.get_text(" ", strip=True).split())
            batch.append(
                {
                    "id": doc_id,
                    "listed_version": ver,
                    "listed_label": label,
                    "name": name,
                    "amendment_date": cells[2].get_text(strip=True),
                    "kind": cells[3].get_text(strip=True),
                    "change": cells[4].get_text(strip=True),
                    "department": cells[5].get_text(strip=True),
                }
            )
        cnt_el = parsed.select_one("#listCnt")
        cur_el = parsed.select_one("#curPage")
        if cnt_el is None or cur_el is None or not str(cnt_el.get("value", "")).strip().isdigit() or not str(cur_el.get("value", "")).strip().isdigit():
            raise RuntimeError(f"ELIS search page {page_number} missing numeric pagination fields")
        return (
            int(cnt_el["value"]),
            int(cur_el["value"]),
            batch,
        )

    rows = _paginate(fetch_page, 100)
    out: dict[str, dict] = {}
    for row in rows:
        if row["listed_label"] not in {"폐", "한"}:
            continue
        if row["kind"] not in ALL_KINDS:
            continue
        prev = out.get(row["id"])
        if prev is None or int(row["listed_version"]) > int(prev["listed_version"]):
            out[row["id"]] = row
    return out


# ---------------------------------------------------------------------------
# Attachment Detection, Manifest & Mixed HWPX Extraction (C-02, C-03)
# ---------------------------------------------------------------------------

def _decode_zip_filename(info: zipfile.ZipInfo) -> str:
    if info.flag_bits & 0x800:
        decoded = info.filename
    else:
        try:
            decoded = info.filename.encode("cp437").decode("cp949")
        except (UnicodeEncodeError, UnicodeDecodeError):
            try:
                decoded = info.filename.encode("cp437").decode("euc-kr")
            except (UnicodeEncodeError, UnicodeDecodeError):
                decoded = info.filename
    return sanitize_segment(Path(decoded.replace("\\", "/")).name)


def _filename_from_cd(cd: str, fallback: str) -> str:
    m_ext = re.search(r"filename\*\s*=\s*UTF-8''([^;]+)", cd, re.I)
    if m_ext:
        return sanitize_segment(Path(unquote(m_ext.group(1)).replace("\\", "/")).name)
    m = re.search(r'filename\s*=\s*"?([^";]+)"?', cd, re.I)
    if not m:
        return sanitize_segment(fallback)
    raw_fn = unquote(m.group(1))
    for src, dst in (("latin1", "utf-8"), ("latin1", "cp949")):
        try:
            return sanitize_segment(Path(raw_fn.encode(src).decode(dst).replace("\\", "/")).name)
        except (UnicodeEncodeError, UnicodeDecodeError):
            continue
    return sanitize_segment(Path(raw_fn.replace("\\", "/")).name)


def detect_attachment_format(filename: str, data: bytes) -> str:
    """Detect true format from magic bytes and container structure before extension."""
    ext = Path(filename).suffix.lower()
    if data[:8] == b"\x89PNG\r\n\x1a\n" or data[:3] == b"\xff\xd8\xff" or data[:4] in {b"GIF8", b"II*\x00", b"MM\x00*"} or data[:2] == b"BM":
        return "image"
    if data[:17] == b"HWP Document File":
        return "hwp3_legacy"
    if data[:5] == b"%PDF-":
        return "pdf"
    if data[:4] == b"PK\x03\x04" and zipfile.is_zipfile(io.BytesIO(data)):
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                names = set(zf.namelist())
                if any(re.match(r"Contents/section\d+\.xml$", n) for n in names):
                    return "hwpx"
                if "mimetype" in names and zf.read("mimetype").strip() == b"application/hwp+zip":
                    return "hwpx"
                if "word/document.xml" in names:
                    return "docx"
                if "xl/workbook.xml" in names:
                    return "xlsx"
                return "zip_archive"
        except zipfile.BadZipFile:
            return "unknown_binary"
    if data[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        if ext == ".hwp":
            return "hwp5"
        if ext in {".doc", ".rtf"}:
            return "doc_ole"
        return "ole_unknown"
    if ext == ".txt":
        return "txt"
    if ext in IMAGE_EXTS:
        return "image"
    if ext in {".doc", ".docx", ".rtf"}:
        return "doc_textutil"
    if b"\x00" not in data[:1024] and data:
        for enc in ("utf-8-sig", "cp949", "euc-kr"):
            try:
                data.decode(enc)
                return "txt"
            except UnicodeDecodeError:
                continue
    return "unknown_binary"


def _cell_text_xhtml(cell: Tag) -> str:
    paras: list[str] = []
    tbl = cell.find_parent("table")
    for p in cell.find_all(["p", "li"], recursive=True):
        if p.find_parent("table") != tbl:
            continue
        t = " ".join(p.get_text("", strip=False).split())
        if t:
            paras.append(t)
    if not paras:
        t = " ".join(cell.get_text("", strip=False).split())
        if t:
            paras.append(t)
    return "<br>".join(paras).replace("|", "\\|")


def _table_to_markdown(table: Tag) -> str:
    rows_out: list[list[str]] = []
    for tr in table.find_all("tr"):
        if tr.find_parent("table") is not table:
            continue
        cells = tr.find_all(["th", "td"], recursive=False)
        if cells:
            rows_out.append([_cell_text_xhtml(c) for c in cells])
    if not rows_out:
        return ""
    width = max(len(r) for r in rows_out)
    norm = [r + [""] * (width - len(r)) for r in rows_out]
    lines = ["| " + " | ".join(norm[0]) + " |", "| " + " | ".join(["---"] * width) + " |"]
    for r in norm[1:]:
        lines.append("| " + " | ".join(r) + " |")
    return "\n".join(lines)


def _xhtml_to_markdown(xhtml_text: str) -> str:
    soup = BeautifulSoup(xhtml_text, "html.parser")
    blocks: list[str] = []

    def walk(container: Tag) -> None:
        for child in container.children:
            if isinstance(child, NavigableString):
                t = " ".join(str(child).split())
                if t:
                    blocks.append(t)
            elif isinstance(child, Tag):
                if child.name == "table":
                    md = _table_to_markdown(child)
                    if md:
                        blocks.append(md)
                elif child.name in {"p", "h1", "h2", "h3", "h4", "li"} and not child.find("table"):
                    t = " ".join(child.get_text("", strip=False).split())
                    if t:
                        blocks.append(t)
                else:
                    walk(child)

    walk(soup.body or soup)
    return "\n\n".join(blocks).strip()


def _local_tag(el: ET.Element) -> str:
    return el.tag.split("}")[-1]


def _hwpx_tbl_to_md(tbl_el: ET.Element, lossy_reasons: set[str]) -> str:
    rows_out: list[list[str]] = []
    for tr in tbl_el:
        if _local_tag(tr) != "tr":
            continue
        row: list[str] = []
        for tc in tr:
            if _local_tag(tc) != "tc":
                continue
            for sub in tc.iter():
                st = _local_tag(sub)
                if st == "cellSpan":
                    cs = sub.attrib.get("colSpan", "1")
                    rs = sub.attrib.get("rowSpan", "1")
                    if cs != "1" or rs != "1":
                        lossy_reasons.add("merged_cells")
                elif st in {"pic", "equation", "ole", "drawingObject"}:
                    lossy_reasons.add("non_text_objects")
                elif st in {"footNote", "endNote"}:
                    lossy_reasons.add("footnotes_flattened")
            paras = [
                " ".join("".join(t.text or "" for t in p.iter() if _local_tag(t) == "t").split())
                for p in tc.iter()
                if _local_tag(p) == "p"
            ]
            row.append("<br>".join(x for x in paras if x).replace("|", "\\|"))
        if row:
            rows_out.append(row)
    if not rows_out:
        return ""
    w = max(len(r) for r in rows_out)
    norm = [r + [""] * (w - len(r)) for r in rows_out]
    return "\n".join(
        [
            "| " + " | ".join(norm[0]) + " |",
            "| " + " | ".join(["---"] * w) + " |",
            *["| " + " | ".join(r) + " |" for r in norm[1:]],
        ]
    )


def _hwpx_to_markdown(data: bytes) -> tuple[str, list[str]]:
    """Order-preserving HWPX extractor handling mixed text + table paragraphs."""
    blocks: list[str] = []
    lossy_reasons: set[str] = set()

    def walk_inline(el: ET.Element, text_buf: list[str]) -> None:
        tag = _local_tag(el)
        if tag == "t":
            if el.text:
                text_buf.append(el.text)
            return
        if tag == "tbl":
            pending = " ".join("".join(text_buf).split())
            text_buf.clear()
            if pending:
                blocks.append(pending)
            md_tbl = _hwpx_tbl_to_md(el, lossy_reasons)
            if md_tbl:
                blocks.append(md_tbl)
            return
        if tag in {"pic", "equation", "ole", "drawingObject"}:
            lossy_reasons.add("non_text_objects")
            return
        if tag in {"footNote", "endNote"}:
            lossy_reasons.add("footnotes_flattened")
            note_text = " ".join("".join(t.text or "" for t in el.iter() if _local_tag(t) == "t").split())
            if note_text:
                text_buf.append(f" [주: {note_text}] ")
            return
        for child in el:
            walk_inline(child, text_buf)

    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        sections = sorted(n for n in zf.namelist() if re.match(r"Contents/section\d+\.xml$", n))
        for sec in sections:
            root = ET.fromstring(zf.read(sec))
            for top_el in root:
                if _local_tag(top_el) == "p":
                    buf: list[str] = []
                    walk_inline(top_el, buf)
                    tail = " ".join("".join(buf).split())
                    if tail:
                        blocks.append(tail)
                elif _local_tag(top_el) == "tbl":
                    md_tbl = _hwpx_tbl_to_md(top_el, lossy_reasons)
                    if md_tbl:
                        blocks.append(md_tbl)
    return "\n\n".join(blocks).strip(), sorted(lossy_reasons)


def extract_attachment_markdown(filename: str, data: bytes) -> tuple[str, str, str]:
    """Signature-first extractor returning (extractor, status, markdown_body)."""
    if len(data) > MAX_ATTACHMENT_BYTES:
        return "oversized", "skipped", f"> 파일 크기({len(data):,} bytes)가 50MB 제한을 초과했습니다."
    fmt = detect_attachment_format(filename, data)
    if fmt == "image":
        return "image", "binary_only", f"> 이미지 첨부파일입니다. 원본 파일(`{filename}`)을 참조하세요."
    if fmt == "hwpx":
        try:
            text, lossy = _hwpx_to_markdown(data)
            if not text:
                return "hwpx", "empty", ""
            if lossy:
                note = f"> 부분 추출({', '.join(lossy)}). 원본 파일(`{filename}`)과 대조하세요."
                return "hwpx", "partial", f"{note}\n\n{text}"
            return "hwpx", "ok", text
        except Exception as exc:
            return "hwpx", "failed", f"> HWPX 추출 실패: {exc}"
    if fmt == "hwp3_legacy":
        return (
            "hwp3_legacy",
            "unsupported_legacy_hwp3",
            f"> 구형 HWP 3.0 포맷으로 자동 텍스트 추출이 지원되지 않습니다. 원본 파일(`{filename}`)을 참조하세요.",
        )
    if fmt == "zip_archive":
        return "zip_archive", "unsupported_archive", f"> 일반 ZIP 아카이브입니다(HWPX 아님). 원본 파일(`{filename}`)을 참조하세요."
    if fmt == "xlsx":
        return "xlsx", "unsupported_spreadsheet", f"> XLSX 스프레드시트입니다. 원본 파일(`{filename}`)을 참조하세요."
    if fmt == "txt":
        for enc in ("utf-8-sig", "cp949", "euc-kr"):
            try:
                text = data.decode(enc).replace("\r\n", "\n").replace("\r", "\n").strip()
                return "txt", ("ok" if text else "empty"), text
            except UnicodeDecodeError:
                continue
        text = data.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n").strip()
        return "txt", ("ok" if text else "empty"), text
    if fmt == "hwp5":
        hwp5html = shutil.which("hwp5html") or ("/opt/homebrew/bin/hwp5html" if Path("/opt/homebrew/bin/hwp5html").exists() else None)
        hwp5txt = shutil.which("hwp5txt") or ("/opt/homebrew/bin/hwp5txt" if Path("/opt/homebrew/bin/hwp5txt").exists() else None)
        if not hwp5html and not hwp5txt:
            return "hwp", "extractor_unavailable", f"> HWP 추출기가 없어 원본 파일(`{filename}`)만 보존했습니다."
        with tempfile.TemporaryDirectory() as td:
            in_p = Path(td) / "in.hwp"
            out_dir = Path(td) / "out"
            in_p.write_bytes(data)
            if hwp5html:
                try:
                    proc = subprocess.run([hwp5html, "--output", str(out_dir), str(in_p)], capture_output=True, text=True, timeout=25, check=False)
                    xp = out_dir / "index.xhtml"
                    if proc.returncode == 0 and xp.is_file():
                        text = _xhtml_to_markdown(xp.read_text(encoding="utf-8", errors="replace"))
                        if text:
                            return "hwp5html", "ok", text
                except Exception:
                    pass
            if hwp5txt:
                try:
                    proc = subprocess.run([hwp5txt, str(in_p)], capture_output=True, text=True, timeout=15, check=False)
                    text = (proc.stdout or "").replace("\r\n", "\n").strip()
                    if proc.returncode == 0 and text:
                        return "hwp5txt", "ok", text
                except Exception:
                    pass
        return "hwp", "failed", f"> HWP 텍스트 추출 실패. 원본 파일(`{filename}`)을 참조하세요."
    if fmt == "pdf":
        pdftotext = shutil.which("pdftotext") or ("/opt/homebrew/bin/pdftotext" if Path("/opt/homebrew/bin/pdftotext").exists() else None)
        if not pdftotext:
            return "pdf", "extractor_unavailable", f"> PDF 추출기가 없어 원본 파일(`{filename}`)만 보존했습니다."
        with tempfile.TemporaryDirectory() as td:
            in_p = Path(td) / "in.pdf"
            in_p.write_bytes(data)
            for args in ([pdftotext, "-layout", str(in_p), "-"], [pdftotext, str(in_p), "-"]):
                try:
                    proc = subprocess.run(args, capture_output=True, text=True, timeout=20, check=False)
                    text = (proc.stdout or "").replace("\r\n", "\n").strip()
                    if proc.returncode == 0 and text:
                        return "pdftotext", "ok", text
                except Exception:
                    continue
        return "pdf", "empty_or_scanned", f"> 스캔/이미지 PDF이거나 텍스트 추출에 실패했습니다. 원본 파일(`{filename}`)을 참조하세요."
    if fmt in {"docx", "doc_ole", "doc_textutil"}:
        textutil = shutil.which("textutil")
        if textutil:
            ext = Path(filename).suffix.lower() or (".docx" if fmt == "docx" else ".doc")
            with tempfile.TemporaryDirectory() as td:
                in_p = Path(td) / f"in{ext}"
                in_p.write_bytes(data)
                proc = subprocess.run([textutil, "-convert", "txt", "-stdout", str(in_p)], capture_output=True, text=True, timeout=20, check=False)
                text = (proc.stdout or "").replace("\r\n", "\n").strip()
                if proc.returncode == 0 and text:
                    return "textutil", "ok", text
        return fmt, "extractor_unavailable", f"> 문서 추출기가 없어 원본 파일(`{filename}`)만 보존했습니다."
    if fmt == "ole_unknown":
        return "ole_unknown", "unsupported_ole", f"> 미지원 OLE 바이너리 포맷입니다. 원본 파일(`{filename}`)을 참조하세요."
    return "unknown_binary", "hold_unknown_format", f"> 알 수 없는 바이너리 포맷입니다(보류). 원본 파일(`{filename}`)을 참조하세요."


def fetch_attachment_zip(
    http: HttpClient,
    doc_id: str,
    ver: str,
    raw_html: bytes | None = None,
) -> bytes | None:
    """Download attachment ZIP (or reconstruct via attListDown preserving headers)."""
    url = ATT_ZIP_URL + "?" + urlencode({"alrNo": doc_id, "histNo": ver})
    try:
        data = http.get(url)
        if data[:2] == b"PK" and zipfile.is_zipfile(io.BytesIO(data)):
            return data
    except Exception:
        pass
    if raw_html is None:
        return None
    soup = make_soup(raw_html)
    calls = []
    for a in soup.select("a[id^=attList]"):
        m = ATT_CALL_RE.search(a.get("href", ""))
        if m:
            calls.append((m.groups(), " ".join(a.get_text(" ", strip=True).split())))
    if not calls:
        return None
    try:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for (a_id, a_ver, a_sn), label in calls:
                one_url = ATT_ONE_URL + "?" + urlencode({"alrNo": a_id, "histNo": a_ver, "attlistSn": a_sn})
                raw_one, headers = http.get_with_headers(one_url)
                fname = _filename_from_cd(headers.get("content-disposition", ""), label)
                zf.writestr(fname, raw_one)
        return buf.getvalue()
    except Exception:
        return None


def _stage_doc_attachments(
    stage_att_dir: Path,
    repo_rel_att_dir: str,
    doc: dict,
    zip_bytes: bytes,
) -> tuple[list[dict], dict]:
    """Extract and verify all attachments inside a staging directory (N-01, N-02)."""
    extracted = extract_zip_entries_safe(zip_bytes)
    stage_att_dir.mkdir(parents=True, exist_ok=True)
    files_meta: list[dict] = []
    for item in extracted["entries"]:
        fname = item["filename"]
        md_name = item["md_filename"]
        raw_bytes = item["data"]
        extractor, status, body_text = extract_attachment_markdown(fname, raw_bytes)
        orig_path = stage_att_dir / fname
        md_path = stage_att_dir / md_name
        if len(raw_bytes) <= MAX_ATTACHMENT_BYTES:
            orig_path.write_bytes(raw_bytes)
            written_orig = orig_path.read_bytes()
            if len(written_orig) != len(raw_bytes) or digest(written_orig) != item["sha256"]:
                raise RuntimeError(f"staged original attachment verification failed: {fname}")
        fm = "\n".join([
            "---",
            f"원본파일: {format_yaml_value(fname)}",
            f"원본_sha256: {format_yaml_value(item['sha256'])}",
            f"파일크기: {len(raw_bytes)}",
            f"추출방식: {format_yaml_value(extractor)}",
            f"추출상태: {format_yaml_value(status)}",
            f"원문_자치법규: {format_yaml_value(doc['name'])}",
            f"elis_alr_no: {format_yaml_value(doc['id'])}",
            f"elis_hist_no: {format_yaml_value(doc['version'])}",
            "---",
        ])
        md_bytes = f"{fm}\n\n# {Path(fname).stem}\n\n{body_text.strip()}\n".encode("utf-8")
        md_path.write_bytes(md_bytes)
        md_sha = digest(md_bytes)
        if digest(md_path.read_bytes()) != md_sha:
            raise RuntimeError(f"staged markdown attachment verification failed: {md_name}")
        meta_entry: dict = {
            "filename": fname,
            "entry_id": item["entry_id"],
            "zip_original_name": item["zip_original_name"],
            "original_path": f"{repo_rel_att_dir}/{fname}" if len(raw_bytes) <= MAX_ATTACHMENT_BYTES else None,
            "markdown_path": f"{repo_rel_att_dir}/{md_name}",
            "markdown_sha256": md_sha,
            "size": len(raw_bytes),
            "sha256": item["sha256"],
            "detected_format": detect_attachment_format(fname, raw_bytes),
            "extractor": extractor,
            "status": status,
            "source_alr_no": str(doc["id"]),
            "source_hist_no": str(doc["version"]),
            "source_raw_sha256": doc["sha256"],
        }
        if item["name_collision_resolved"]:
            meta_entry["name_collision_resolved"] = True
            meta_entry["collision_reasons"] = item["collision_reasons"]
        files_meta.append(meta_entry)
    return files_meta, extracted


def _sync_doc_attachments(
    repo_dir: Path,
    git_bin: str,
    doc: dict,
    zip_bytes: bytes | None,
) -> list[dict]:
    """Atomically replace a document's ``별표/`` directory only after full staging."""
    doc_dir = (repo_dir / doc["path"]).parent
    att_dir = doc_dir / "별표"
    att_rel = att_dir.relative_to(repo_dir).as_posix()
    if not zip_bytes:
        if att_dir.exists():
            subprocess.run([git_bin, "rm", "-rf", "--quiet", "--ignore-unmatch", "--", att_rel], cwd=repo_dir, check=True)
            shutil.rmtree(att_dir, ignore_errors=True)
        return []
    with tempfile.TemporaryDirectory() as td:
        stage_dir = Path(td) / "별표"
        files_meta, _ = _stage_doc_attachments(stage_dir, att_rel, doc, zip_bytes)
        if att_dir.exists():
            subprocess.run([git_bin, "rm", "-rf", "--quiet", "--ignore-unmatch", "--", att_rel], cwd=repo_dir, check=True)
            shutil.rmtree(att_dir, ignore_errors=True)
        shutil.copytree(stage_dir, att_dir, dirs_exist_ok=True)
    _verify_written_attachments(repo_dir, files_meta)
    run_git(git_bin, ["add", "--", att_rel], cwd=repo_dir)
    return files_meta


def _verify_written_attachments(repo_dir: Path, files_meta: list[dict]) -> None:
    for f in files_meta:
        op = f.get("original_path")
        if op:
            p = repo_dir / op
            if not p.is_file():
                raise RuntimeError(f"written original attachment missing: {op}")
            raw = p.read_bytes()
            if len(raw) != int(f["size"]) or digest(raw) != f["sha256"]:
                raise RuntimeError(f"written original attachment hash mismatch: {op}")
        mp = f.get("markdown_path")
        if mp:
            p = repo_dir / mp
            if not p.is_file():
                raise RuntimeError(f"written extracted attachment missing: {mp}")


def _has_operative_section(sections: list[str]) -> bool:
    return any(OPERATIVE_SECTION_RE.match(s) for s in sections)


def detect_partial_commencement_reasons(doc: dict) -> list[str]:
    """Identify article-specific or proviso partial commencement clauses (N-04)."""
    reasons: list[str] = []
    vt = doc.get("version_text", "") or ""
    if PARTIAL_COMMENCEMENT_RE.search(vt):
        reasons.append("version_text_explicit_partial")
    if PARTIAL_PROVISO_RE.search(vt):
        reasons.append("version_text_proviso_commencement")

    sections = doc.get("sections", []) or []
    buc_sections = [s for s in sections if s.startswith("## 부칙")]
    target_bucs: list[str] = []
    if buc_sections:
        target_bucs.append(buc_sections[-1])
        cur_num = str(doc.get("number") or "").strip()
        cur_prom = str(doc.get("promulgated") or "").strip()
        for s in buc_sections[:-1]:
            head = s.splitlines()[0]
            if (cur_num and f"제{cur_num}호" in head) or (cur_prom and cur_prom.replace("-", ".") in head):
                target_bucs.append(s)

    for s in target_bucs:
        if PARTIAL_COMMENCEMENT_RE.search(s):
            reasons.append("explicit_partial_commencement")
        if PARTIAL_PROVISO_RE.search(s):
            reasons.append("proviso_separate_commencement")
        stripped = LEADING_COMMENCEMENT_HEAD_RE.sub("", s)
        if PARTIAL_PROVISION_SPECIFIC_RE.search(stripped):
            reasons.append("provision_specific_commencement")
        sentences = [m.group(0).strip() for m in COMMENCEMENT_SENTENCE_RE.finditer(s)]
        if len(sentences) >= 2:
            date_exprs = {
                re.sub(r"\s+", "", dm.group(0))
                for sent in sentences
                for dm in COMMENCEMENT_DATE_EXPR_RE.finditer(sent)
            }
            if len(date_exprs) >= 2:
                reasons.append("multiple_distinct_commencement_dates")
    return sorted(set(reasons))


def _has_partial_commencement(doc: dict) -> bool:
    return bool(detect_partial_commencement_reasons(doc))


def evaluate_version_eligibility(
    parsed: dict,
    meta: dict | None,
    as_of: str,
) -> tuple[str, str | None]:
    """Unified version eligibility gate shared by new, newer, earlier, and same-histNo paths (N-03)."""
    eff = parsed["effective"] if "effective" in parsed else (meta.get("effective") if meta else None)
    prom = parsed["promulgated"] if "promulgated" in parsed else (meta.get("promulgated") if meta else None)
    if not (_is_valid_iso(eff) and _is_valid_iso(prom)):
        return "hold", "missing_effective_or_promulgated"
    if (meta and meta.get("repealed")) or parsed.get("status") == "폐지":
        return "hold", "active_list_conflicts_with_repealed_body"
    if eff > as_of or prom > as_of:
        return "future", "effective_or_promulgated_in_future"
    if _has_partial_commencement(parsed):
        return "hold", "partial_commencement_ambiguous"
    return "active", None


def _has_repeal_evidence(rep_doc: dict, rep_meta: dict) -> bool:
    if rep_meta.get("repealed"):
        return True
    joined = "\n".join(rep_doc.get("sections", []))
    return bool(REPEAL_EVIDENCE_RE.search(joined))


SCHEDULED_VERIFIED_REQUIRED_KEYS = (
    "legal_effect_confirmed",
    "note",
    "number",
    "observed_at",
    "promulgated",
    "raw_sha256",
    "scheduled_effective",
    "scheduled_kind",
    "version_text",
)
SCHEDULED_EVIDENCE_KEYS = frozenset(SCHEDULED_VERIFIED_REQUIRED_KEYS) | {"evidence_status"}
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


def _is_valid_iso_datetime(text: object) -> bool:
    if not isinstance(text, str) or not text:
        return False
    try:
        dt = datetime.fromisoformat(text)
        return dt.tzinfo is not None or "T" in text
    except ValueError:
        return False


def _is_complete_verified_evidence(rec: dict, as_of: str = "") -> bool:
    for k in SCHEDULED_VERIFIED_REQUIRED_KEYS:
        if k not in rec or rec[k] is None or rec[k] == "":
            return False
    if rec.get("legal_effect_confirmed") is not False:
        return False
    if not isinstance(rec.get("raw_sha256"), str) or not _HEX64_RE.match(rec["raw_sha256"]):
        return False
    if not _is_valid_iso_datetime(rec.get("observed_at")):
        return False
    if not _is_valid_iso(rec.get("promulgated")) or not _is_valid_iso(rec.get("scheduled_effective")):
        return False
    if _is_valid_iso(as_of) and rec["scheduled_effective"] <= as_of:
        return False
    if rec.get("amendment_date") and rec["amendment_date"] != rec["promulgated"]:
        return False
    return True


def _is_existing_verified_scheduled(rec: dict) -> bool:
    return (
        rec.get("evidence_status") == "verified_source_html"
        or bool(rec.get("raw_sha256"))
    )


def _listing_conflicts(existing: dict, incoming: dict) -> list[str]:
    conflicts: list[str] = []
    for key in ("name", "kind", "change", "source_url"):
        inc_v = incoming.get(key)
        exp_v = existing.get(key)
        if inc_v not in (None, "") and exp_v not in (None, "") and str(inc_v) != str(exp_v):
            conflicts.append(key)
    inc_amd = incoming.get("amendment_date")
    exp_amd = existing.get("amendment_date") or existing.get("promulgated")
    if inc_amd not in (None, "") and exp_amd not in (None, "") and str(inc_amd) != str(exp_amd):
        conflicts.append("amendment_date")
    for key in ("raw_sha256", "scheduled_effective", "promulgated", "number", "scheduled_kind", "version_text"):
        inc_v = incoming.get(key)
        exp_v = existing.get(key)
        if inc_v not in (None, "") and exp_v not in (None, "") and str(inc_v) != str(exp_v):
            conflicts.append(key)
    if incoming.get("legal_effect_confirmed") is True:
        conflicts.append("legal_effect_confirmed")
    return sorted(set(conflicts))


def reconcile_scheduled_versions(
    existing_scheduled: list[dict],
    incoming_rows: list[dict] | None,
    *,
    promoted_keys: set[tuple[str, str]] | None = None,
    as_of: str = "",
) -> tuple[list[dict], list[dict]]:
    """Reconcile ELIS scheduled listing rows against existing verified evidence (F-03).

    - Bare listing re-observations NEVER strip existing verified evidence fields
      and NEVER fabricate/update ``observed_at``.
    - Conflicts between incoming listing/evidence and existing verified records
      emit a HOLD and preserve the existing verified record verbatim.
    - Existing scheduled versions disappearing from listings without confirmed
      promotion/repeal emit a HOLD and remain preserved.
    - New scheduled versions never inherit evidence from another histNo of the same ID.
    """
    if incoming_rows is None:
        return list(existing_scheduled), []

    promoted = promoted_keys or set()
    existing_map: dict[tuple[str, str], dict] = {
        (str(e["id"]), str(e["version"])): dict(e) for e in existing_scheduled
    }
    incoming_map: dict[tuple[str, str], dict] = {
        (str(r["id"]), str(r["version"])): dict(r) for r in incoming_rows
    }

    reconciled: dict[tuple[str, str], dict] = {}
    holds: list[dict] = []

    for key, inc in sorted(incoming_map.items(), key=lambda kv: (kv[0][0], int(kv[0][1]))):
        doc_id, ver = key
        ex = existing_map.get(key)
        inc_has_ev_keys = any(
            k in inc and k != "evidence_status" and k != "legal_effect_confirmed"
            for k in SCHEDULED_EVIDENCE_KEYS
        )
        if ex is not None:
            ex_verified = _is_existing_verified_scheduled(ex)
            conflicts = _listing_conflicts(ex, inc)
            if ex_verified:
                if conflicts:
                    holds.append({
                        "id": doc_id,
                        "version": ver,
                        "name": ex.get("name", ""),
                        "reason": "scheduled_evidence_conflict",
                        "conflicts": conflicts,
                    })
                    preserved = dict(ex)
                    preserved.setdefault("evidence_status", "verified_source_html")
                    reconciled[key] = preserved
                elif inc_has_ev_keys and not _is_complete_verified_evidence(inc, as_of=as_of):
                    holds.append({
                        "id": doc_id,
                        "version": ver,
                        "name": ex.get("name", ""),
                        "reason": "scheduled_evidence_incomplete_or_invalid",
                    })
                    preserved = dict(ex)
                    preserved.setdefault("evidence_status", "verified_source_html")
                    reconciled[key] = preserved
                else:
                    # Preserve verified observation verbatim (no false observed_at refresh).
                    preserved = dict(ex)
                    preserved.setdefault("evidence_status", "verified_source_html")
                    reconciled[key] = preserved
            else:
                if inc_has_ev_keys:
                    if _is_complete_verified_evidence(inc, as_of=as_of):
                        upgraded = dict(inc)
                        upgraded["evidence_status"] = "verified_source_html"
                        upgraded["legal_effect_confirmed"] = False
                        reconciled[key] = upgraded
                    else:
                        holds.append({
                            "id": doc_id,
                            "version": ver,
                            "name": ex.get("name", ""),
                            "reason": "scheduled_evidence_incomplete_or_invalid",
                        })
                        reconciled[key] = dict(ex)
                else:
                    updated = {
                        "id": doc_id,
                        "version": ver,
                        "name": inc.get("name", ex.get("name", "")),
                        "kind": inc.get("kind", ex.get("kind", "")),
                        "amendment_date": inc.get("amendment_date", ex.get("amendment_date")),
                        "change": inc.get("change", ex.get("change", "")),
                        "source_url": inc.get("source_url", ex.get("source_url") or body_url(doc_id, ver)),
                        "evidence_status": "listing_only_unverified",
                        "legal_effect_confirmed": False,
                        "note": ex.get("note") or "ELIS listing observed only; raw HTML evidence not yet verified.",
                    }
                    reconciled[key] = updated
        else:
            # New (id, histNo): never copy evidence from another version.
            if inc_has_ev_keys and _is_complete_verified_evidence(inc, as_of=as_of):
                new_rec = dict(inc)
                new_rec["evidence_status"] = "verified_source_html"
                new_rec["legal_effect_confirmed"] = False
                reconciled[key] = new_rec
            else:
                if inc_has_ev_keys or inc.get("legal_effect_confirmed") is True:
                    holds.append({
                        "id": doc_id,
                        "version": ver,
                        "name": inc.get("name", ""),
                        "reason": "scheduled_evidence_incomplete_or_invalid",
                    })
                reconciled[key] = {
                    "id": doc_id,
                    "version": ver,
                    "name": inc.get("name", ""),
                    "kind": inc.get("kind", ""),
                    "amendment_date": inc.get("amendment_date"),
                    "change": inc.get("change", ""),
                    "source_url": inc.get("source_url") or body_url(doc_id, ver),
                    "evidence_status": "listing_only_unverified",
                    "legal_effect_confirmed": False,
                    "note": "ELIS listing observed only; raw HTML evidence not yet verified.",
                }

    # Preserve existing entries that disappeared from listing without confirmed promotion/repeal.
    for key, ex in sorted(existing_map.items(), key=lambda kv: (kv[0][0], int(kv[0][1]))):
        if key in incoming_map:
            continue
        if key in promoted:
            continue
        doc_id, ver = key
        holds.append({
            "id": doc_id,
            "version": ver,
            "name": ex.get("name", ""),
            "reason": "scheduled_version_disappeared_unverified",
        })
        preserved = dict(ex)
        if _is_existing_verified_scheduled(preserved):
            preserved.setdefault("evidence_status", "verified_source_html")
        else:
            preserved.setdefault("evidence_status", "listing_only_unverified")
            preserved.setdefault("legal_effect_confirmed", False)
        reconciled[key] = preserved

    # G-02: Any unpromoted scheduled record whose scheduled_effective <= as_of
    # must preserve all original evidence verbatim and emit an explicit HOLD.
    if _is_valid_iso(as_of):
        for key, rec in sorted(reconciled.items(), key=lambda kv: (kv[0][0], int(kv[0][1]))):
            sched_eff = rec.get("scheduled_effective")
            if _is_valid_iso(sched_eff) and sched_eff <= as_of:
                holds.append({
                    "id": str(rec["id"]),
                    "version": str(rec["version"]),
                    "name": rec.get("name", ""),
                    "reason": "scheduled_effective_due_unconfirmed",
                    "scheduled_effective": sched_eff,
                    "as_of": as_of,
                    "raw_sha256": rec.get("raw_sha256"),
                    "observed_at": rec.get("observed_at"),
                })

    ordered = sorted(reconciled.values(), key=lambda x: (str(x["id"]), int(x["version"])))
    return ordered, holds


def _fetch_doc_version(http: HttpClient, doc_id: str, version: str) -> tuple[bytes, dict]:
    url = body_url(doc_id, version)
    raw = http.get(url)
    info = {
        "url": url,
        "sha256": digest(raw),
        "retrieved_at": now_kst_iso(),
    }
    return raw, info


def plan_sync_changes(
    index_data: dict,
    active_rows: list[dict],
    as_of: str,
    http: HttpClient | None,
    *,
    scheduled_rows: list[dict] | None = None,
    verify_hashes: bool = False,
    repealed_map: dict[str, dict] | None = None,
    limit: int | None = None,
    repo_dir: Path | None = None,
) -> dict:
    """Compare ELIS active rows against index.json with strict HOLD safety gates."""
    docs_by_id = {str(d["id"]): d for d in index_data.get("documents", [])}
    active_ids = {str(r["id"]) for r in active_rows}

    new_docs: list[dict] = []
    new_versions: list[dict] = []
    corrections: list[dict] = []
    holds: list[dict] = []
    zip_metadata_only: list[dict] = []
    unchanged = 0
    already_seen_cache: dict[tuple[str, str], tuple[bytes, dict]] = {}

    def get_version(doc_id: str, ver: str) -> tuple[bytes, dict]:
        key = (doc_id, ver)
        if key not in already_seen_cache:
            already_seen_cache[key] = _fetch_doc_version(http, doc_id, ver)
        return already_seen_cache[key]

    rows_to_check = active_rows[:limit] if (verify_hashes and limit is not None) else active_rows

    for row in rows_to_check:
        doc_id = str(row["id"])
        listed_ver = str(row["listed_version"])
        existing = docs_by_id.get(doc_id)

        # Guard historical as_of against existing future records.
        if existing is not None and _is_valid_iso(existing.get("effective")) and existing["effective"] > as_of:
            holds.append({
                "id": doc_id,
                "version": existing["version"],
                "name": existing["name"],
                "reason": "existing_effective_in_future_for_as_of",
                "effective": existing["effective"],
                "as_of": as_of,
            })
            continue

        if existing is not None and int(listed_ver) <= int(existing["version"]):
            if not verify_hashes:
                unchanged += 1
                continue
            cur_ver = str(existing["version"])
            try:
                raw, info = get_version(doc_id, cur_ver)
                _t_cur, meta_cur, _b_cur, _h_cur = extract_details(raw, doc_id)
                parsed = parse_elis_document(raw, row, info, cur_ver, as_of, is_current=True)
            except Exception as exc:
                holds.append({
                    "id": doc_id,
                    "version": cur_ver,
                    "name": existing["name"],
                    "reason": "html_fetch_or_parse_failed",
                    "error": str(exc),
                })
                continue

            # N-03: Unified eligibility gate BEFORE comparing hashes or promoting correction.
            v_status, v_reason = evaluate_version_eligibility(parsed, meta_cur, as_of)
            if v_status != "active":
                holds.append({
                    "id": doc_id,
                    "version": cur_ver,
                    "name": parsed.get("name") or existing["name"],
                    "reason": v_reason or "version_not_eligible",
                    "effective": parsed.get("effective"),
                    "promulgated": parsed.get("promulgated"),
                })
                continue

            # N-06: Compare substantive content hash (immune to global as_of & CSRF tokens).
            new_sub_sha = compute_substantive_content_hash(parsed)
            prev_sub_sha = existing.get("substantive_sha256")
            if prev_sub_sha:
                html_changed = new_sub_sha != prev_sub_sha
            elif repo_dir is not None and (Path(repo_dir) / existing["path"]).is_file():
                prev_disk_md = (Path(repo_dir) / existing["path"]).read_text(encoding="utf-8")
                html_changed = new_sub_sha != compute_substantive_hash_from_markdown(prev_disk_md)
            else:
                doc_as_of = existing.get("doc_as_of") or existing.get("as_of") or index_data.get("as_of", as_of)
                rendered_same_meta = render_markdown(
                    {
                        **parsed,
                        "as_of": doc_as_of,
                        "sha256": existing.get("sha256"),
                        "history_count": existing.get("history_count", parsed["history_count"]),
                    }
                ).encode("utf-8")
                prev_md_sha = existing.get("markdown_sha256")
                if prev_md_sha:
                    html_changed = digest(rendered_same_meta) != prev_md_sha
                else:
                    html_changed = info["sha256"] != existing.get("sha256")
            has_att_section = "## 별표·서식" in render_markdown(parsed)
            zip_bytes: bytes | None = None
            att_changed = False
            att_fetch_state = "no_attachment"

            if has_att_section:
                zip_bytes = fetch_attachment_zip(http, doc_id, cur_ver, raw)
                if zip_bytes is None:
                    holds.append({
                        "id": doc_id,
                        "version": cur_ver,
                        "name": existing["name"],
                        "reason": "attachment_fetch_failed",
                    })
                    continue
                att_fetch_state = "available"
                try:
                    new_manifest_sha, _ = inspect_zip_manifest(zip_bytes)
                except Exception as exc:
                    holds.append({
                        "id": doc_id,
                        "version": cur_ver,
                        "name": existing["name"],
                        "reason": "attachment_zip_invalid",
                        "error": str(exc),
                    })
                    continue
                prev_manifest_sha = existing.get("attachment_manifest_sha256") or compute_attachment_manifest(
                    existing.get("attachments", [])
                )
                prev_zip_sha = existing.get("attachments_zip_sha256")
                if new_manifest_sha != prev_manifest_sha:
                    att_changed = True
                elif prev_zip_sha and digest(zip_bytes) != prev_zip_sha:
                    zip_metadata_only.append({
                        "id": doc_id,
                        "version": cur_ver,
                        "name": existing["name"],
                        "old_zip_sha256": prev_zip_sha,
                        "new_zip_sha256": digest(zip_bytes),
                        "manifest_sha256": new_manifest_sha,
                    })
            elif existing.get("attachments"):
                att_changed = True

            if not html_changed and not att_changed:
                unchanged += 1
                continue
            parsed["_raw_html"] = raw
            parsed["_zip_bytes"] = zip_bytes
            parsed["_attachment_fetch_state"] = att_fetch_state
            parsed["_is_correction"] = True
            parsed["_revision_kind"] = (
                "content_correction" if html_changed else "attachment_correction"
            )
            corrections.append(parsed)
            continue

        # New document or newer listed version
        try:
            raw, info = get_version(doc_id, listed_ver)
            _title, meta, _body, history = extract_details(raw, doc_id)
        except Exception as exc:
            holds.append({
                "id": doc_id,
                "version": listed_ver,
                "name": row.get("name", ""),
                "reason": "html_fetch_or_parse_failed",
                "error": str(exc),
            })
            continue

        elig = eligible_version(meta, as_of)
        resolved_ver = listed_ver
        if elig == "future":
            earlier = earlier_version(history, listed_ver, as_of)
            if not earlier:
                holds.append({
                    "id": doc_id,
                    "version": listed_ver,
                    "name": row.get("name", ""),
                    "reason": "future_without_valid_earlier",
                    "effective": meta.get("effective"),
                    "promulgated": meta.get("promulgated"),
                })
                continue
            try:
                raw, info = get_version(doc_id, earlier)
                _title, meta, _body, history = extract_details(raw, doc_id)
            except Exception as exc:
                holds.append({
                    "id": doc_id,
                    "version": earlier,
                    "name": row.get("name", ""),
                    "reason": "earlier_fetch_or_parse_failed",
                    "error": str(exc),
                })
                continue
            if eligible_version(meta, as_of) != "active":
                holds.append({
                    "id": doc_id,
                    "version": earlier,
                    "name": row.get("name", ""),
                    "reason": "earlier_version_not_active",
                    "effective": meta.get("effective"),
                })
                continue
            resolved_ver = earlier
        elif elig == "version_unknown":
            holds.append({
                "id": doc_id,
                "version": listed_ver,
                "name": row.get("name", ""),
                "reason": "missing_effective_or_promulgated",
                "effective": meta.get("effective"),
                "promulgated": meta.get("promulgated"),
            })
            continue
        elif elig == "repealed":
            holds.append({
                "id": doc_id,
                "version": listed_ver,
                "name": row.get("name", ""),
                "reason": "active_list_conflicts_with_repealed_body",
            })
            continue

        if existing is not None and int(resolved_ver) <= int(existing["version"]):
            unchanged += 1
            continue

        # Parse resolved version & run unified N-03 eligibility gate
        resolved_parsed = parse_elis_document(
            raw, row, info, resolved_ver, as_of, is_current=True
        )
        rv_status, rv_reason = evaluate_version_eligibility(resolved_parsed, meta, as_of)
        if rv_status != "active":
            holds.append({
                "id": doc_id,
                "version": resolved_ver,
                "name": resolved_parsed["name"],
                "reason": rv_reason or "version_not_eligible",
                "effective": resolved_parsed.get("effective"),
                "promulgated": resolved_parsed.get("promulgated"),
            })
            continue

        # Check attachment availability for resolved version BEFORE committing
        has_att = "## 별표·서식" in render_markdown(resolved_parsed)
        zip_bytes_cur: bytes | None = None
        att_state_cur = "no_attachment"
        if has_att:
            zip_bytes_cur = fetch_attachment_zip(http, doc_id, resolved_ver, raw)
            if zip_bytes_cur is None:
                holds.append({
                    "id": doc_id,
                    "version": resolved_ver,
                    "name": resolved_parsed["name"],
                    "reason": "attachment_fetch_failed",
                })
                continue
            att_state_cur = "available"

        min_existing = int(existing["version"]) if existing is not None else -1
        existing_vers = {
            str(v["version"]) for v in (existing.get("versions", []) if existing else [])
        }
        to_add: set[str] = {resolved_ver}
        for ver, hmeta in history.items():
            ver_num = int(ver)
            if ver_num <= min_existing or ver_num > int(resolved_ver):
                continue
            if hmeta.get("promulgated") and hmeta["promulgated"] > as_of:
                continue
            if str(ver) not in existing_vers:
                to_add.add(str(ver))

        for ver in sorted(to_add, key=int):
            if ver == resolved_ver:
                parsed = resolved_parsed
                parsed["_raw_html"] = raw
                parsed["_zip_bytes"] = zip_bytes_cur
                parsed["_attachment_fetch_state"] = att_state_cur
            else:
                v_raw, v_info = get_version(doc_id, ver)
                parsed = parse_elis_document(
                    v_raw, row, v_info, ver, as_of, is_current=False
                )
                parsed["_raw_html"] = v_raw
                parsed["_zip_bytes"] = None
                parsed["_attachment_fetch_state"] = "no_attachment"
            parsed["_revision_kind"] = "enactment_or_amendment"
            new_versions.append(parsed)
            if existing is None and ver == resolved_ver:
                new_docs.append(parsed)

    # Verify missing IDs against ELIS repealed list AND actual repeal body/dates
    missing_ids = (
        []
        if (verify_hashes and limit is not None)
        else [doc_id for doc_id in sorted(docs_by_id) if doc_id not in active_ids]
    )
    confirmed_repeals: list[dict] = []
    unverified_missing: list[dict] = []
    if missing_ids:
        rep_map = (
            repealed_map
            if repealed_map is not None
            else fetch_elis_repealed_map(http)
        )
        for doc_id in missing_ids:
            existing = docs_by_id[doc_id]
            rep_row = rep_map.get(doc_id)
            if rep_row is None:
                unverified_missing.append(
                    {
                        "id": doc_id,
                        "name": existing["name"],
                        "official_kind": existing["official_kind"],
                        "path": existing["path"],
                        "reason": "ELIS 폐지 목록 미확인 (자동 폐지 보류)",
                    }
                )
                continue
            if rep_row.get("listed_label") not in {"폐", "한"}:
                holds.append({
                    "id": doc_id,
                    "name": existing["name"],
                    "reason": "repeal_label_not_confirmed",
                    "listed_label": rep_row.get("listed_label"),
                })
                continue
            rep_ver = str(rep_row["listed_version"])
            try:
                rep_raw, rep_info = get_version(doc_id, rep_ver)
                _rt, rep_meta, _rb, _rh = extract_details(rep_raw, doc_id)
                rep_doc = parse_elis_document(
                    rep_raw, rep_row, rep_info, rep_ver, as_of, is_current=True
                )
            except Exception as exc:
                holds.append({
                    "id": doc_id,
                    "version": rep_ver,
                    "name": existing["name"],
                    "reason": "repeal_fetch_or_parse_failed",
                    "error": str(exc),
                })
                continue

            # Strict R-04 checks: ID match, valid non-future dates, repeal evidence, no conflict.
            eff = rep_doc.get("effective")
            prom = rep_doc.get("promulgated")
            if rep_doc["id"] != doc_id:
                holds.append({"id": doc_id, "version": rep_ver, "name": existing["name"], "reason": "repeal_id_mismatch"})
                continue
            if not (_is_valid_iso(eff) and _is_valid_iso(prom)):
                holds.append({"id": doc_id, "version": rep_ver, "name": existing["name"], "reason": "repeal_missing_effective_or_promulgated", "effective": eff, "promulgated": prom})
                continue
            if eff > as_of or prom > as_of:
                holds.append({"id": doc_id, "version": rep_ver, "name": existing["name"], "reason": "repeal_effective_in_future", "effective": eff, "promulgated": prom, "as_of": as_of})
                continue
            has_ev = _has_repeal_evidence(rep_doc, rep_meta)
            if not has_ev or (_has_operative_section(rep_doc["sections"]) and not rep_meta.get("repealed")):
                holds.append({"id": doc_id, "version": rep_ver, "name": existing["name"], "reason": "repeal_body_conflicts_with_list"})
                continue

            rep_doc["status"] = "폐지"
            if not rep_doc.get("change"):
                rep_doc["change"] = "폐지"
            confirmed_repeals.append(
                {
                    "id": doc_id,
                    "name": existing["name"],
                    "official_kind": existing["official_kind"],
                    "path": existing["path"],
                    "rep_doc": rep_doc,
                    "repeal_basis": {
                        "label": rep_row.get("listed_label"),
                        "repeal_date": eff,
                        "repeal_promulgated": prom,
                        "repeal_number": rep_doc.get("number"),
                        "repeal_hist_no": rep_ver,
                        "repeal_source_url": rep_doc["source_url"],
                        "repeal_raw_sha256": rep_doc["sha256"],
                    },
                }
            )

    promoted_keys: set[tuple[str, str]] = {
        (str(d["id"]), str(d["version"])) for d in new_versions
    }
    for rem in confirmed_repeals:
        rep_doc = rem.get("rep_doc")
        if rep_doc is not None:
            promoted_keys.add((str(rem["id"]), str(rep_doc["version"])))
    reconciled_scheduled, sched_holds = reconcile_scheduled_versions(
        index_data.get("scheduled_versions", []),
        scheduled_rows,
        promoted_keys=promoted_keys,
        as_of=as_of,
    )
    holds.extend(sched_holds)

    due_holds = [h for h in holds if h.get("reason") == "scheduled_effective_due_unconfirmed"]
    apply_blocked = bool(due_holds)
    apply_block_reason = (
        "scheduled_effective_due_unconfirmed_blocks_as_of_advance"
        if apply_blocked
        else None
    )

    return {
        "as_of": as_of,
        "unchanged": unchanged,
        "new_docs": new_docs,
        "new_versions": new_versions,
        "corrections": corrections,
        "confirmed_repeals": confirmed_repeals,
        "unverified_missing": unverified_missing,
        "holds": holds,
        "zip_metadata_only": zip_metadata_only,
        "scheduled_versions": reconciled_scheduled,
        "verify_hashes": verify_hashes,
        "apply_blocked": apply_blocked,
        "apply_block_reason": apply_block_reason,
    }


def _order_events(docs: list[dict]) -> list[dict]:
    by_id: dict[str, list[dict]] = defaultdict(list)
    for doc in docs:
        by_id[str(doc["id"])].append(dict(doc))
    enriched: list[dict] = []
    for group in by_id.values():
        group.sort(key=lambda d: int(d["version"]))
        next_d = group[-1]["promulgated"] or "1970-01-01"
        next_n = int(group[-1]["number"]) if (group[-1]["number"] or "").isdigit() else 0
        for idx in range(len(group) - 1, -1, -1):
            item = group[idx]
            d = item["promulgated"] or next_d
            if d > next_d:
                d = next_d
            n = int(item["number"]) if (item["number"] or "").isdigit() else 0
            if d == next_d and n > next_n:
                n = next_n
            item["_sort_date"] = d
            item["_sort_num"] = n
            next_d, next_n = d, n
        enriched.extend(group)
    enriched.sort(key=lambda d: (d["_sort_date"], d["_sort_num"], str(d["id"]), int(d["version"])))
    return enriched


def _remove_empty_parents(path: Path, stop_at: Path) -> None:
    cur = path.parent
    stop_resolved = stop_at.resolve()
    while cur.resolve() != stop_resolved and cur.exists():
        try:
            cur.rmdir()
        except OSError:
            break
        cur = cur.parent


def _commit_with_date(git_bin: str, repo_dir: Path, message: str, iso_date: str | None) -> None:
    ts = kst_iso_timestamp(iso_date)
    env = dict(os.environ)
    env["GIT_AUTHOR_DATE"] = ts
    env["GIT_COMMITTER_DATE"] = ts
    env["GIT_AUTHOR_NAME"] = GIT_AUTHOR_NAME
    env["GIT_AUTHOR_EMAIL"] = GIT_AUTHOR_EMAIL
    env["GIT_COMMITTER_NAME"] = GIT_AUTHOR_NAME
    env["GIT_COMMITTER_EMAIL"] = GIT_AUTHOR_EMAIL
    run_git(git_bin, ["commit", "-m", message], cwd=repo_dir, env=env)


def recompute_attachments_summary(entries: list[dict], *, scope: str) -> dict:
    docs_cnt = 0
    total_files = 0
    total_bytes = 0
    stats = Counter()
    for d in entries:
        atts = d.get("attachments")
        if atts:
            docs_cnt += 1
            for f in atts:
                total_files += 1
                total_bytes += int(f.get("size", 0))
                stats[(f.get("extractor", "unknown"), f.get("status", "unknown"))] += 1
    return {
        "scope": scope,
        "docs_with_attachments": docs_cnt,
        "total_files": total_files,
        "total_bytes": total_bytes,
        "by_extractor_status": {f"{k[0]}:{k[1]}": v for k, v in sorted(stats.items())},
    }


def _merge_attachment_summaries(active_s: dict, repealed_s: dict) -> dict:
    combined_stats = Counter()
    for src in (active_s, repealed_s):
        for k, v in src.get("by_extractor_status", {}).items():
            combined_stats[k] += int(v)
    return {
        "scope": "archive_all",
        "docs_with_attachments": active_s["docs_with_attachments"] + repealed_s["docs_with_attachments"],
        "total_files": active_s["total_files"] + repealed_s["total_files"],
        "total_bytes": active_s["total_bytes"] + repealed_s["total_bytes"],
        "by_extractor_status": dict(sorted(combined_stats.items())),
    }


def _canonical_state(index_data: dict) -> str:
    payload = {
        "scheduled_versions": sorted(
            index_data.get("scheduled_versions", []),
            key=lambda x: (str(x.get("id", "")), str(x.get("version", ""))),
        ),
        "unverified_missing": sorted(
            index_data.get("unverified_missing", []),
            key=lambda x: str(x.get("id", "")),
        ),
        "holds": sorted(
            index_data.get("holds", []),
            key=lambda x: (str(x.get("id", "")), str(x.get("version", "")), str(x.get("reason", ""))),
        ),
    }
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def apply_sync_commits(
    repo_dir: Path,
    index_data: dict,
    plan: dict,
    *,
    dry_run: bool = False,
    git_bin: str | None = None,
) -> dict:
    new_versions = list(plan.get("new_versions", []))
    corrections = list(plan.get("corrections", []))
    confirmed_repeals = list(plan.get("confirmed_repeals", plan.get("removals", [])))
    unverified_missing = list(plan.get("unverified_missing", []))
    holds = list(plan.get("holds", []))
    scheduled_versions = list(plan.get("scheduled_versions", []))
    as_of = plan["as_of"]

    candidate_state_obj = {
        "scheduled_versions": scheduled_versions,
        "unverified_missing": unverified_missing,
        "holds": holds,
    }
    state_changed = _canonical_state(candidate_state_obj) != _canonical_state(index_data)
    has_content_changes = bool(new_versions or corrections or confirmed_repeals)
    apply_blocked = bool(
        plan.get("apply_blocked")
        or any(h.get("reason") == "scheduled_effective_due_unconfirmed" for h in holds)
    )
    apply_block_reason = plan.get("apply_block_reason") or (
        "scheduled_effective_due_unconfirmed_blocks_as_of_advance"
        if apply_blocked
        else None
    )

    result = {
        "as_of": as_of,
        "dry_run": dry_run,
        "verify_hashes": bool(plan.get("verify_hashes", False)),
        "unchanged": plan["unchanged"],
        "new_versions_count": len(new_versions),
        "corrections_count": len(corrections),
        "removals_count": len(confirmed_repeals),
        "unverified_missing_count": len(unverified_missing),
        "holds_count": len(holds),
        "zip_metadata_only_count": len(plan.get("zip_metadata_only", [])),
        "renames_count": 0,
        "scheduled_count": len(scheduled_versions),
        "state_changed": state_changed,
        "apply_blocked": apply_blocked,
        "apply_block_reason": apply_block_reason,
        "committed": False,
        "new_versions": [
            {
                "id": d["id"],
                "version": d["version"],
                "official_kind": d["official_kind"],
                "name": d["name"],
                "promulgated": d["promulgated"],
                "change": d["change"],
            }
            for d in new_versions
        ],
        "corrections": [
            {
                "id": d["id"],
                "version": d["version"],
                "official_kind": d["official_kind"],
                "name": d["name"],
                "promulgated": d["promulgated"],
                "revision_kind": d.get("_revision_kind", "content_correction"),
            }
            for d in corrections
        ],
        "removals": [
            {
                "id": r["id"],
                "name": r["name"],
                "official_kind": r["official_kind"],
                "path": r["path"],
            }
            for r in confirmed_repeals
        ],
        "unverified_missing": unverified_missing,
        "holds": list(holds),
        "zip_metadata_only": plan.get("zip_metadata_only", []),
    }
    if dry_run or apply_blocked or (not has_content_changes and not state_changed):
        return result

    git_bin = git_bin or resolve_git_bin()
    repo_dir = Path(repo_dir).resolve()

    # N-02 pre-flight: refuse to mutate a dirty repository.
    dirty_out = run_git(git_bin, ["status", "--porcelain"], cwd=repo_dir).stdout.strip()
    if dirty_out:
        raise RuntimeError(f"working tree is dirty; refusing apply: {dirty_out.splitlines()[0]}")
    orig_head = run_git(git_bin, ["rev-parse", "HEAD"], cwd=repo_dir).stdout.strip()

    docs_by_id = {str(d["id"]): dict(d) for d in index_data.get("documents", [])}
    active_id_by_path = {d["path"]: str(d["id"]) for d in docs_by_id.values()}
    total_renames = int(index_data.get("total_renames", 0))
    institution = index_data.get("institution", "경기도 성남시")

    all_updates = _order_events(new_versions) + corrections
    effective_updates: list[dict] = []
    for doc in all_updates:
        doc_id = str(doc["id"])
        if doc.get("_attachment_fetch_state", "no_attachment") == "failed":
            holds.append({
                "id": doc_id,
                "version": doc["version"],
                "name": doc["name"],
                "reason": "attachment_fetch_failed_at_apply",
            })
            result["holds"].append(holds[-1])
            result["holds_count"] = len(holds)
            continue
        effective_updates.append(doc)

    # Recompute state_changed in case apply-time holds were added
    candidate_state_obj = {
        "scheduled_versions": scheduled_versions,
        "unverified_missing": unverified_missing,
        "holds": holds,
    }
    state_changed = _canonical_state(candidate_state_obj) != _canonical_state(index_data)
    result["state_changed"] = state_changed
    has_content_changes = bool(effective_updates or confirmed_repeals)
    if not has_content_changes and not state_changed:
        return result

    # N-02 Phase 1: Stage & verify ALL updates/repeals inside temp dir BEFORE touching repo_dir.
    staged_root_obj = tempfile.TemporaryDirectory(prefix="snord-stage-")
    stage_root = Path(staged_root_obj.name)
    try:
        staged_updates: list[dict] = []
        sim_docs_by_id = {k: dict(v) for k, v in docs_by_id.items()}
        sim_id_by_path = dict(active_id_by_path)
        for seq, doc in enumerate(effective_updates):
            doc_id = str(doc["id"])
            is_corr = bool(doc.get("_is_correction"))
            rev_kind = doc.get("_revision_kind") or (
                "content_correction" if is_corr else "enactment_or_amendment"
            )
            new_path = doc_relpath(doc)
            occupant = sim_id_by_path.get(new_path)
            if occupant is not None and occupant != doc_id:
                raise ValueError(f"sync path collision at {new_path}: {occupant} vs {doc_id}")
            existing = sim_docs_by_id.get(doc_id)
            old_path = existing["path"] if existing is not None else None
            is_rename = bool(old_path is not None and old_path != new_path)

            md_text = render_markdown(doc)
            md_bytes = md_text.encode("utf-8")
            md_sha = digest(md_bytes)
            sub_sha = compute_substantive_content_hash(doc)
            s_dir = stage_root / f"upd_{seq:04d}"
            s_dir.mkdir(parents=True, exist_ok=True)
            s_md = s_dir / "본문.md"
            s_md.write_bytes(md_bytes)
            if digest(s_md.read_bytes()) != md_sha:
                raise RuntimeError(f"staged body verification failed: {new_path}")

            s_att_dir: Path | None = None
            att_action = "keep"
            att_meta = list(existing.get("attachments", [])) if existing else []
            zip_sha = existing.get("attachments_zip_sha256") if existing else None
            att_manifest_sha = existing.get("attachment_manifest_sha256") if existing else None
            att_status = "no_attachment"

            zip_bytes = doc.get("_zip_bytes")
            new_att_rel = (Path(new_path).parent / "별표").as_posix()
            if zip_bytes is not None:
                s_att_dir = s_dir / "별표"
                att_meta, _ = _stage_doc_attachments(
                    s_att_dir, new_att_rel, {**doc, "path": new_path}, zip_bytes
                )
                zip_sha = digest(zip_bytes)
                att_manifest_sha = compute_attachment_manifest(att_meta) if att_meta else None
                att_status = (
                    "no_attachment"
                    if not att_meta
                    else ("partial" if any(a["status"] != "ok" for a in att_meta) else "available")
                )
                att_action = "replace"
            elif "## 별표·서식" not in md_text:
                att_meta = []
                zip_sha = None
                att_manifest_sha = None
                att_status = "no_attachment"
                att_action = "clear"
            elif is_rename and old_path and (repo_dir / old_path).parent.joinpath("별표").exists():
                old_att_dir = (repo_dir / old_path).parent / "별표"
                s_att_dir = s_dir / "별표"
                shutil.copytree(old_att_dir, s_att_dir, dirs_exist_ok=True)
                rewritten = []
                for a in att_meta:
                    na = dict(a)
                    if a.get("original_path"):
                        orig_name = Path(a["original_path"]).name
                        sp = s_att_dir / orig_name
                        if not sp.is_file() or sp.stat().st_size != int(a["size"]) or digest(sp.read_bytes()) != a["sha256"]:
                            raise RuntimeError(f"staged rename attachment check failed: {a['original_path']}")
                        na["original_path"] = f"{new_att_rel}/{orig_name}"
                    if a.get("markdown_path"):
                        md_name = Path(a["markdown_path"]).name
                        if not (s_att_dir / md_name).is_file():
                            raise RuntimeError(f"staged rename attachment md missing: {a['markdown_path']}")
                        na["markdown_path"] = f"{new_att_rel}/{md_name}"
                    rewritten.append(na)
                att_meta = rewritten
                att_manifest_sha = compute_attachment_manifest(att_meta) if att_meta else None
                att_status = (
                    "no_attachment"
                    if not att_meta
                    else ("partial" if any(a["status"] != "ok" for a in att_meta) else "available")
                )
                att_action = "replace"
            else:
                att_status = (
                    "no_attachment"
                    if not att_meta
                    else ("partial" if any(a["status"] != "ok" for a in att_meta) else "available")
                )

            staged_updates.append({
                "doc": doc,
                "doc_id": doc_id,
                "is_corr": is_corr,
                "rev_kind": rev_kind,
                "old_path": old_path,
                "new_path": new_path,
                "is_rename": is_rename,
                "s_md": s_md,
                "md_sha": md_sha,
                "sub_sha": sub_sha,
                "s_att_dir": s_att_dir,
                "att_action": att_action,
                "att_meta": att_meta,
                "zip_sha": zip_sha,
                "att_manifest_sha": att_manifest_sha,
                "att_status": att_status,
            })
            if old_path and is_rename:
                sim_id_by_path.pop(old_path, None)
            sim_id_by_path[new_path] = doc_id
            sim_docs_by_id[doc_id] = {
                **(existing or {}),
                "id": doc_id,
                "version": doc["version"],
                "path": new_path,
                "attachments": att_meta,
            }

        # N-02 Phase 2: Transactional apply with guaranteed rollback on ANY failure.
        try:
            for item in staged_updates:
                doc = item["doc"]
                doc_id = item["doc_id"]
                is_corr = item["is_corr"]
                rev_kind = item["rev_kind"]
                old_path = item["old_path"]
                new_path = item["new_path"]
                is_rename = item["is_rename"]
                existing = docs_by_id.get(doc_id)
                old_file = (repo_dir / old_path) if old_path else None
                old_att_dir = (old_file.parent / "별표") if old_file else None
                previous_path: str | None = None

                target = repo_dir / new_path
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(item["s_md"], target)
                run_git(git_bin, ["add", "--", new_path], cwd=repo_dir)

                att_dir = target.parent / "별표"
                att_rel = att_dir.relative_to(repo_dir).as_posix()
                if item["att_action"] == "replace" and item["s_att_dir"] is not None:
                    if att_dir.exists():
                        subprocess.run(
                            [git_bin, "rm", "-rf", "--quiet", "--ignore-unmatch", "--", att_rel],
                            cwd=repo_dir,
                            check=True,
                        )
                        shutil.rmtree(att_dir, ignore_errors=True)
                    shutil.copytree(item["s_att_dir"], att_dir, dirs_exist_ok=True)
                    _verify_written_attachments(repo_dir, item["att_meta"])
                    run_git(git_bin, ["add", "--", att_rel], cwd=repo_dir)
                elif item["att_action"] == "clear" and att_dir.exists():
                    subprocess.run(
                        [git_bin, "rm", "-rf", "--quiet", "--ignore-unmatch", "--", att_rel],
                        cwd=repo_dir,
                        check=True,
                    )
                    shutil.rmtree(att_dir, ignore_errors=True)

                if is_rename and old_path and old_file:
                    run_git(git_bin, ["rm", "--quiet", "--", old_path], cwd=repo_dir)
                    if old_att_dir and old_att_dir.exists():
                        old_att_rel = old_att_dir.relative_to(repo_dir).as_posix()
                        subprocess.run(
                            [git_bin, "rm", "-rf", "--quiet", "--ignore-unmatch", "--", old_att_rel],
                            cwd=repo_dir,
                            check=True,
                        )
                        shutil.rmtree(old_att_dir, ignore_errors=True)
                    _remove_empty_parents(old_file, repo_dir)
                    active_id_by_path.pop(old_path, None)
                    previous_path = old_path
                    total_renames += 1
                    result["renames_count"] += 1

                commit_doc = dict(doc)
                if is_corr:
                    commit_doc["change"] = "첨부갱신" if rev_kind == "attachment_correction" else "원문정정"
                _commit_with_date(
                    git_bin,
                    repo_dir,
                    _format_commit_message(commit_doc, previous_path=previous_path),
                    as_of if is_corr else (doc["promulgated"] or doc.get("_sort_date") or as_of),
                )

                active_id_by_path[new_path] = doc_id
                prev_versions = list(existing.get("versions", [])) if existing else []
                prev_raw_sha = existing.get("sha256") if existing else None
                prev_versions.append(
                    {
                        "revision_seq": len(prev_versions) + 1,
                        "revision_kind": rev_kind,
                        "version": doc["version"],
                        "name": doc["name"],
                        "official_kind": doc["official_kind"],
                        "promulgated": doc["promulgated"],
                        "effective": doc["effective"],
                        "number": doc["number"],
                        "change": doc["change"],
                        "status": doc["status"],
                        "sha256": doc["sha256"],
                        "previous_raw_sha256": prev_raw_sha,
                        "markdown_sha256": item["md_sha"],
                        "substantive_sha256": item["sub_sha"],
                        "attachment_manifest_sha256": item["att_manifest_sha"],
                        "attachments_zip_sha256": item["zip_sha"],
                        "source_url": doc["source_url"],
                        "path": new_path,
                        "previous_path": previous_path,
                    }
                )
                new_entry = {
                    "id": doc_id,
                    "version": doc["version"],
                    "name": doc["name"],
                    "official_kind": doc["official_kind"],
                    "department": doc["department"],
                    "promulgated": doc["promulgated"],
                    "effective": doc["effective"],
                    "number": doc["number"],
                    "change": doc["change"],
                    "status": doc["status"],
                    "doc_as_of": doc.get("as_of") or as_of,
                    "history_count": doc["history_count"],
                    "exported_versions": len(prev_versions),
                    "sha256": doc["sha256"],
                    "markdown_sha256": item["md_sha"],
                    "substantive_sha256": item["sub_sha"],
                    "attachment_status": item["att_status"],
                    "attachment_manifest_sha256": item["att_manifest_sha"],
                    "source_url": doc["source_url"],
                    "path": new_path,
                    "versions": prev_versions,
                }
                if item["att_meta"]:
                    new_entry["attachments"] = item["att_meta"]
                if item["zip_sha"]:
                    new_entry["attachments_zip_sha256"] = item["zip_sha"]
                docs_by_id[doc_id] = new_entry

            # R-07: Confirmed repeals move both 본문.md and 별표/, rewrite attachment paths, preserve provenance.
            repealed_docs = list(index_data.get("repealed_documents", []))
            repealed_by_id = {str(d["id"]): dict(d) for d in repealed_docs}
            repealed_total_renames = int(index_data.get("repealed_total_renames", 0))

            for rem in confirmed_repeals:
                rem_id = str(rem["id"])
                rem_path = rem["path"]
                existing_doc = docs_by_id.get(rem_id)
                old_file = repo_dir / rem_path
                old_att_dir = old_file.parent / "별표"
                kind_seg = sanitize_segment(rem["official_kind"])
                name_seg = sanitize_segment(rem["name"])
                dest_rel = f"경기도/성남시/폐지/{kind_seg}/{name_seg}/본문.md"
                if (repo_dir / dest_rel).exists():
                    dest_rel = f"경기도/성남시/폐지/{kind_seg}/{name_seg} ({rem_id})/본문.md"
                dest_file = repo_dir / dest_rel
                dest_file.parent.mkdir(parents=True, exist_ok=True)

                rep_doc = rem.get("rep_doc")
                prev_md = old_file.read_text(encoding="utf-8") if old_file.is_file() else ""
                merged_from = None
                if rep_doc is not None and not _has_operative_section(rep_doc["sections"]) and prev_md:
                    body_start = prev_md.find("\n---\n", 4)
                    prev_body = prev_md[body_start + 5 :] if body_start >= 0 else ""
                    prev_body = re.sub(r"^\s*#\s+[^\n]+\n*", "", prev_body)
                    prev_body = re.split(r"\n##\s+별표·서식", prev_body, maxsplit=1)[0].strip()
                    note = (
                        f"> 폐지 전 최종 본문(v{existing_doc['version'] if existing_doc else '?'})을 "
                        f"보존하고, 하단에 폐지 부칙(v{rep_doc['version']})을 병합했습니다."
                    )
                    merged = dict(rep_doc)
                    merged["sections"] = [note, prev_body] + list(rep_doc["sections"]) if prev_body else list(rep_doc["sections"])
                    md_text = render_markdown(merged)
                    merged_from = [
                        {
                            "role": "last_operative",
                            "alr_no": rem_id,
                            "hist_no": existing_doc["version"] if existing_doc else None,
                            "raw_sha256": existing_doc.get("sha256") if existing_doc else None,
                            "source_url": existing_doc.get("source_url") if existing_doc else None,
                        },
                        {
                            "role": "repeal_supplement",
                            "alr_no": rem_id,
                            "hist_no": rep_doc["version"],
                            "raw_sha256": rep_doc["sha256"],
                            "source_url": rep_doc["source_url"],
                        },
                    ]
                elif rep_doc is not None:
                    md_text = render_markdown(rep_doc)
                else:
                    md_text = re.sub(r"(?m)^상태:\s*.*$", "상태: '폐지'", prev_md, count=1)

                md_bytes = md_text.encode("utf-8")
                md_sha = digest(md_bytes)
                sub_sha = compute_substantive_hash_from_markdown(md_text)
                dest_file.write_bytes(md_bytes)
                run_git(git_bin, ["add", "--", dest_rel], cwd=repo_dir)

                moved_attachments: list[dict] = []
                if old_att_dir.exists() and existing_doc and existing_doc.get("attachments"):
                    dest_att_dir = dest_file.parent / "별표"
                    shutil.copytree(old_att_dir, dest_att_dir, dirs_exist_ok=True)
                    for a in existing_doc["attachments"]:
                        na = dict(a)
                        na.setdefault("source_alr_no", rem_id)
                        na.setdefault("source_hist_no", existing_doc["version"])
                        na.setdefault("source_raw_sha256", existing_doc.get("sha256"))
                        if a.get("original_path"):
                            na["original_path"] = (dest_att_dir / Path(a["original_path"]).name).relative_to(repo_dir).as_posix()
                        if a.get("markdown_path"):
                            na["markdown_path"] = (dest_att_dir / Path(a["markdown_path"]).name).relative_to(repo_dir).as_posix()
                        moved_attachments.append(na)
                    _verify_written_attachments(repo_dir, moved_attachments)
                    run_git(git_bin, ["add", "--", dest_att_dir.relative_to(repo_dir).as_posix()], cwd=repo_dir)
                    old_att_rel = old_att_dir.relative_to(repo_dir).as_posix()
                    subprocess.run(
                        [git_bin, "rm", "-rf", "--quiet", "--ignore-unmatch", "--", old_att_rel],
                        cwd=repo_dir,
                        check=True,
                    )
                    shutil.rmtree(old_att_dir, ignore_errors=True)

                run_git(git_bin, ["rm", "--quiet", "--", rem_path], cwd=repo_dir)
                _remove_empty_parents(old_file, repo_dir)
                active_id_by_path.pop(rem_path, None)
                docs_by_id.pop(rem_id, None)

                if existing_doc is not None:
                    moved_entry = dict(existing_doc)
                    moved_entry["status"] = "폐지"
                    moved_entry["path"] = dest_rel
                    moved_entry["markdown_sha256"] = md_sha
                    moved_entry["substantive_sha256"] = sub_sha
                    moved_entry["doc_as_of"] = (rep_doc.get("as_of") if rep_doc else None) or as_of
                    if moved_attachments:
                        moved_entry["attachments"] = moved_attachments
                        moved_entry["attachment_manifest_sha256"] = compute_attachment_manifest(moved_attachments)
                        moved_entry["attachment_status"] = (
                            "partial" if any(a["status"] != "ok" for a in moved_attachments) else "available"
                        )
                    else:
                        moved_entry.pop("attachments", None)
                        moved_entry["attachment_status"] = "uncollected_or_unverified"
                    if merged_from:
                        moved_entry["merged_from"] = merged_from
                    if rem.get("repeal_basis"):
                        moved_entry["repeal_basis"] = rem["repeal_basis"]
                    vers = list(moved_entry.get("versions", []))
                    if rep_doc is not None:
                        moved_entry["version"] = rep_doc["version"]
                        moved_entry["promulgated"] = rep_doc["promulgated"]
                        moved_entry["effective"] = rep_doc["effective"]
                        moved_entry["number"] = rep_doc["number"]
                        moved_entry["change"] = rep_doc["change"]
                        moved_entry["sha256"] = rep_doc["sha256"]
                        moved_entry["source_url"] = rep_doc["source_url"]
                        vers.append({
                            "revision_seq": len(vers) + 1,
                            "revision_kind": "repeal",
                            "version": rep_doc["version"],
                            "name": rep_doc["name"],
                            "official_kind": rep_doc["official_kind"],
                            "promulgated": rep_doc["promulgated"],
                            "effective": rep_doc["effective"],
                            "number": rep_doc["number"],
                            "change": rep_doc["change"],
                            "status": "폐지",
                            "sha256": rep_doc["sha256"],
                            "previous_raw_sha256": existing_doc.get("sha256"),
                            "markdown_sha256": md_sha,
                            "substantive_sha256": sub_sha,
                            "source_url": rep_doc["source_url"],
                            "path": dest_rel,
                            "previous_path": rem_path,
                        })
                    moved_entry["versions"] = vers
                    moved_entry["exported_versions"] = len(vers)
                    repealed_by_id[rem_id] = moved_entry

                commit_date = rep_doc["promulgated"] if (rep_doc and rep_doc.get("promulgated")) else as_of
                msg = "\n".join(
                    [
                        f"폐지/{rem['official_kind']}: {rem['name']} (폐지 확인)",
                        "",
                        f"기준일: {as_of}",
                        f"ELIS ID: {rem_id}",
                        f"이전경로: {rem_path}",
                    ]
                )
                _commit_with_date(git_bin, repo_dir, msg, commit_date)

            # Recompute ALL aggregates cleanly from actual entries.
            entries = sorted(docs_by_id.values(), key=lambda d: (d["path"], str(d["id"])))
            counts_by_kind = _ordered_kind_counts(Counter(d["official_kind"] for d in entries))
            ver_counter = Counter()
            total_versions = 0
            computed_active_renames = 0
            for d in entries:
                d["exported_versions"] = len(d.get("versions", []))
                for v in d.get("versions", []):
                    ver_counter[v["official_kind"]] += 1
                    total_versions += 1
                    if v.get("previous_path"):
                        computed_active_renames += 1
            total_renames = computed_active_renames
            version_counts_by_kind = _ordered_kind_counts(ver_counter)

            rep_list = sorted(repealed_by_id.values(), key=lambda d: (d["path"], str(d["id"])))
            rep_counts = _ordered_kind_counts(Counter(d["official_kind"] for d in rep_list))
            rep_total_versions = 0
            computed_rep_renames = 0
            for d in rep_list:
                d["exported_versions"] = len(d.get("versions", []))
                for v in d.get("versions", []):
                    rep_total_versions += 1
                    if v.get("previous_path"):
                        computed_rep_renames += 1
            repealed_total_renames = computed_rep_renames

            active_att_summary = recompute_attachments_summary(entries, scope="active_only")
            repealed_att_summary = recompute_attachments_summary(rep_list, scope="repealed_only")
            archive_att_summary = _merge_attachment_summaries(active_att_summary, repealed_att_summary)

            # N-06: Preserve data as_of on state-only updates without touching untouched documents.
            final_as_of = as_of if has_content_changes else index_data.get("as_of", as_of)
            state_history = list(index_data.get("state_history", []))
            if state_changed:
                state_history.append(
                    {
                        "observed_as_of": as_of,
                        "scheduled_count": len(scheduled_versions),
                        "unverified_missing_count": len(unverified_missing),
                        "holds_count": len(holds),
                        "kind": "content_and_state" if has_content_changes else "state_only",
                    }
                )

            updated_index = {
                "schema_version": SCHEMA_VERSION,
                "mode": "history",
                "as_of": final_as_of,
                "institution": institution,
                "jurisdiction": institution,
                "total_documents": len(entries),
                "total_versions": total_versions,
                "total_renames": total_renames,
                "counts_by_kind": counts_by_kind,
                "version_counts_by_kind": version_counts_by_kind,
                "documents": entries,
                "repealed_documents_count": len(rep_list),
                "repealed_total_versions": rep_total_versions,
                "repealed_total_renames": repealed_total_renames,
                "repealed_counts_by_kind": rep_counts,
                "repealed_documents": rep_list,
                "attachments_summary": active_att_summary,
                "active_attachments_summary": active_att_summary,
                "repealed_attachments_summary": repealed_att_summary,
                "archive_attachments_summary": archive_att_summary,
                "scheduled_versions": scheduled_versions,
                "unverified_missing": unverified_missing,
                "holds": holds,
            }
            if state_changed or state_history:
                updated_index["state_observed_as_of"] = as_of
                updated_index["state_history"] = state_history
            if "provenance_semantics" in index_data:
                updated_index["provenance_semantics"] = index_data["provenance_semantics"]

            (repo_dir / "index.json").write_text(
                json.dumps(updated_index, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            (repo_dir / "README.md").write_text(
                render_history_readme(
                    as_of=final_as_of,
                    institution=institution,
                    total_documents=len(entries),
                    total_versions=total_versions,
                    total_renames=total_renames,
                    counts_by_kind=counts_by_kind,
                    version_counts_by_kind=version_counts_by_kind,
                    repealed_documents_count=len(rep_list),
                    repealed_total_versions=rep_total_versions,
                    repealed_counts_by_kind=rep_counts,
                    attachments_summary=active_att_summary,
                    archive_attachments_summary=archive_att_summary,
                ),
                encoding="utf-8",
            )

            # Mandatory post-apply integrity gate before final commit (N-02).
            import verify_archive as _verify_archive  # noqa: E402
            v_check = _verify_archive.verify_archive(repo_dir)
            if not v_check["ok"]:
                raise RuntimeError(
                    f"post-apply archive verification failed: {v_check['errors'][:5]}"
                )

            run_git(git_bin, ["add", "--", "index.json", "README.md"], cwd=repo_dir)
            commit_msg = (
                f"chore: {final_as_of} 기준 성남시 자치법규 동기화 인덱스 및 README 갱신"
                if has_content_changes
                else f"chore: {as_of} 동기화 상태(예정·보류·미확인) 갱신"
            )
            _commit_with_date(git_bin, repo_dir, commit_msg, as_of)
            result["committed"] = True
            return result
        except BaseException:
            subprocess.run([git_bin, "reset", "--hard", orig_head], cwd=repo_dir, capture_output=True, check=False)
            subprocess.run([git_bin, "clean", "-fd"], cwd=repo_dir, capture_output=True, check=False)
            raise
    finally:
        staged_root_obj.cleanup()


def format_markdown_summary(result: dict) -> str:
    mode_label = "DRY-RUN" if result["dry_run"] else "APPLIED"
    lines = [
        f"## ELIS 동기화 결과 ({result['as_of']}, {mode_label})",
        "",
        "| 항목 | 건수 |",
        "| :--- | ---: |",
        f"| 변경 없음 | {result['unchanged']}건 |",
        f"| 신규·개정 판본 | {result['new_versions_count']}판본 |",
        f"| 동일 판본 정정·첨부 갱신 | {result.get('corrections_count', 0)}건 |",
        f"| ZIP 메타데이터만 변경 | {result.get('zip_metadata_only_count', 0)}건 |",
        f"| 제명·분류 변경 | {result['renames_count']}건 |",
        f"| 폐지 확인·이동 | {result['removals_count']}건 |",
        f"| 미확인 목록 누락(보류) | {result.get('unverified_missing_count', 0)}건 |",
        f"| 보류(HOLD) | {result.get('holds_count', 0)}건 |",
        f"| 시행 예정(`예`) 추적 | {result.get('scheduled_count', 0)}건 |",
        f"| 커밋 반영 여부 | {'예' if result['committed'] else '아니오'} |",
    ]
    if result.get("apply_blocked"):
        lines.append(
            f"| 적용 차단 (Fail-Closed) | 예 ({result.get('apply_block_reason')}) |"
        )
    if result.get("holds"):
        lines.extend(["", "### 보류(HOLD)"])
        for h in result["holds"][:30]:
            lines.append(f"- `{h.get('id')}` {h.get('name', '')} — `{h.get('reason')}`")
    if result.get("unverified_missing"):
        lines.extend(["", "### 미확인 목록 누락 (자동 폐지 보류)"])
        for u in result["unverified_missing"][:30]:
            lines.append(f"- `{u['official_kind']}` **{u['name']}** (`{u['id']}` — {u['reason']})")
    return "\n".join(lines) + "\n"


def _write_summary(text: str, summary_file: Path | None) -> None:
    if summary_file is not None:
        summary_file.parent.mkdir(parents=True, exist_ok=True)
        summary_file.write_text(text, encoding="utf-8")
    gh_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if gh_summary:
        with open(gh_summary, "a", encoding="utf-8") as fh:
            fh.write(text)


def main() -> int:
    parser = argparse.ArgumentParser(description="Incremental ELIS sync for Seongnam-si ordinances (v2).")
    parser.add_argument("--repo-dir", type=Path, default=Path("."))
    parser.add_argument("--as-of", default=None)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--verify-hashes", action="store_true")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--interval", type=float, default=0.35)
    parser.add_argument("--summary-file", type=Path, default=None)
    parser.add_argument("--state-file", type=Path, default=None)
    args = parser.parse_args()

    as_of = args.as_of or today_kst()
    date.fromisoformat(as_of)

    try:
        repo_dir = args.repo_dir.resolve()
        index_data = json.loads((repo_dir / "index.json").read_text(encoding="utf-8"))
        http = HttpClient(min_interval=args.interval)
        active_rows, scheduled_rows = fetch_elis_inventory(http)
        plan = plan_sync_changes(
            index_data,
            active_rows,
            as_of,
            http,
            scheduled_rows=scheduled_rows,
            verify_hashes=args.verify_hashes,
            limit=args.limit,
            repo_dir=repo_dir,
        )
        result = apply_sync_commits(repo_dir, index_data, plan, dry_run=args.dry_run)
        result["observed_at"] = now_kst_iso()
        if args.state_file is not None:
            args.state_file.parent.mkdir(parents=True, exist_ok=True)
            args.state_file.write_text(
                json.dumps(
                    {
                        "observed_as_of": result["observed_at"],
                        "as_of": as_of,
                        "no_op": (not result["committed"]) and (result["holds_count"] == 0) and (not result.get("apply_blocked")),
                        "apply_blocked": bool(result.get("apply_blocked")),
                        "apply_block_reason": result.get("apply_block_reason"),
                        "scheduled_versions": plan["scheduled_versions"],
                        "unverified_missing": plan["unverified_missing"],
                        "holds": plan["holds"],
                        "zip_metadata_only": plan.get("zip_metadata_only", []),
                    },
                    ensure_ascii=False,
                    indent=2,
                ) + "\n",
                encoding="utf-8",
            )
        summary_md = format_markdown_summary(result)
        _write_summary(summary_md, args.summary_file)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if not args.dry_run and result.get("apply_blocked"):
            return 2
        return 0
    except (ValueError, RuntimeError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
