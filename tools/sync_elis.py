#!/usr/bin/env python3
"""Self-contained incremental ELIS syncer for 경기도 성남시 자치법규."""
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
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".tif", ".tiff", ".webp"}
MAX_ATTACHMENT_BYTES = 50 * 1024 * 1024
USER_AGENT = "SNLaw-Sync/1.0 (official document archive)"
MIN_ACTIVE_ROWS_GUARD = 800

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


def today_kst() -> str:
    return datetime.now(ZoneInfo("Asia/Seoul")).date().isoformat()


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
        raise RuntimeError(
            f"git {' '.join(args)} failed: {proc.stderr.strip()}"
        )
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
            history[m.group(2)] = read_version_meta(a.get_text(" ", strip=True))
    return (
        title.get_text(strip=True),
        read_version_meta(info.get_text(" ", strip=True)),
        body,
        history,
    )


def eligible_version(current: dict, as_of: str) -> str:
    if current["effective"] and current["promulgated"]:
        if current["effective"] <= as_of and current["promulgated"] <= as_of:
            return "repealed" if current["repealed"] else "active"
        return "future"
    return "version_unknown"


def earlier_version(history: dict, version: str, as_of: str) -> str | None:
    options = []
    for number, meta in history.items():
        if int(number) >= int(version):
            continue
        if meta["promulgated"] and meta["promulgated"] > as_of:
            continue
        if meta["effective"] and meta["effective"] > as_of:
            continue
        options.append((int(number), number, meta))
    if not options:
        return None
    _, number, meta = max(options)
    return number if eligible_version(meta, as_of) in {"active", "repealed"} else None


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
    att_docs = (attachments_summary or {}).get("docs_with_attachments", 0)
    att_files = (attachments_summary or {}).get("total_files", 0)
    att_mb = ((attachments_summary or {}).get("total_bytes", 0)) / (1024 * 1024)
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
- 폐지 자치법규는 ELIS 폐지 목록 및 본문 부칙 확인 후에만 `폐지/` 하위로 이동하며, 커밋 메시지 prefix(`폐지/{{종류}}: ...`)로 구분합니다. 미확인 목록 누락은 자동 폐지 처리하지 않고 경고로 보류합니다.
- 제명 개정이나 분류 변경 시 이전 경로(`본문.md` 및 `별표/`) 삭제와 새 경로 추가를 동일 커밋에 기록해 `git log --follow` 및 `git diff -M`으로 연혁을 추적할 수 있습니다.
- 과거 연혁(1980~2000년대 구판) 일부는 ELIS 원천 헤더에 `[시행 ...]`이 미기재되어 `시행일자: null`로 보존합니다.

## 릴리스 태그 안내

- `as-of-2026-12-19`: 현행 950건 및 과거 연혁 3,693판본 초기 스냅샷 (폐지·별표 추가 이전)
- `as-of-2026-12-19-full`: 현행 950건 + 폐지 275건 + 별표·서식 2,230파일(원본·추출본) + 안전성 패치 반영 스냅샷

## 자동 동기화 및 PR 검증 (GitHub Actions)

- **일일 ELIS 동기화** (`.github/workflows/sync-elis.yml`): 매일 KST 09:00(UTC 00:00) 및 수동 실행(`workflow_dispatch`)으로 `tools/sync_elis.py`를 실행합니다. 매주 월요일에는 `--verify-hashes`로 동일 `histNo` 원문·첨부 변경까지 정밀 검사합니다.
- **PR 검증 CI** (`.github/workflows/pr-check.yml`): `main` 대상 PR에서 `tools/check_pr.py`가 Frontmatter·경로·제목 정합성, 중복 조문, 항·호 순서, 범위 인용 중 삭제 조문, 내부·교차 인용(폐지·미존재 자치법규 포함)을 검사합니다.

## 활용 예시

