#!/usr/bin/env python3
"""Self-contained PR and corpus validator for 경기도 성남시 자치법규 (v2).

NOTE: This validator provides lightweight structural & citation checks for PRs.
It does NOT replace SNLaw's raw-HTML-anchored Lean 4 formal verification pipeline.
Warnings/HOLDs are review signals, not authoritative legal conclusions.
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

REQUIRED_KEYS = (
    "자치법규명",
    "자치법규종류",
    "지자체기관명",
    "소관부서",
    "공포일자",
    "공포번호",
    "시행일자",
    "제개정구분",
    "상태",
    "기준일",
    "elis_alr_no",
    "elis_hist_no",
    "연혁건수",
    "원문_sha256",
    "출처",
)
VALID_KINDS = {"조례", "규칙", "의회규칙", "훈령", "예규"}
DATE_KEYS = ("공포일자", "시행일자", "기준일")
ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
ARTICLE_HEAD_RE = re.compile(
    r"^#{2,3}\s+제\s*(\d+)\s*조(?:\s*의\s*(\d+))?(?:\([^)]*\))?\s*$"
)
DEL_MARKER_RE = re.compile(
    r"^\s*(?:[<〈〔\[(]\s*)?(?:본(?:조|항|호|목)\s*)?삭\s*제"
)
ITEM_DEL_RE = re.compile(
    r"^(?:[<〈〔\[(]\s*)?(?:본호\s*)?삭\s*제(?:\s*[<〈\[]?\s*[\d.,\-]+)*\s*[>〉〕\])]?\.?\s*$"
)
PARAGRAPH_CHARS = "①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳㉑㉒㉓㉔㉕㉖㉗㉘㉙㉚㉛㉜㉝㉞㉟"
PARAGRAPH_START_RE = re.compile(rf"^\s*([{PARAGRAPH_CHARS}])")
ITEM_START_RE = re.compile(r"^\s*(\d+)(?:\s*(?:의|-)\s*(\d+))?\.\s*(.*)$")
EDITORIAL_RE = re.compile(r"<[^<>]*>|\[[^\]]*\]")
CROSS_TITLE_RE = re.compile(r"「\s*(성남시[^」]+?)\s*」")
LAW_TITLE_SUFFIX_RE = re.compile(
    r"(?:조례|규칙|규정|지침|강령|헌장|훈령|예규|세칙)$"
)
CROSS_REF_RE = re.compile(
    r"「\s*(성남시[^」]+?)\s*」\s*제\s*(\d+)\s*조(?:\s*의\s*(\d+))?"
    r"(?:\s*제\s*(\d+)\s*항)?(?:\s*제\s*(\d+)\s*호(?:\s*의\s*(\d+))?)?"
)
INTERNAL_RANGE_RE = re.compile(
    r"제\s*(\d+)\s*조(?:\s*의\s*(\d+))?\s*(?:부터|~|∼)\s*제\s*(\d+)\s*조(?:\s*의\s*(\d+))?(?:\s*까지)?"
)
INTERNAL_CITE_RE = re.compile(
    r"(?:(?P<prefix>[가-힣]{1,6})\s+)?제\s*(?P<art>\d+)\s*조(?:\s*의\s*(?P<sub>\d+))?"
    r"(?:\s*제\s*(?P<para>\d+)\s*항)?(?:\s*제\s*(?P<item>\d+)\s*호(?:\s*의\s*(?P<item_sub>\d+))?)?"
)
EXTERNAL_PREFIX_TOKENS = {
    "법",
    "영",
    "규칙",
    "조례",
    "시행령",
    "시행규칙",
    "법령",
    "헌법",
    "부칙",
    "조례안",
    "원안",
    "별표",
    "종전",
    "구",
}
EXTERNAL_CTX_RE = re.compile(
    r"(?:(?:같은|해당|그|동)\s*)?(?:법|영|규칙|조례|시행령|시행규칙|법령|헌법)\s*$"
)
GIT_BIN_FALLBACK = "/Library/Developer/CommandLineTools/usr/bin/git"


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
                [candidate, "--version"], capture_output=True, text=True, check=False
            )
        except OSError:
            continue
        if proc.returncode == 0:
            return candidate
    raise RuntimeError("no working git executable found")


def title_key(name: str) -> str:
    return re.sub(r"\s+|[ㆍ·]", "", name)


def format_art(key: tuple[int, int]) -> str:
    return f"제{key[0]}조의{key[1]}" if key[1] else f"제{key[0]}조"


def format_item(key: tuple[int, int]) -> str:
    return f"제{key[0]}호의{key[1]}" if key[1] else f"제{key[0]}호"


def parse_frontmatter(text: str) -> tuple[dict[str, str | None] | None, str, str | None]:
    if not text.startswith("---\n"):
        return None, text, "YAML frontmatter 시작(`---`)이 없습니다."
    end = text.find("\n---\n", 4)
    if end < 0:
        return None, text, "YAML frontmatter 종료(`---`)가 없습니다."
    block = text[4:end]
    body = text[end + 5 :]
    meta: dict[str, str | None] = {}
    for raw_line in block.splitlines():
        if not raw_line.strip():
            continue
        if ":" not in raw_line:
            return None, body, f"잘못된 frontmatter 줄: `{raw_line}`"
        key, value = raw_line.split(":", 1)
        key = key.strip()
        value = value.strip()
        if value == "null":
            meta[key] = None
        elif len(value) >= 2 and value[0] == "'" and value[-1] == "'":
            meta[key] = value[1:-1].replace("''", "'")
        elif len(value) >= 2 and value[0] == '"' and value[-1] == '"':
            meta[key] = value[1:-1]
        else:
            meta[key] = value
    return meta, body, None


@dataclass
class ProvisionIndex:
    path: str
    name: str
    active_articles: set[tuple[int, int]] = field(default_factory=set)
    deleted_articles: set[tuple[int, int]] = field(default_factory=set)
    duplicate_articles: Counter = field(default_factory=Counter)
    paragraphs_by_article: dict[tuple[int, int], list[int]] = field(default_factory=dict)
    items_by_scope: dict[tuple[int, int, int], set[tuple[int, int]]] = field(default_factory=dict)
    deleted_items_by_scope: dict[tuple[int, int, int], set[tuple[int, int]]] = field(default_factory=dict)
    items_by_article: dict[tuple[int, int], set[tuple[int, int]]] = field(default_factory=dict)
    deleted_items_by_article: dict[tuple[int, int], set[tuple[int, int]]] = field(default_factory=dict)
    main_body: str = ""


def parse_provisions(relpath: str, name: str, body: str) -> ProvisionIndex:
    idx = ProvisionIndex(path=relpath, name=name)
    main_body = re.split(r"\n##\s+(?:부칙|별표·서식)", body, maxsplit=1)[0]
    idx.main_body = main_body
    lines = main_body.splitlines()

    seen_active: Counter = Counter()
    current_art: tuple[int, int] | None = None
    current_para = 0
    current_is_deleted = False

    for i, line in enumerate(lines):
        m = ARTICLE_HEAD_RE.match(line)
        if m:
            key = (int(m.group(1)), int(m.group(2) or 0))
            next_line = lines[i + 1] if i + 1 < len(lines) else ""
            current_art = key
            current_para = 0
            if DEL_MARKER_RE.match(next_line):
                current_is_deleted = True
                idx.deleted_articles.add(key)
            else:
                current_is_deleted = False
                seen_active[key] += 1
                idx.active_articles.add(key)
                idx.paragraphs_by_article.setdefault(key, [])
                idx.items_by_article.setdefault(key, set())
                idx.deleted_items_by_article.setdefault(key, set())
            continue
        if current_art is None or current_is_deleted:
            continue
        pm = PARAGRAPH_START_RE.match(line)
        if pm:
            pnum = PARAGRAPH_CHARS.index(pm.group(1)) + 1
            current_para = pnum
            idx.paragraphs_by_article[current_art].append(pnum)
            continue
        im = ITEM_START_RE.match(line)
        if im:
            item_key = (int(im.group(1)), int(im.group(2) or 0))
            rest = im.group(3).strip()
            projected = EDITORIAL_RE.sub("", rest).strip()
            scope = (current_art[0], current_art[1], current_para)
            if ITEM_DEL_RE.fullmatch(rest) or (not projected and "삭제" in rest):
                idx.deleted_items_by_scope.setdefault(scope, set()).add(item_key)
                idx.deleted_items_by_article.setdefault(current_art, set()).add(item_key)
            else:
                idx.items_by_scope.setdefault(scope, set()).add(item_key)
                idx.items_by_article.setdefault(current_art, set()).add(item_key)

    idx.duplicate_articles = Counter({k: c for k, c in seen_active.items() if c > 1})
    return idx


def load_corpus_provisions(repo_dir: Path) -> dict[str, ProvisionIndex]:
    corpus: dict[str, ProvisionIndex] = {}
    root = repo_dir / "경기도" / "성남시"
    if not root.exists():
        return corpus
    for path in sorted(root.rglob("본문.md")):
        relpath = path.relative_to(repo_dir).as_posix()
        if relpath.startswith("경기도/성남시/폐지/"):
            continue
        text = path.read_text(encoding="utf-8")
        meta, body, err = parse_frontmatter(text)
        if err or not meta or not meta.get("자치법규명"):
            continue
        name = meta["자치법규명"]
        corpus[title_key(name)] = parse_provisions(relpath, name, body)
    return corpus


def load_repealed_provisions(repo_dir: Path) -> dict[str, ProvisionIndex]:
    repealed: dict[str, ProvisionIndex] = {}
    root = repo_dir / "경기도" / "성남시" / "폐지"
    if not root.exists():
        return repealed
    for path in sorted(root.rglob("본문.md")):
        relpath = path.relative_to(repo_dir).as_posix()
        text = path.read_text(encoding="utf-8")
        meta, body, err = parse_frontmatter(text)
        if err or not meta or not meta.get("자치법규명"):
            continue
        name = meta["자치법규명"]
        repealed[title_key(name)] = parse_provisions(relpath, name, body)
    return repealed


def _strip_non_operative(text: str) -> str:
    return EDITORIAL_RE.sub(lambda m: " " * len(m.group(0)), text)


def _valid_paragraphs(prov: ProvisionIndex, art_key: tuple[int, int]) -> set[int]:
    paras = prov.paragraphs_by_article.get(art_key, [])
    if not paras:
        return {1}
    valid = set(paras)
    if paras[0] == 2:
        valid.add(1)
    return valid


def _item_state(
    prov: ProvisionIndex,
    art_key: tuple[int, int],
    para_num: int | None,
    item_key: tuple[int, int],
) -> str:
    if para_num is not None:
        active = set(prov.items_by_scope.get((art_key[0], art_key[1], para_num), set()))
        deleted = set(prov.deleted_items_by_scope.get((art_key[0], art_key[1], para_num), set()))
        if para_num == 1:
            active |= prov.items_by_scope.get((art_key[0], art_key[1], 0), set())
            deleted |= prov.deleted_items_by_scope.get((art_key[0], art_key[1], 0), set())
    else:
        active = prov.items_by_article.get(art_key, set())
        deleted = prov.deleted_items_by_article.get(art_key, set())
    if item_key in active:
        return "active"
    if item_key in deleted:
        return "deleted"
    return "missing"


def _check_citations(
    prov: ProvisionIndex,
    corpus: dict[str, ProvisionIndex],
    repealed_corpus: dict[str, ProvisionIndex] | None = None,
) -> list[str]:
    warnings: list[str] = []
    seen_warnings: set[str] = set()
    self_key = title_key(prov.name)

    def add_warn(msg: str) -> None:
        if msg not in seen_warnings:
            seen_warnings.add(msg)
            warnings.append(msg)

    for line in prov.main_body.splitlines():
        if line.startswith("#") or DEL_MARKER_RE.match(line):
            continue
        cleaned = _strip_non_operative(line)

        # 1a. Check quoted Seongnam-si ordinance titles
        for tm in CROSS_TITLE_RE.finditer(cleaned):
            cited_title = " ".join(tm.group(1).split())
            ckey = title_key(cited_title)
            if ckey == self_key or not LAW_TITLE_SUFFIX_RE.search(cited_title):
                continue
            if ckey not in corpus:
                if repealed_corpus and ckey in repealed_corpus:
                    add_warn(f"폐지된 성남시 자치법규 인용: `「{cited_title}」`")
                else:
                    add_warn(f"존재하지 않는 성남시 자치법규 인용: `「{cited_title}」`")

        # 1b. Cross-ordinance article/paragraph/item citations
        for cm in CROSS_REF_RE.finditer(cleaned):
            cited_title = " ".join(cm.group(1).split())
            target_key = (int(cm.group(2)), int(cm.group(3) or 0))
            target = corpus.get(title_key(cited_title))
            if target is None:
                continue
            if target_key not in target.active_articles:
                state = "삭제됨" if target_key in target.deleted_articles else "존재하지 않음"
                add_warn(f"교차 인용 확인 필요: `「{cited_title}」 {format_art(target_key)}` ({state})")
                continue
            para_str, item_str, item_sub = cm.group(4), cm.group(5), cm.group(6)
            para_num = int(para_str) if para_str else None
            if para_num is not None and para_num not in _valid_paragraphs(target, target_key):
                add_warn(
                    f"교차 인용 항 번호 확인 필요: `「{cited_title}」 {format_art(target_key)}제{para_num}항`"
                )
            if item_str is not None:
                item_key = (int(item_str), int(item_sub or 0))
                st = _item_state(target, target_key, para_num, item_key)
                if st != "active":
                    p_label = f"제{para_num}항" if para_num is not None else ""
                    label = "삭제 호" if st == "deleted" else "호 번호 확인 필요"
                    add_warn(
                        f"교차 인용 {label}: `「{cited_title}」 {format_art(target_key)}{p_label}{format_item(item_key)}`"
                    )

        # Mask 「...」 references before internal check
        internal_scan = re.sub(
            r"「[^」]+」(?:\s*제\s*\d+\s*조(?:\s*의\s*\d+)?(?:\s*제\s*\d+\s*항)?(?:\s*제\s*\d+\s*호(?:\s*의\s*\d+)?)?(?:\s*(?:부터|~|∼)\s*제\s*\d+\s*조(?:\s*의\s*\d+)?(?:\s*까지)?)?)?",
            " ",
            cleaned,
        )

        # 2. Internal ranges: 부터...까지 AND tilde (~ / ∼); skip external law ranges
        range_spans: list[tuple[int, int]] = []
        for rm in INTERNAL_RANGE_RE.finditer(internal_scan):
            ctx_before = internal_scan[max(0, rm.start() - 16) : rm.start()]
            if EXTERNAL_CTX_RE.search(ctx_before):
                range_spans.append((rm.start(), rm.end()))
                add_warn(f"외부/상위법령 범위 인용 보류(HOLD): `{rm.group(0).strip()}`")
                continue
            s_art, s_sub = int(rm.group(1)), int(rm.group(2) or 0)
            e_art, e_sub = int(rm.group(3)), int(rm.group(4) or 0)
            if s_sub == 0 and e_sub == 0 and s_art <= e_art and (e_art - s_art) <= 100:
                range_spans.append((rm.start(), rm.end()))
                missing = [
                    (a, 0)
                    for a in range(s_art, e_art + 1)
                    if (a, 0) not in prov.active_articles and (a, 0) not in prov.deleted_articles
                ]
                deleted_mid = [
                    (a, 0)
                    for a in range(s_art, e_art + 1)
                    if (a, 0) in prov.deleted_articles
                ]
                if missing:
                    sample = ", ".join(format_art(k) for k in missing[:3])
                    add_warn(f"내부 범위 인용 확인 필요: `{rm.group(0).strip()}` 중 {sample} 없음")
                if deleted_mid:
                    sample = ", ".join(format_art(k) for k in deleted_mid[:3])
                    add_warn(f"내부 범위 인용 중 삭제 조문 포함: `{rm.group(0).strip()}` 중 {sample} 삭제됨")

        # 3. Single internal article/paragraph/item citations (skip tokens inside checked external ranges)
        for im in INTERNAL_CITE_RE.finditer(internal_scan):
            if any(a <= im.start("art") < b for a, b in range_spans):
                continue
            prefix = im.group("prefix") or ""
            if prefix in EXTERNAL_PREFIX_TOKENS:
                continue
            start = im.start("art")
            context_before = internal_scan[max(0, start - 16) : start]
            if re.search(
                r"(?:같은|해당|그|동)\s*(?:법|영|규칙|조례|시행령|시행규칙)\s*제?\s*$",
                context_before,
            ):
                continue
            if re.search(r"(?:법|영|조례|시행령|시행규칙)\s*제?\s*$", context_before):
                continue
            art_key = (int(im.group("art")), int(im.group("sub") or 0))
            if art_key == (0, 0):
                continue
            if art_key not in prov.active_articles:
                if art_key in prov.deleted_articles:
                    add_warn(f"내부 인용 삭제 조문: `{format_art(art_key)}`")
                else:
                    add_warn(f"내부 인용 미확인 조문: `{format_art(art_key)}`")
                continue

            para_str = im.group("para")
            item_str = im.group("item")
            item_sub = im.group("item_sub")
            para_num = int(para_str) if para_str else None
            if para_num is not None:
                valid_paras = _valid_paragraphs(prov, art_key)
                if para_num not in valid_paras:
                    kind_note = " (단항 조문)" if not prov.paragraphs_by_article.get(art_key) else ""
                    add_warn(f"내부 인용 항 번호 확인 필요: `{format_art(art_key)}제{para_num}항`{kind_note}")
                    continue
            if item_str is not None:
                item_key = (int(item_str), int(item_sub or 0))
                st = _item_state(prov, art_key, para_num, item_key)
                if st != "active":
                    p_label = f"제{para_num}항" if para_num is not None else ""
                    if st == "deleted":
                        add_warn(f"내부 인용 삭제 호: `{format_art(art_key)}{p_label}{format_item(item_key)}`")
                    else:
                        add_warn(f"내부 인용 호 번호 확인 필요: `{format_art(art_key)}{p_label}{format_item(item_key)}`")

    return warnings


def _get_base_duplicate_counts(
    git_bin: str,
    repo_dir: Path,
    base_ref: str,
    relpath: str,
) -> Counter:
    proc = subprocess.run(
        [git_bin, "show", f"{base_ref}:{relpath}"],
        cwd=repo_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return Counter()
    meta, body, err = parse_frontmatter(proc.stdout)
    if err or not meta:
        return Counter()
    prov = parse_provisions(relpath, meta.get("자치법규명") or "", body)
    return prov.duplicate_articles


def validate_file(
    repo_dir: Path,
    relpath: str,
    corpus: dict[str, ProvisionIndex],
    *,
    repealed_corpus: dict[str, ProvisionIndex] | None = None,
    base_ref: str | None = None,
    git_bin: str | None = None,
    strict_citations: bool = False,
) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    path = repo_dir / relpath
    if not path.is_file():
        return [f"파일이 존재하지 않습니다: `{relpath}`"], []

    text = path.read_text(encoding="utf-8")
    meta, body, err = parse_frontmatter(text)
    if err or meta is None:
        return [err or "YAML frontmatter 파싱 실패"], []

    for key in REQUIRED_KEYS:
        if key not in meta:
            errors.append(f"필수 frontmatter 키 누락: `{key}`")

    name = meta.get("자치법규명")
    kind = meta.get("자치법규종류")
    if not name:
        errors.append("`자치법규명` 값이 비어 있습니다.")
    if kind not in VALID_KINDS:
        errors.append(f"허용되지 않는 `자치법규종류`: `{kind}`")

    for dkey in DATE_KEYS:
        val = meta.get(dkey)
        if val is not None:
            if not ISO_DATE_RE.match(val):
                errors.append(f"`{dkey}` 형식 오류(YYYY-MM-DD 필요): `{val}`")
            else:
                try:
                    date.fromisoformat(val)
                except ValueError:
                    errors.append(f"`{dkey}` 유효하지 않은 날짜: `{val}`")

    if name and kind in VALID_KINDS:
        is_repealed_path = relpath.startswith("경기도/성남시/폐지/")
        if is_repealed_path:
            alr_no = meta.get("elis_alr_no") or ""
            allowed_repealed = {f"경기도/성남시/폐지/{kind}/{name}/본문.md"}
            if alr_no:
                allowed_repealed.add(f"경기도/성남시/폐지/{kind}/{name} ({alr_no})/본문.md")
            if relpath not in allowed_repealed:
                errors.append(
                    f"폐지 경로 불일치: 현재 `{relpath}` / 기대 `경기도/성남시/폐지/{kind}/{name}/본문.md`"
                )
        else:
            expected_rel = f"경기도/성남시/{kind}/{name}/본문.md"
            if relpath != expected_rel:
                errors.append(f"경로 불일치: 현재 `{relpath}` / 기대 `{expected_rel}`")

    non_empty = [l for l in body.splitlines() if l.strip()]
    if name:
        if not non_empty or non_empty[0] != f"# {name}":
            found = non_empty[0] if non_empty else "(비어 있음)"
            errors.append(f"본문 첫 제목 불일치: 현재 `{found}` / 기대 `# {name}`")

    if name and not errors:
        prov = parse_provisions(relpath, name, body)
        if prov.duplicate_articles:
            base_dups = (
                _get_base_duplicate_counts(git_bin, repo_dir, base_ref, relpath)
                if (base_ref and git_bin)
                else Counter()
            )
            for key, count in sorted(prov.duplicate_articles.items()):
                msg = f"중복 활성 조문 번호: `{format_art(key)}` ({count}회)"
                if base_ref and count > base_dups.get(key, 0):
                    errors.append(msg + " [PR에서 신규 발생]")
                else:
                    warnings.append(msg)

        for art_key, paras in sorted(prov.paragraphs_by_article.items()):
            if not paras:
                continue
            effective_paras = [1] + paras if paras[0] == 2 else paras
            expected = list(range(1, len(effective_paras) + 1))
            if len(set(effective_paras)) != len(effective_paras):
                warnings.append(f"중복 항 번호: `{format_art(art_key)}` ({paras})")
            elif effective_paras != expected:
                warnings.append(f"항 번호 순서 불연속: `{format_art(art_key)}` ({paras})")

        cite_warns = _check_citations(prov, corpus, repealed_corpus)
        if strict_citations:
            errors.extend(cite_warns)
        else:
            warnings.extend(cite_warns)

    return errors, warnings


def _discover_git_changed_files(
    git_bin: str,
    repo_dir: Path,
    base_ref: str,
    head_ref: str,
) -> list[str]:
    for spec in (f"{base_ref}...{head_ref}", f"{base_ref}..{head_ref}"):
        proc = subprocess.run(
            [git_bin, "diff", "--name-only", "--diff-filter=ACM", spec],
            cwd=repo_dir,
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0:
            return [
                line.strip()
                for line in proc.stdout.splitlines()
                if line.strip().startswith("경기도/성남시/") and line.strip().endswith("/본문.md")
            ]
    raise RuntimeError(f"git diff failed for {base_ref}..{head_ref}")


def format_report(
    checked: int,
    findings: list[tuple[str, list[str], list[str]]],
    *,
    max_files: int = 30,
) -> str:
    total_errors = sum(len(e) for _, e, _ in findings)
    total_warnings = sum(len(w) for _, _, w in findings)
    status = "PASS" if total_errors == 0 else "FAIL"
    lines = [
        "<!-- snlaw-pr-check -->",
        f"## 성남시 자치법규 검증 결과: {status}",
        "",
        "| 항목 | 건수 |",
        "| :--- | ---: |",
        f"| 검사 파일 수 | {checked}건 |",
        f"| 오류 (차단) | {total_errors}건 |",
        f"| 경고·보류 (검토 권장) | {total_warnings}건 |",
    ]
    non_empty = [(p, e, w) for p, e, w in findings if e or w]
    if non_empty:
        lines.extend(["", "### 세부 내역"])
        for relpath, errs, warns in non_empty[:max_files]:
            lines.append(f"\n#### `{relpath}`")
            for msg in errs:
                lines.append(f"- ❌ {msg}")
            for msg in warns[:10]:
                lines.append(f"- ⚠️ {msg}")
            if len(warns) > 10:
                lines.append(f"- … 경고 {len(warns) - 10}건 생략")
        if len(non_empty) > max_files:
            lines.append(f"\n- … 외 {len(non_empty) - max_files}개 파일 생략")
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Validate Seongnam-si ordinance Markdown files and citations."
    )
    parser.add_argument("--repo-dir", type=Path, default=Path("."))
    parser.add_argument("--all", action="store_true")
    parser.add_argument("--base", default=None)
    parser.add_argument("--head", default="HEAD")
    parser.add_argument("--strict-citations", action="store_true")
    parser.add_argument("--summary-file", type=Path, default=None)
    parser.add_argument("files", nargs="*")
    args = parser.parse_args()

    repo_dir = args.repo_dir.resolve()
    git_bin: str | None = None
    if args.files:
        targets = args.files
    elif args.all:
        root = repo_dir / "경기도" / "성남시"
        targets = [p.relative_to(repo_dir).as_posix() for p in sorted(root.rglob("본문.md"))]
    elif args.base:
        git_bin = resolve_git_bin()
        targets = _discover_git_changed_files(git_bin, repo_dir, args.base, args.head)
    else:
        parser.error("specify --all, --base <ref>, or explicit file paths")
        return 2

    corpus = load_corpus_provisions(repo_dir)
    repealed_corpus = load_repealed_provisions(repo_dir)
    findings: list[tuple[str, list[str], list[str]]] = []
    for relpath in targets:
        errs, warns = validate_file(
            repo_dir,
            relpath,
            corpus,
            repealed_corpus=repealed_corpus,
            base_ref=args.base,
            git_bin=git_bin,
            strict_citations=args.strict_citations,
        )
        findings.append((relpath, errs, warns))

    report = format_report(len(targets), findings)
    if args.summary_file is not None:
        args.summary_file.parent.mkdir(parents=True, exist_ok=True)
        args.summary_file.write_text(report, encoding="utf-8")
    gh_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if gh_summary:
        with open(gh_summary, "a", encoding="utf-8") as fh:
            fh.write(report)
    print(report)

    total_errors = sum(len(e) for _, e, _ in findings)
    return 1 if total_errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
