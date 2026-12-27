#!/usr/bin/env python3
"""Self-contained incremental ELIS syncer for 경기도 성남시 자치법규."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timezone
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup, Comment, NavigableString

ELIS = "https://www.elis.go.kr"
LIST_URL = ELIS + "/alrpop/locgovAlrPopup?ctpvCd=41&sggCd=130"
SEARCH_URL = ELIS + "/locgovalr/locgovSeAlrList"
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
) -> str:
    rows = []
    for kind in ALL_KINDS:
        rows.append(
            f"| {kind} | {counts_by_kind.get(kind, 0)}건 | {version_counts_by_kind.get(kind, 0)}판본 |"
        )
    for kind in sorted(set(counts_by_kind) | set(version_counts_by_kind)):
        if kind not in ALL_KINDS:
            rows.append(
                f"| {kind} | {counts_by_kind.get(kind, 0)}건 | {version_counts_by_kind.get(kind, 0)}판본 |"
            )
    table = "\n".join(rows)
    return f"""# {institution} 자치법규 ({as_of} 기준 전체 연혁)

`legalize-kr/ordinance-kr` 호환 경로 규칙으로 정리한 {institution} 자치법규 저장소입니다.
현행 자치법규 **{total_documents}건**의 전체 개정 연혁(**{total_versions}개 판본**, 제명·분류 변경 추적 **{total_renames}건**)을 공포일자 기준 Git 커밋으로 기록했습니다.

## 수록 현황

| 자치법규 종류 | 현행 건수 | 연혁 판본 수 |
| :--- | ---: | ---: |
{table}
| **합계** | **{total_documents}건** | **{total_versions}판본** |

## 디렉토리 구조

```text
경기도/성남시/{{자치법규종류}}/{{자치법규명}}/본문.md
```

- `자치법규종류`: `조례`, `규칙`, `의회규칙`, `훈령`, `예규` (ELIS 본문 헤더 기준 분류)
- 제명 개정이나 분류 변경 시 이전 경로 삭제(`D`)와 새 경로 추가(`M`)를 동일 커밋에 기록해 `git log --follow` 및 `git diff -M`으로 연혁을 추적할 수 있습니다.
- 각 Git 커밋 일자는 실제 공포일자(KST 09:00)를 기준으로 기록됩니다. (1970-01-01 이전 공포일은 Git 호환을 위해 커밋 타임스탬프를 1970-01-01로 보정하며, 실제 공포일자는 YAML Frontmatter와 커밋 메시지에 보존합니다.)

## 메타데이터 (YAML Frontmatter)

- `자치법규명`, `자치법규종류`, `지자체기관명`, `소관부서`
- `공포일자`, `공포번호`, `시행일자`, `제개정구분`, `상태`, `기준일`
- `elis_alr_no`, `elis_hist_no`, `연혁건수`, `원문_sha256`, `출처`

## 자동 동기화 및 PR 검증 (GitHub Actions)

- **일일 ELIS 동기화** (`.github/workflows/sync-elis.yml`): 매일 KST 09:00(UTC 00:00) 및 수동 실행(`workflow_dispatch`)으로 `tools/sync_elis.py`를 실행합니다. 신규·개정 판본(중간 연혁 포함)과 제명 변경·폐지 항목을 공포일자 커밋으로 증분 반영합니다.
- **PR 검증 CI** (`.github/workflows/pr-check.yml`): `main` 대상 PR에서 `tools/check_pr.py`가 Frontmatter·경로·제목 정합성, 조문 번호 중복 및 항(`①②③...`) 순서, 내부 인용 및 성남시 자치법규 간 교차 인용을 자동 검사합니다.

```bash
# 로컬 증분 동기화 미리보기
python tools/sync_elis.py --dry-run

# 전체 자치법규 구조·인용 검사
python tools/check_pr.py --all
```

## 활용 예시

```bash
# 최근 공포된 제·개정 커밋 확인
git log -n 20 --oneline

# 특정 자치법규의 제명 변경 포함 전체 연혁 추적
git log --follow --oneline -- "경기도/성남시/조례/성남시 의정동우회 설치 및 육성 조례/본문.md"

# 직전 판본과 신구법 비교 (이름 변경 감지 포함)
git diff -M HEAD~2 HEAD~1

# 기준일 스냅샷 태그
git checkout as-of-2026-12-19
```

## 출처 및 참고