```bash
# 로컬 증분 동기화 미리보기
python tools/sync_elis.py --dry-run

# 동일 판본 원문 정정·첨부 교체 정밀 검사
python tools/sync_elis.py --dry-run --verify-hashes

# 특정 자치법규의 제명 변경 포함 전체 연혁 추적
git log --follow --oneline -- "경기도/성남시/조례/성남시 의정동우회 설치 및 육성 조례/본문.md"

# 폐지 자치법규 커밋만 조회
git log --grep="^폐지/" -n 20 --oneline
```

## 출처 및 참고

- 원천 데이터: 행정안전부 자치법규정보시스템(ELIS) 공개 본문·연혁·폐지 목록·별표 첨부 (`https://www.elis.go.kr`)
- 장기 참조 시에는 커밋 해시 대신 `(elis_alr_no, elis_hist_no, 원문_sha256)` 조합과 태그(`as-of-2026-12-19-full`)를 사용하세요.
"""


class HttpClient:
    def __init__(self, min_interval: float = 0.35, timeout: float = 20.0):
        self.min_interval = max(0.0, float(min_interval))
        self.timeout = timeout
        self._next_time = 0.0

    def get(self, url: str) -> bytes:
        for attempt in range(3):
            delay = self._next_time - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            self._next_time = time.monotonic() + self.min_interval
            try:
                req = Request(url, headers={"User-Agent": USER_AGENT})
                with urlopen(req, timeout=self.timeout) as resp:
                    return resp.read()
            except HTTPError as err:
                retry = err.code in {408, 429, 500, 502, 503, 504}
                if not retry or attempt == 2:
                    raise RuntimeError(f"HTTP {err.code} for {url}") from None
                backoff = err.headers.get("Retry-After", "")
                if backoff.isdecimal() and int(backoff) > 30:
                    raise RuntimeError(
                        f"HTTP {err.code}, Retry-After {backoff}s"
                    ) from None
                time.sleep(max(2**attempt, int(backoff) if backoff.isdecimal() else 0))
            except (URLError, TimeoutError, HTTPException):
                if attempt == 2:
                    raise RuntimeError(f"network request failed for {url}") from None
                time.sleep(2**attempt)
        raise RuntimeError(f"retries exhausted for {url}")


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
        return (
            int(parsed.select_one("#listCnt")["value"]),
            int(parsed.select_one("#curPage")["value"]),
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
            }
            continue
        if label != "현":
            continue
        existing = chosen_active.get(doc_id)
        if existing is None or int(row["listed_version"]) > int(
            existing["listed_version"]
        ):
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
    """Fetch confirmed repealed ordinances ('폐'/'한') from ELIS."""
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
        return (
            int(parsed.select_one("#listCnt")["value"]),
            int(parsed.select_one("#curPage")["value"]),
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
# Attachment Download & Magic-Byte-Aware Extraction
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


def _hwpx_to_markdown(data: bytes) -> str:
    blocks: list[str] = []
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        sections = sorted(n for n in zf.namelist() if re.match(r"Contents/section\d+\.xml$", n))
        for sec in sections:
            root = ET.fromstring(zf.read(sec))
            for top_p in root:
                if top_p.tag.split("}")[-1] != "p":
                    continue
                if any(el.tag.split("}")[-1] == "tbl" for el in top_p.iter()):
                    for el in top_p.iter():
                        if el.tag.split("}")[-1] != "tbl":
                            continue
                        rows_out = []
                        for tr in el:
                            if tr.tag.split("}")[-1] != "tr":
                                continue
                            row = []
                            for tc in tr:
                                if tc.tag.split("}")[-1] != "tc":
                                    continue
                                paras = [
                                    " ".join("".join(t.text or "" for t in p.iter() if t.tag.split("}")[-1] == "t").split())
                                    for p in tc.iter()
                                    if p.tag.split("}")[-1] == "p"
                                ]
                                row.append("<br>".join(x for x in paras if x).replace("|", "\\|"))
                            if row:
                                rows_out.append(row)
                        if rows_out:
                            w = max(len(r) for r in rows_out)
                            norm = [r + [""] * (w - len(r)) for r in rows_out]
                            blocks.append("\n".join([
                                "| " + " | ".join(norm[0]) + " |",
                                "| " + " | ".join(["---"] * w) + " |",
                                *["| " + " | ".join(r) + " |" for r in norm[1:]],
                            ]))
                else:
                    txt = " ".join("".join(t.text or "" for t in top_p.iter() if t.tag.split("}")[-1] == "t").split())
                    if txt:
                        blocks.append(txt)
    return "\n\n".join(blocks).strip()


def extract_attachment_markdown(filename: str, data: bytes) -> tuple[str, str, str]:
    ext = Path(filename).suffix.lower()
    if len(data) > MAX_ATTACHMENT_BYTES:
        return "oversized", "skipped", f"> 파일 크기({len(data):,} bytes)가 50MB 제한을 초과했습니다."
    if ext in IMAGE_EXTS:
        return "image", "binary_only", f"> 이미지 첨부파일입니다. 원본 파일(`{filename}`)을 참조하세요."
    if data[:4] == b"PK\x03\x04" and ext in {".hwp", ".hwpx"}:
        try:
            text = _hwpx_to_markdown(data)
            return "hwpx", ("ok" if text else "empty"), text
        except Exception as exc:
            return "hwpx", "failed", f"> HWPX 추출 실패: {exc}"
    if data[:17] == b"HWP Document File":
        return (
            "hwp3_legacy",
            "unsupported_legacy_hwp3",
            f"> 구형 HWP 3.0 포맷으로 자동 텍스트 추출이 지원되지 않습니다. 원본 파일(`{filename}`)을 참조하세요.",
        )
    if ext == ".txt":
        for enc in ("utf-8-sig", "cp949", "euc-kr"):
            try:
                text = data.decode(enc).replace("\r\n", "\n").replace("\r", "\n").strip()
                return "txt", ("ok" if text else "empty"), text
            except UnicodeDecodeError:
                continue
        text = data.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n").strip()
        return "txt", ("ok" if text else "empty"), text
    if ext == ".hwp":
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
    if ext == ".pdf":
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
    if ext in {".doc", ".docx", ".rtf"}:
        textutil = shutil.which("textutil")
        if textutil:
            with tempfile.TemporaryDirectory() as td:
                in_p = Path(td) / f"in{ext}"
                in_p.write_bytes(data)
                proc = subprocess.run([textutil, "-convert", "txt", "-stdout", str(in_p)], capture_output=True, text=True, timeout=20, check=False)
                text = (proc.stdout or "").replace("\r\n", "\n").strip()
                if proc.returncode == 0 and text:
                    return "textutil", "ok", text
    return "binary", "binary_only", f"> 바이너리 첨부파일입니다. 원본 파일(`{filename}`)을 참조하세요."


def fetch_attachment_zip(http: HttpClient, doc_id: str, ver: str, raw_html: bytes | None = None) -> bytes | None:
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
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for (a_id, a_ver, a_sn), label in calls:
            one_url = ATT_ONE_URL + "?" + urlencode({"alrNo": a_id, "histNo": a_ver, "attlistSn": a_sn})
            zf.writestr(sanitize_segment(f"{label}.bin"), http.get(one_url))
    return buf.getvalue()


def _sync_doc_attachments(
    repo_dir: Path,
    git_bin: str,
    doc: dict,
    zip_bytes: bytes | None,
) -> list[dict]:
    doc_dir = (repo_dir / doc["path"]).parent
    att_dir = doc_dir / "별표"
    if att_dir.exists():
        att_rel = att_dir.relative_to(repo_dir).as_posix()
        subprocess.run([git_bin, "rm", "-rf", "--quiet", "--ignore-unmatch", "--", att_rel], cwd=repo_dir, check=True)
        shutil.rmtree(att_dir, ignore_errors=True)
    if not zip_bytes:
        return []
    att_dir.mkdir(parents=True, exist_ok=True)
    used_names: dict[str, int] = {}
    used_md: set[str] = set()
    files_meta: list[dict] = []
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            raw_bytes = zf.read(info.filename)
            dec = _decode_zip_filename(info)
            cnt = used_names.get(dec, 0)
            used_names[dec] = cnt + 1
            p = Path(dec)
            fname = dec if cnt == 0 else f"{p.stem}_{cnt + 1}{p.suffix}"
            md_name = f"{Path(fname).stem}.md"
            if md_name in used_md:
                md_name = f"{Path(fname).stem}_{p.suffix.lstrip('.').lower() or 'file'}.md"
            used_md.add(md_name)
            extractor, status, body_text = extract_attachment_markdown(fname, raw_bytes)
            orig_path = att_dir / fname
            md_path = att_dir / md_name
            if len(raw_bytes) <= MAX_ATTACHMENT_BYTES:
                orig_path.write_bytes(raw_bytes)
            fm = "\n".join([
                "---",
                f"원본파일: {format_yaml_value(fname)}",
                f"원본_sha256: {format_yaml_value(digest(raw_bytes))}",
                f"파일크기: {len(raw_bytes)}",
                f"추출방식: {format_yaml_value(extractor)}",
                f"추출상태: {format_yaml_value(status)}",
                f"원문_자치법규: {format_yaml_value(doc['name'])}",
                f"elis_alr_no: {format_yaml_value(doc['id'])}",
                f"elis_hist_no: {format_yaml_value(doc['version'])}",
                "---",
            ])
            md_path.write_text(f"{fm}\n\n# {Path(fname).stem}\n\n{body_text.strip()}\n", encoding="utf-8")
            files_meta.append({
                "filename": fname,
                "original_path": orig_path.relative_to(repo_dir).as_posix() if len(raw_bytes) <= MAX_ATTACHMENT_BYTES else None,
                "markdown_path": md_path.relative_to(repo_dir).as_posix(),
                "size": len(raw_bytes),
                "sha256": digest(raw_bytes),
                "extractor": extractor,
                "status": status,
            })
    att_rel = att_dir.relative_to(repo_dir).as_posix()
    run_git(git_bin, ["add", "--", att_rel], cwd=repo_dir)
    return files_meta


def _has_operative_section(sections: list[str]) -> bool:
    return any(OPERATIVE_SECTION_RE.match(s) for s in sections)


def _fetch_doc_version(http: HttpClient, doc_id: str, version: str) -> tuple[bytes, dict]:
    url = body_url(doc_id, version)
    raw = http.get(url)
    info = {
        "url": url,
        "sha256": digest(raw),
        "retrieved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    return raw, info


def plan_sync_changes(
    index_data: dict,
    active_rows: list[dict],
    as_of: str,
    http: HttpClient,
    *,
    scheduled_rows: list[dict] | None = None,
    verify_hashes: bool = False,
    repealed_map: dict[str, dict] | None = None,
) -> dict:
    """Compare ELIS active rows against index.json; verify repeals before moving."""
    docs_by_id = {str(d["id"]): d for d in index_data.get("documents", [])}
    active_ids = {str(r["id"]) for r in active_rows}

    new_docs: list[dict] = []
    new_versions: list[dict] = []
    corrections: list[dict] = []
    unchanged = 0
    already_seen_cache: dict[tuple[str, str], tuple[bytes, dict]] = {}

    def get_version(doc_id: str, ver: str) -> tuple[bytes, dict]:
        key = (doc_id, ver)
        if key not in already_seen_cache:
            already_seen_cache[key] = _fetch_doc_version(http, doc_id, ver)
        return already_seen_cache[key]

    for row in active_rows:
        doc_id = str(row["id"])
        listed_ver = str(row["listed_version"])
        existing = docs_by_id.get(doc_id)

        if existing is not None and int(listed_ver) <= int(existing["version"]):
            if not verify_hashes:
                unchanged += 1
                continue
            cur_ver = str(existing["version"])
            raw, info = get_version(doc_id, cur_ver)
            html_changed = info["sha256"] != existing.get("sha256")
            zip_bytes: bytes | None = None
            att_changed = False
            if "## 별표·서식" in render_markdown(
                parse_elis_document(raw, row, info, cur_ver, as_of, is_current=True)
            ):
                zip_bytes = fetch_attachment_zip(http, doc_id, cur_ver, raw)
                if zip_bytes is not None:
                    prev_zip_sha = existing.get("attachments_zip_sha256")
                    if prev_zip_sha and digest(zip_bytes) != prev_zip_sha:
                        att_changed = True
            if not html_changed and not att_changed:
                unchanged += 1
                continue
            parsed = parse_elis_document(raw, row, info, cur_ver, as_of, is_current=True)
            parsed["_raw_html"] = raw
            parsed["_zip_bytes"] = zip_bytes
            parsed["_is_correction"] = True
            corrections.append(parsed)
            continue

        raw, info = get_version(doc_id, listed_ver)
        _title, meta, _body, history = extract_details(raw, doc_id)
        resolved_ver = listed_ver
        if eligible_version(meta, as_of) == "future":
            earlier = earlier_version(history, listed_ver, as_of)
            if earlier:
                raw, info = get_version(doc_id, earlier)
                _title, meta, _body, history = extract_details(raw, doc_id)
                resolved_ver = earlier

        if existing is not None and int(resolved_ver) <= int(existing["version"]):
            unchanged += 1
            continue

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
            v_raw, v_info = get_version(doc_id, ver)
            parsed = parse_elis_document(
                v_raw,
                row,
                v_info,
                ver,
                as_of,
                is_current=(ver == resolved_ver),
            )
            parsed["_raw_html"] = v_raw
            if ver == resolved_ver:
                parsed["_zip_bytes"] = (
                    fetch_attachment_zip(http, doc_id, ver, v_raw)
                    if "## 별표·서식" in render_markdown(parsed)
                    else None
                )
            else:
                parsed["_zip_bytes"] = None
            new_versions.append(parsed)
            if existing is None and ver == resolved_ver:
                new_docs.append(parsed)

    # Verify missing IDs against ELIS repealed list before moving to 폐지/.
    missing_ids = [doc_id for doc_id in sorted(docs_by_id) if doc_id not in active_ids]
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
            rep_ver = str(rep_row["listed_version"])
            rep_raw, rep_info = get_version(doc_id, rep_ver)
            rep_doc = parse_elis_document(
                rep_raw, rep_row, rep_info, rep_ver, as_of, is_current=True
            )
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
                }
            )

    return {
        "as_of": as_of,
        "unchanged": unchanged,
        "new_docs": new_docs,
        "new_versions": new_versions,
        "corrections": corrections,
        "confirmed_repeals": confirmed_repeals,
        "unverified_missing": unverified_missing,
        "scheduled_versions": scheduled_rows if scheduled_rows is not None else index_data.get("scheduled_versions", []),
        "verify_hashes": verify_hashes,
    }


def _order_events(docs: list[dict]) -> list[dict]:
    by_id: dict[str, list[dict]] = defaultdict(list)
    for doc in docs:
        by_id[str(doc["id"])].append(dict(doc))
    enriched: list[dict] = []
    for group in by_id.values():
        group.sort(key=lambda d: int(d["version"]))
        next_d = group[-1]["promulgated"] or "1970-01-01"
        next_n = (
            int(group[-1]["number"])
            if (group[-1]["number"] or "").isdigit()
            else 0
        )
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
    enriched.sort(
        key=lambda d: (
            d["_sort_date"],
            d["_sort_num"],
            str(d["id"]),
            int(d["version"]),
        )
    )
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


def _commit_with_date(
    git_bin: str,
    repo_dir: Path,
    message: str,
    iso_date: str | None,
) -> None:
    ts = kst_iso_timestamp(iso_date)
    env = dict(os.environ)
    env["GIT_AUTHOR_DATE"] = ts
    env["GIT_COMMITTER_DATE"] = ts
    env["GIT_AUTHOR_NAME"] = GIT_AUTHOR_NAME
    env["GIT_AUTHOR_EMAIL"] = GIT_AUTHOR_EMAIL
    env["GIT_COMMITTER_NAME"] = GIT_AUTHOR_NAME
    env["GIT_COMMITTER_EMAIL"] = GIT_AUTHOR_EMAIL
    run_git(git_bin, ["commit", "-m", message], cwd=repo_dir, env=env)


def _recompute_attachments_summary(entries: list[dict]) -> dict:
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
        "docs_with_attachments": docs_cnt,
        "total_files": total_files,
        "total_bytes": total_bytes,
        "by_extractor_status": {f"{k[0]}:{k[1]}": v for k, v in sorted(stats.items())},
    }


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
    as_of = plan["as_of"]

    result = {
        "as_of": as_of,
        "dry_run": dry_run,
        "verify_hashes": bool(plan.get("verify_hashes", False)),
        "unchanged": plan["unchanged"],
        "new_versions_count": len(new_versions),
        "corrections_count": len(corrections),
        "removals_count": len(confirmed_repeals),
        "unverified_missing_count": len(unverified_missing),
        "renames_count": 0,
        "scheduled_count": len(plan.get("scheduled_versions", [])),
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
    }
    if dry_run or (not new_versions and not corrections and not confirmed_repeals):
        return result

    git_bin = git_bin or resolve_git_bin()
    repo_dir = Path(repo_dir)
    docs_by_id = {str(d["id"]): dict(d) for d in index_data.get("documents", [])}
    active_id_by_path = {d["path"]: str(d["id"]) for d in docs_by_id.values()}
    total_renames = int(index_data.get("total_renames", 0))
    institution = index_data.get("institution", "경기도 성남시")

    all_updates = _order_events(new_versions) + corrections
    for doc in all_updates:
        doc_id = str(doc["id"])
        is_corr = bool(doc.get("_is_correction"))
        new_path = doc_relpath(doc)
        occupant = active_id_by_path.get(new_path)
        if occupant is not None and occupant != doc_id:
            raise ValueError(
                f"sync path collision at {new_path}: {occupant} vs {doc_id}"
            )

        existing = docs_by_id.get(doc_id)
        old_path = existing["path"] if existing is not None else None
        previous_path: str | None = None
        if old_path is not None and old_path != new_path:
            old_file = repo_dir / old_path
            old_att_dir = old_file.parent / "별표"
            run_git(git_bin, ["rm", "--quiet", "--", old_path], cwd=repo_dir)
            if old_att_dir.exists():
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

        target = repo_dir / new_path
        target.parent.mkdir(parents=True, exist_ok=True)
        md_text = render_markdown(doc)
        target.write_text(md_text, encoding="utf-8")
        run_git(git_bin, ["add", "--", new_path], cwd=repo_dir)

        zip_bytes = doc.get("_zip_bytes")
        att_meta = list(existing.get("attachments", [])) if existing else []
        zip_sha = existing.get("attachments_zip_sha256") if existing else None
        if zip_bytes is not None:
            att_meta = _sync_doc_attachments(repo_dir, git_bin, {**doc, "path": new_path}, zip_bytes)
            zip_sha = digest(zip_bytes)
        elif "## 별표·서식" not in md_text:
            att_dir = target.parent / "별표"
            if att_dir.exists():
                att_rel = att_dir.relative_to(repo_dir).as_posix()
                subprocess.run(
                    [git_bin, "rm", "-rf", "--quiet", "--ignore-unmatch", "--", att_rel],
                    cwd=repo_dir,
                    check=True,
                )
                shutil.rmtree(att_dir, ignore_errors=True)
            att_meta = []
            zip_sha = None

        commit_doc = dict(doc)
        if is_corr:
            commit_doc["change"] = "원문정정·첨부갱신"
        _commit_with_date(
            git_bin,
            repo_dir,
            _format_commit_message(commit_doc, previous_path=previous_path),
            as_of if is_corr else (doc["promulgated"] or doc.get("_sort_date") or as_of),
        )

        active_id_by_path[new_path] = doc_id
        prev_versions = list(existing.get("versions", [])) if existing else []
        if not is_corr:
            prev_versions.append(
                {
                    "version": doc["version"],
                    "name": doc["name"],
                    "official_kind": doc["official_kind"],
                    "promulgated": doc["promulgated"],
                    "effective": doc["effective"],
                    "number": doc["number"],
                    "change": doc["change"],
                    "status": doc["status"],
                    "sha256": doc["sha256"],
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
            "history_count": doc["history_count"],
            "exported_versions": len(prev_versions),
            "sha256": doc["sha256"],
            "source_url": doc["source_url"],
            "path": new_path,
            "versions": prev_versions,
        }
        if att_meta:
            new_entry["attachments"] = att_meta
        if zip_sha:
            new_entry["attachments_zip_sha256"] = zip_sha
        docs_by_id[doc_id] = new_entry

    # Preserve repealed metadata across syncs.
    repealed_docs = list(index_data.get("repealed_documents", []))
    repealed_by_id = {str(d["id"]): d for d in repealed_docs}
    repealed_total_versions = int(
        index_data.get(
            "repealed_total_versions",
            sum(len(d.get("versions", [])) for d in repealed_docs),
        )
    )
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
        if rep_doc is not None and not _has_operative_section(rep_doc["sections"]) and prev_md:
            body_start = prev_md.find("\n---\n", 4)
            prev_body = prev_md[body_start + 5 :] if body_start >= 0 else ""
            # Strip H1 line and trailing 별표·서식 section.
            prev_body = re.sub(r"^\s*#\s+[^\n]+\n*", "", prev_body)
            prev_body = re.split(r"\n##\s+별표·서식", prev_body, maxsplit=1)[0].strip()
            note = (
                f"> 폐지 전 최종 본문(v{existing_doc['version'] if existing_doc else '?'})을 "
                f"보존하고, 하단에 폐지 부칙(v{rep_doc['version']})을 병합했습니다."
            )
            merged = dict(rep_doc)
            merged["sections"] = [note, prev_body] + list(rep_doc["sections"]) if prev_body else list(rep_doc["sections"])
            md_text = render_markdown(merged)
        elif rep_doc is not None:
            md_text = render_markdown(rep_doc)
        else:
            md_text = re.sub(r"(?m)^상태:\s*.*$", "상태: '폐지'", prev_md, count=1)

        run_git(git_bin, ["rm", "--quiet", "--", rem_path], cwd=repo_dir)
        dest_file.write_text(md_text, encoding="utf-8")
        run_git(git_bin, ["add", "--", dest_rel], cwd=repo_dir)

        if old_att_dir.exists():
            dest_att_dir = dest_file.parent / "별표"
            shutil.copytree(old_att_dir, dest_att_dir, dirs_exist_ok=True)
            old_att_rel = old_att_dir.relative_to(repo_dir).as_posix()
            subprocess.run(
                [git_bin, "rm", "-rf", "--quiet", "--ignore-unmatch", "--", old_att_rel],
                cwd=repo_dir,
                check=True,
            )
            shutil.rmtree(old_att_dir, ignore_errors=True)
            run_git(git_bin, ["add", "--", dest_att_dir.relative_to(repo_dir).as_posix()], cwd=repo_dir)

        _remove_empty_parents(old_file, repo_dir)
        active_id_by_path.pop(rem_path, None)
        docs_by_id.pop(rem_id, None)

        if existing_doc is not None:
            moved_entry = dict(existing_doc)
            moved_entry["status"] = "폐지"
            moved_entry["path"] = dest_rel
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
                    "version": rep_doc["version"],
                    "name": rep_doc["name"],
                    "official_kind": rep_doc["official_kind"],
                    "promulgated": rep_doc["promulgated"],
                    "effective": rep_doc["effective"],
                    "number": rep_doc["number"],
                    "change": rep_doc["change"],
                    "status": "폐지",
                    "sha256": rep_doc["sha256"],
                    "source_url": rep_doc["source_url"],
                    "path": dest_rel,
                    "previous_path": rem_path,
                })
                repealed_total_versions += len(vers)
            moved_entry["versions"] = vers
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

    entries = sorted(docs_by_id.values(), key=lambda d: (d["path"], str(d["id"])))
    counts_by_kind = _ordered_kind_counts(Counter(d["official_kind"] for d in entries))
    ver_counter = Counter()
    total_versions = 0
    for d in entries:
        for v in d.get("versions", []):
            ver_counter[v["official_kind"]] += 1
            total_versions += 1
    version_counts_by_kind = _ordered_kind_counts(ver_counter)
    att_summary = _recompute_attachments_summary(entries)

    updated_index = {
        "mode": "history",
        "as_of": as_of,
        "institution": institution,
        "total_documents": len(entries),
        "total_versions": total_versions,
        "total_renames": total_renames,
        "counts_by_kind": counts_by_kind,
        "version_counts_by_kind": version_counts_by_kind,
        "documents": entries,
        "attachments_summary": att_summary,
        "scheduled_versions": plan.get("scheduled_versions", []),
    }
    rep_list = sorted(repealed_by_id.values(), key=lambda d: (d["path"], str(d["id"])))
    rep_counts = _ordered_kind_counts(Counter(d["official_kind"] for d in rep_list))
    if rep_list:
        updated_index["repealed_documents_count"] = len(rep_list)
        updated_index["repealed_total_versions"] = repealed_total_versions
        updated_index["repealed_total_renames"] = repealed_total_renames
        updated_index["repealed_counts_by_kind"] = rep_counts
        updated_index["repealed_documents"] = rep_list

    (repo_dir / "index.json").write_text(
        json.dumps(updated_index, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (repo_dir / "README.md").write_text(
        render_history_readme(
            as_of=as_of,
            institution=institution,
            total_documents=len(entries),
            total_versions=total_versions,
            total_renames=total_renames,
            counts_by_kind=counts_by_kind,
            version_counts_by_kind=version_counts_by_kind,
            repealed_documents_count=len(rep_list),
            repealed_total_versions=repealed_total_versions,
            repealed_counts_by_kind=rep_counts,
            attachments_summary=att_summary,
        ),
        encoding="utf-8",
    )
    run_git(git_bin, ["add", "--", "index.json", "README.md"], cwd=repo_dir)
    _commit_with_date(
        git_bin,
        repo_dir,
        f"chore: {as_of} 기준 성남시 자치법규 동기화 인덱스 및 README 갱신",
        as_of,
    )
    result["committed"] = True
    return result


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
        f"| 제명·분류 변경 | {result['renames_count']}건 |",
        f"| 폐지 확인·이동 | {result['removals_count']}건 |",
        f"| 미확인 목록 누락(보류) | {result.get('unverified_missing_count', 0)}건 |",
        f"| 시행 예정(`예`) 추적 | {result.get('scheduled_count', 0)}건 |",
        f"| 커밋 반영 여부 | {'예' if result['committed'] else '아니오'} |",
    ]
    if result["new_versions"]:
        lines.extend(["", "### 신규·개정 판본"])
        for v in result["new_versions"][:30]:
            lines.append(
                f"- `{v['official_kind']}` **{v['name']}** (v{v['version']}, {v['promulgated'] or '일자미상'}, {v['change'] or '현행'})"
            )
    if result.get("unverified_missing"):
        lines.extend(["", "### 미확인 목록 누락 (자동 폐지 보류)"])
        for u in result["unverified_missing"][:30]:
            lines.append(f"- `{u['official_kind']}` **{u['name']}** (`{u['id']}` — {u['reason']})")
    if result["removals"]:
        lines.extend(["", "### 폐지 확인·이동"])
        for r in result["removals"][:30]:
            lines.append(f"- `{r['official_kind']}` **{r['name']}** (`{r['path']}`)")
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
    parser = argparse.ArgumentParser(
        description="Incremental ELIS sync for Seongnam-si ordinances."
    )
    parser.add_argument("--repo-dir", type=Path, default=Path("."))
    parser.add_argument("--as-of", default=None)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--verify-hashes", action="store_true")
    parser.add_argument("--interval", type=float, default=0.35)
    parser.add_argument("--summary-file", type=Path, default=None)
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
        )
        result = apply_sync_commits(
            repo_dir, index_data, plan, dry_run=args.dry_run
        )
        summary_md = format_markdown_summary(result)
        _write_summary(summary_md, args.summary_file)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (ValueError, RuntimeError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