- 원천 데이터: 행정안전부 자치법규정보시스템(ELIS) 공개 본문 및 연혁 (`https://www.elis.go.kr`)
- 장기 참조 시에는 커밋 해시 대신 `(elis_alr_no, elis_hist_no, 원문_sha256)` 조합과 릴리스 태그(`as-of-2026-12-19`)를 사용하세요.
- 본 저장소는 현행 자치법규의 과거 개정 연혁을 포함하며, 폐지된 별도 자치법규는 현재 ELIS 현행 목록 기준 밖으로 제외되어 있습니다.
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


def fetch_elis_inventory(http: HttpClient) -> list[dict]:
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

    chosen: dict[str, dict] = {}
    for row in list(listed.values()) + search_only:
        if row.get("listed_label") != "현":
            continue
        if row.get("kind") not in ALL_KINDS:
            continue
        doc_id = str(row["id"])
        existing = chosen.get(doc_id)
        if existing is None or int(row["listed_version"]) > int(
            existing["listed_version"]
        ):
            chosen[doc_id] = row

    active_rows = sorted(
        chosen.values(), key=lambda r: (str(r["id"]), int(r["listed_version"]))
    )
    if len(active_rows) < MIN_ACTIVE_ROWS_GUARD:
        raise RuntimeError(
            f"ELIS active row count too low ({len(active_rows)} < {MIN_ACTIVE_ROWS_GUARD}); aborting"
        )
    return active_rows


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
) -> dict:
    """Compare current ELIS active rows against index.json and fetch only changed docs."""
    docs_by_id = {str(d["id"]): d for d in index_data.get("documents", [])}
    active_ids = {str(r["id"]) for r in active_rows}

    new_docs: list[dict] = []
    new_versions: list[dict] = []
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
            unchanged += 1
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
            new_versions.append(parsed)
            if existing is None and ver == resolved_ver:
                new_docs.append(parsed)

    removals = [
        {
            "id": doc_id,
            "name": existing["name"],
            "official_kind": existing["official_kind"],
            "path": existing["path"],
        }
        for doc_id, existing in sorted(docs_by_id.items())
        if doc_id not in active_ids
    ]

    return {
        "as_of": as_of,
        "unchanged": unchanged,
        "new_docs": new_docs,
        "new_versions": new_versions,
        "removals": removals,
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


def apply_sync_commits(
    repo_dir: Path,
    index_data: dict,
    plan: dict,
    *,
    dry_run: bool = False,
    git_bin: str | None = None,
) -> dict:
    new_versions = plan["new_versions"]
    removals = plan["removals"]
    as_of = plan["as_of"]

    result = {
        "as_of": as_of,
        "dry_run": dry_run,
        "unchanged": plan["unchanged"],
        "new_versions_count": len(new_versions),
        "removals_count": len(removals),
        "renames_count": 0,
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
        "removals": removals,
    }
    if dry_run or (not new_versions and not removals):
        return result

    git_bin = git_bin or resolve_git_bin()
    repo_dir = Path(repo_dir)
    docs_by_id = {str(d["id"]): dict(d) for d in index_data.get("documents", [])}
    active_id_by_path = {d["path"]: str(d["id"]) for d in docs_by_id.values()}
    total_renames = int(index_data.get("total_renames", 0))
    institution = index_data.get("institution", "경기도 성남시")

    events = _order_events(new_versions)
    for doc in events:
        doc_id = str(doc["id"])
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
            run_git(git_bin, ["rm", "--quiet", "--", old_path], cwd=repo_dir)
            _remove_empty_parents(repo_dir / old_path, repo_dir)
            active_id_by_path.pop(old_path, None)
            previous_path = old_path
            total_renames += 1
            result["renames_count"] += 1

        target = repo_dir / new_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(render_markdown(doc), encoding="utf-8")
        run_git(git_bin, ["add", "--", new_path], cwd=repo_dir)
        _commit_with_date(
            git_bin,
            repo_dir,
            _format_commit_message(doc, previous_path=previous_path),
            doc["promulgated"] or doc["_sort_date"],
        )

        active_id_by_path[new_path] = doc_id
        prev_versions = list(existing.get("versions", [])) if existing else []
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
        docs_by_id[doc_id] = {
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

    # Preserve repealed metadata & attachment summary across syncs.
    repealed_docs = list(index_data.get("repealed_documents", []))
    repealed_by_id = {str(d["id"]): d for d in repealed_docs}
    repealed_counts = Counter(d["official_kind"] for d in repealed_docs)
    repealed_total_versions = int(index_data.get("repealed_total_versions", sum(len(d.get("versions", [])) for d in repealed_docs)))
    repealed_total_renames = int(index_data.get("repealed_total_renames", 0))
    attachments_summary = index_data.get("attachments_summary")

    for rem in removals:
        rem_id = str(rem["id"])
        rem_path = rem["path"]
        existing_doc = docs_by_id.get(rem_id)
        old_file = repo_dir / rem_path
        kind_seg = sanitize_segment(rem["official_kind"])
        name_seg = sanitize_segment(rem["name"])
        dest_rel = f"경기도/성남시/폐지/{kind_seg}/{name_seg}/본문.md"
        if (repo_dir / dest_rel).exists():
            dest_rel = f"경기도/성남시/폐지/{kind_seg}/{name_seg} ({rem_id})/본문.md"

        md_text = old_file.read_text(encoding="utf-8") if old_file.is_file() else ""
        md_text = re.sub(r"(?m)^상태:\s*.*$", "상태: '폐지'", md_text, count=1)
        run_git(git_bin, ["rm", "--quiet", "--", rem_path], cwd=repo_dir)
        _remove_empty_parents(old_file, repo_dir)
        dest_file = repo_dir / dest_rel
        dest_file.parent.mkdir(parents=True, exist_ok=True)
        dest_file.write_text(md_text, encoding="utf-8")
        run_git(git_bin, ["add", "--", dest_rel], cwd=repo_dir)

        active_id_by_path.pop(rem_path, None)
        docs_by_id.pop(rem_id, None)
        if existing_doc is not None:
            moved_entry = dict(existing_doc)
            moved_entry["status"] = "폐지"
            moved_entry["path"] = dest_rel
            repealed_by_id[rem_id] = moved_entry
            repealed_counts[rem["official_kind"]] += 1
        msg = "\n".join(
            [
                f"폐지/{rem['official_kind']}: {rem['name']} (폐지·목록제외)",
                "",
                f"기준일: {as_of}",
                f"ELIS ID: {rem_id}",
                f"이전경로: {rem_path}",
            ]
        )
        _commit_with_date(git_bin, repo_dir, msg, as_of)

    entries = sorted(
        docs_by_id.values(), key=lambda d: (d["path"], str(d["id"]))
    )
    counts_by_kind = _ordered_kind_counts(
        Counter(d["official_kind"] for d in entries)
    )
    ver_counter = Counter()
    total_versions = 0
    for d in entries:
        for v in d.get("versions", []):
            ver_counter[v["official_kind"]] += 1
            total_versions += 1
    version_counts_by_kind = _ordered_kind_counts(ver_counter)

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
    }
    if repealed_by_id:
        rep_list = sorted(repealed_by_id.values(), key=lambda d: (d["path"], str(d["id"])))
        updated_index["repealed_documents_count"] = len(rep_list)
        updated_index["repealed_total_versions"] = repealed_total_versions
        updated_index["repealed_total_renames"] = repealed_total_renames
        updated_index["repealed_counts_by_kind"] = _ordered_kind_counts(
            Counter(d["official_kind"] for d in rep_list)
        )
        updated_index["repealed_documents"] = rep_list
    if attachments_summary is not None:
        updated_index["attachments_summary"] = attachments_summary
    (repo_dir / "index.json").write_text(
        json.dumps(updated_index, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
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
        f"| 제명·분류 변경 | {result['renames_count']}건 |",
        f"| 폐지·목록 제외 | {result['removals_count']}건 |",
        f"| 커밋 반영 여부 | {'예' if result['committed'] else '아니오'} |",
    ]
    if result["new_versions"]:
        lines.extend(["", "### 신규·개정 판본"])
        for v in result["new_versions"][:30]:
            lines.append(
                f"- `{v['official_kind']}` **{v['name']}** (v{v['version']}, {v['promulgated'] or '일자미상'}, {v['change'] or '현행'})"
            )
        if len(result["new_versions"]) > 30:
            lines.append(f"- … 외 {len(result['new_versions']) - 30}건")
    if result["removals"]:
        lines.extend(["", "### 폐지·목록 제외"])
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
    parser.add_argument("--interval", type=float, default=0.35)
    parser.add_argument("--summary-file", type=Path, default=None)
    args = parser.parse_args()

    as_of = args.as_of or today_kst()
    date.fromisoformat(as_of)

    try:
        repo_dir = args.repo_dir.resolve()
        index_data = json.loads((repo_dir / "index.json").read_text(encoding="utf-8"))
        http = HttpClient(min_interval=args.interval)
        active_rows = fetch_elis_inventory(http)
        plan = plan_sync_changes(index_data, active_rows, as_of, http)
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
