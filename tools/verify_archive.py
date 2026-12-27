#!/usr/bin/env python3
"""Standalone stdlib-only full archive tree & index.json integrity verifier (v3 / N-05)."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import unicodedata
from collections import Counter
from datetime import date, datetime
from pathlib import Path

ALL_KINDS = ("조례", "규칙", "의회규칙", "훈령", "예규")
ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

REQUIRED_TOP_KEYS = (
    "schema_version",
    "as_of",
    "institution",
    "jurisdiction",
    "total_documents",
    "total_versions",
    "total_renames",
    "counts_by_kind",
    "version_counts_by_kind",
    "documents",
    "repealed_documents_count",
    "repealed_total_versions",
    "repealed_total_renames",
    "repealed_counts_by_kind",
    "repealed_documents",
    "active_attachments_summary",
    "repealed_attachments_summary",
    "archive_attachments_summary",
    "attachments_summary",
    "scheduled_versions",
    "unverified_missing",
    "holds",
)

REQUIRED_DOC_KEYS = (
    "id",
    "version",
    "name",
    "official_kind",
    "status",
    "sha256",
    "markdown_sha256",
    "substantive_sha256",
    "source_url",
    "path",
    "exported_versions",
    "versions",
    "attachment_status",
    "promulgated",
)

REQUIRED_ATT_KEYS = (
    "filename",
    "size",
    "sha256",
    "original_path",
    "markdown_path",
    "markdown_sha256",
    "extractor",
    "status",
    "source_alr_no",
    "source_hist_no",
)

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


def _is_valid_iso_datetime(val: object) -> bool:
    if not isinstance(val, str) or not val:
        return False
    try:
        datetime.fromisoformat(val)
        return "T" in val
    except ValueError:
        return False


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_hex64(val: object) -> bool:
    return isinstance(val, str) and bool(HEX64_RE.match(val))


def _is_valid_iso(val: object) -> bool:
    if not isinstance(val, str) or not ISO_DATE_RE.match(val):
        return False
    try:
        date.fromisoformat(val)
        return True
    except ValueError:
        return False


def _norm_key(path_str: str) -> str:
    return unicodedata.normalize("NFC", path_str).casefold()


def _is_safe_relpath(rel: object, repo_dir: Path) -> bool:
    if not isinstance(rel, str) or not rel or rel.startswith("/") or "\\" in rel:
        return False
    parts = rel.split("/")
    if any(p in {"", ".", ".."} for p in parts):
        return False
    try:
        resolved = (repo_dir / rel).resolve()
        resolved.relative_to(repo_dir.resolve())
        return True
    except (ValueError, OSError):
        return False


def _parse_frontmatter_and_body(md_text: str) -> tuple[dict[str, str | None], str]:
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


def compute_substantive_hash_from_markdown(md_text: str) -> str:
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
    return sha256_bytes(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    )


def compute_attachment_manifest(files: list[dict]) -> str:
    canonical = sorted(
        [[str(f["filename"]), int(f["size"]), str(f["sha256"])] for f in files]
    )
    return sha256_bytes(
        json.dumps(canonical, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    )


def _check_summary_block(
    errors: list[str],
    name: str,
    actual: object,
    *,
    expected_scope: str,
    expected_docs: int,
    expected_files: int,
    expected_bytes: int,
    expected_stats: dict[str, int],
) -> None:
    if not isinstance(actual, dict):
        errors.append(f"{name}: missing or not an object")
        return
    if actual.get("scope") != expected_scope:
        errors.append(f"{name}: scope mismatch ({actual.get('scope')!r} != {expected_scope!r})")
    if (
        actual.get("docs_with_attachments"),
        actual.get("total_files"),
        actual.get("total_bytes"),
    ) != (expected_docs, expected_files, expected_bytes):
        errors.append(
            f"{name}: totals mismatch "
            f"({actual.get('docs_with_attachments')}, {actual.get('total_files')}, {actual.get('total_bytes')}) "
            f"!= ({expected_docs}, {expected_files}, {expected_bytes})"
        )
    if actual.get("by_extractor_status") != expected_stats:
        errors.append(f"{name}: by_extractor_status mismatch")


def verify_archive(repo_dir: Path) -> dict:
    repo_dir = Path(repo_dir).resolve()
    errors: list[str] = []
    idx_path = repo_dir / "index.json"
    if not idx_path.is_file():
        return {"ok": False, "error_count": 1, "errors": ["missing index.json"]}

    idx = json.loads(idx_path.read_text(encoding="utf-8"))
    if not isinstance(idx, dict):
        return {"ok": False, "error_count": 1, "errors": ["index.json root is not an object"]}

    # 1. Top-level schema keys & types
    for key in REQUIRED_TOP_KEYS:
        if key not in idx:
            errors.append(f"top-level missing required key: {key}")
    if not isinstance(idx.get("schema_version"), str) or not idx.get("schema_version"):
        errors.append("top-level schema_version missing or empty")
    as_of = idx.get("as_of")
    if not _is_valid_iso(as_of):
        errors.append(f"top-level invalid as_of date: {as_of!r}")

    for list_key in ("documents", "repealed_documents", "scheduled_versions", "unverified_missing", "holds"):
        if list_key in idx and not isinstance(idx[list_key], list):
            errors.append(f"top-level {list_key} is not a list")

    active_docs = idx.get("documents", []) if isinstance(idx.get("documents"), list) else []
    repealed_docs = idx.get("repealed_documents", []) if isinstance(idx.get("repealed_documents"), list) else []

    active_ids = {str(d.get("id")) for d in active_docs if isinstance(d, dict) and d.get("id") is not None}
    repealed_ids = {str(d.get("id")) for d in repealed_docs if isinstance(d, dict) and d.get("id") is not None}
    overlap = active_ids & repealed_ids
    if overlap:
        errors.append(f"active/repealed ID overlap: {sorted(overlap)[:10]}")

    indexed_body_paths: set[str] = set()
    indexed_body_norm: dict[str, str] = {}
    indexed_att_paths: set[str] = set()
    indexed_att_norm: dict[str, str] = {}
    null_eff_hist_count = 0
    repealed_unverified_att_docs = 0

    def check_doc_group(
        group: list[dict],
        label: str,
        *,
        is_repealed: bool,
    ) -> tuple[int, int, Counter, Counter, int, int, int, Counter]:
        total_vers = 0
        total_renames = 0
        kind_counts = Counter()
        ver_kind_counts = Counter()
        att_docs = 0
        att_files = 0
        att_bytes = 0
        att_stats = Counter()
        seen_ids: set[str] = set()
        nonlocal null_eff_hist_count, repealed_unverified_att_docs

        for d in group:
            if not isinstance(d, dict):
                errors.append(f"{label}: document entry is not an object")
                continue
            doc_id = str(d.get("id", ""))
            if not doc_id:
                errors.append(f"{label}: document missing id")
                continue
            if doc_id in seen_ids:
                errors.append(f"{label}: duplicate doc id {doc_id}")
            seen_ids.add(doc_id)

            for rk in REQUIRED_DOC_KEYS:
                if rk not in d or d[rk] in (None, ""):
                    if rk == "versions" and d.get(rk) == []:
                        errors.append(f"{label}: {doc_id} has empty versions list")
                    elif rk not in d or d[rk] in (None, ""):
                        errors.append(f"{label}: {doc_id} missing required field {rk}")

            if d.get("official_kind") not in ALL_KINDS:
                errors.append(f"{label}: {doc_id} invalid official_kind {d.get('official_kind')!r}")
            else:
                kind_counts[d["official_kind"]] += 1

            for hk in ("sha256", "markdown_sha256", "substantive_sha256"):
                if hk in d and not _is_hex64(d.get(hk)):
                    errors.append(f"{label}: {doc_id} invalid {hk}")

            src_url = str(d.get("source_url") or "")
            if f"alrNo={doc_id}" not in src_url:
                errors.append(f"{label}: {doc_id} source_url missing alrNo={doc_id}")

            if not _is_valid_iso(d.get("promulgated")):
                errors.append(f"{label}: {doc_id} invalid promulgated date {d.get('promulgated')!r}")

            if is_repealed:
                if d.get("status") != "폐지":
                    errors.append(f"{label}: {doc_id} expected status='폐지', got {d.get('status')!r}")
                if d.get("effective") is not None:
                    if not _is_valid_iso(d.get("effective")):
                        errors.append(f"{label}: {doc_id} invalid effective date {d.get('effective')!r}")
                    elif _is_valid_iso(as_of) and d["effective"] > as_of:
                        errors.append(f"{label}: {doc_id} effective {d['effective']} > as_of {as_of}")
            else:
                if d.get("status") != "시행":
                    errors.append(f"{label}: {doc_id} expected status='시행', got {d.get('status')!r}")
                if not _is_valid_iso(d.get("effective")):
                    errors.append(f"{label}: {doc_id} missing/invalid effective date {d.get('effective')!r}")
                elif _is_valid_iso(as_of) and d["effective"] > as_of:
                    errors.append(f"{label}: {doc_id} active effective {d['effective']} > as_of {as_of}")

            rel = d.get("path")
            if not _is_safe_relpath(rel, repo_dir):
                errors.append(f"{label}: {doc_id} unsafe body path {rel!r}")
            else:
                if is_repealed and not rel.startswith("경기도/성남시/폐지/"):
                    errors.append(f"{label}: {doc_id} repealed path outside 폐지/: {rel}")
                if not is_repealed and (not rel.startswith("경기도/성남시/") or rel.startswith("경기도/성남시/폐지/")):
                    errors.append(f"{label}: {doc_id} active path invalid: {rel}")
                norm_rel = _norm_key(rel)
                if norm_rel in indexed_body_norm:
                    errors.append(
                        f"{label}: duplicate body path {rel} (conflicts with {indexed_body_norm[norm_rel]})"
                    )
                else:
                    indexed_body_norm[norm_rel] = f"{label}:{doc_id}"
                indexed_body_paths.add(rel)

                p = repo_dir / rel
                if not p.is_file():
                    errors.append(f"{label}: missing body file {rel}")
                else:
                    raw_md = p.read_bytes()
                    if _is_hex64(d.get("markdown_sha256")) and sha256_bytes(raw_md) != d["markdown_sha256"]:
                        errors.append(f"{label}: markdown_sha256 mismatch for {rel}")
                    md_text = raw_md.decode("utf-8", errors="replace")
                    if _is_hex64(d.get("substantive_sha256")):
                        actual_sub = compute_substantive_hash_from_markdown(md_text)
                        if actual_sub != d["substantive_sha256"]:
                            errors.append(f"{label}: substantive_sha256 mismatch for {rel}")
                    fm, _ = _parse_frontmatter_and_body(md_text)
                    if str(fm.get("elis_alr_no")) != doc_id:
                        errors.append(f"{label}: frontmatter elis_alr_no mismatch for {rel}")
                    if str(fm.get("elis_hist_no")) != str(d.get("version")):
                        errors.append(f"{label}: frontmatter elis_hist_no mismatch for {rel}")
                    if str(fm.get("상태")) != str(d.get("status")):
                        errors.append(f"{label}: frontmatter 상태 mismatch for {rel}")
                    if str(fm.get("원문_sha256")) != str(d.get("sha256")):
                        errors.append(f"{label}: frontmatter 원문_sha256 mismatch for {rel}")

            vers = d.get("versions", []) if isinstance(d.get("versions"), list) else []
            total_vers += len(vers)
            if not isinstance(d.get("exported_versions"), int) or d.get("exported_versions") != len(vers):
                errors.append(
                    f"{label}: exported_versions mismatch for {doc_id}: "
                    f"{d.get('exported_versions')} != {len(vers)}"
                )

            valid_rev_versions: set[str] = set()
            for v_idx, v in enumerate(vers):
                if not isinstance(v, dict):
                    errors.append(f"{label}: {doc_id} revision[{v_idx}] is not an object")
                    continue
                if v.get("version") is not None:
                    valid_rev_versions.add(str(v["version"]))
                if v.get("official_kind") not in ALL_KINDS:
                    errors.append(f"{label}: {doc_id} revision[{v_idx}] invalid official_kind")
                else:
                    ver_kind_counts[v["official_kind"]] += 1
                if not v.get("status"):
                    errors.append(f"{label}: {doc_id} revision[{v_idx}] missing status")
                if not _is_hex64(v.get("sha256")):
                    errors.append(f"{label}: {doc_id} revision[{v_idx}] invalid sha256")
                if not v.get("source_url"):
                    errors.append(f"{label}: {doc_id} revision[{v_idx}] missing source_url")
                if not v.get("path"):
                    errors.append(f"{label}: {doc_id} revision[{v_idx}] missing path")
                if v.get("promulgated") is not None and not _is_valid_iso(v.get("promulgated")):
                    errors.append(f"{label}: {doc_id} revision[{v_idx}] invalid promulgated date")
                if v.get("effective") is None:
                    null_eff_hist_count += 1
                elif not _is_valid_iso(v.get("effective")):
                    errors.append(f"{label}: {doc_id} revision[{v_idx}] invalid effective date")
                if v.get("previous_path"):
                    total_renames += 1

            if vers and isinstance(vers[-1], dict):
                last = vers[-1]
                for field in (
                    "version",
                    "name",
                    "official_kind",
                    "promulgated",
                    "effective",
                    "status",
                    "sha256",
                    "path",
                    "source_url",
                ):
                    if d.get(field) != last.get(field):
                        errors.append(
                            f"{label}: {doc_id} current.{field} ({d.get(field)!r}) "
                            f"!= versions[-1].{field} ({last.get(field)!r})"
                        )
                for opt_hash in ("markdown_sha256", "substantive_sha256"):
                    if opt_hash in last and d.get(opt_hash) != last.get(opt_hash):
                        errors.append(f"{label}: {doc_id} current.{opt_hash} != versions[-1].{opt_hash}")

            atts = d.get("attachments") or []
            if atts:
                if not isinstance(atts, list):
                    errors.append(f"{label}: {doc_id} attachments is not a list")
                    continue
                att_docs += 1
                expected_att_status = "partial" if any(a.get("status") != "ok" for a in atts) else "available"
                if d.get("attachment_status") != expected_att_status:
                    errors.append(
                        f"{label}: {doc_id} attachment_status {d.get('attachment_status')!r} != {expected_att_status!r}"
                    )
                if not _is_hex64(d.get("attachment_manifest_sha256")):
                    errors.append(f"{label}: {doc_id} missing/invalid attachment_manifest_sha256")
                else:
                    try:
                        expected_manifest = compute_attachment_manifest(atts)
                        if d["attachment_manifest_sha256"] != expected_manifest:
                            errors.append(f"{label}: attachment_manifest_sha256 mismatch for {doc_id}")
                    except (KeyError, TypeError, ValueError) as exc:
                        errors.append(f"{label}: cannot compute attachment manifest for {doc_id}: {exc}")

                for a_idx, a in enumerate(atts):
                    if not isinstance(a, dict):
                        errors.append(f"{label}: {doc_id} attachment[{a_idx}] is not an object")
                        continue
                    for ak in REQUIRED_ATT_KEYS:
                        if ak not in a or a[ak] in (None, ""):
                            errors.append(f"{label}: {doc_id} attachment[{a_idx}] missing required field {ak}")
                    if not isinstance(a.get("size"), int) or a["size"] < 0:
                        errors.append(f"{label}: {doc_id} attachment[{a_idx}] invalid size")
                    else:
                        att_bytes += a["size"]
                    if not _is_hex64(a.get("sha256")):
                        errors.append(f"{label}: {doc_id} attachment[{a_idx}] invalid sha256")
                    if not _is_hex64(a.get("markdown_sha256")):
                        errors.append(f"{label}: {doc_id} attachment[{a_idx}] invalid markdown_sha256")
                    if str(a.get("source_alr_no")) != doc_id:
                        errors.append(
                            f"{label}: {doc_id} attachment[{a_idx}] source_alr_no mismatch ({a.get('source_alr_no')!r})"
                        )
                    if is_repealed:
                        if str(a.get("source_hist_no")) not in valid_rev_versions:
                            errors.append(
                                f"{label}: {doc_id} attachment[{a_idx}] source_hist_no {a.get('source_hist_no')!r} not in versions"
                            )
                    else:
                        if str(a.get("source_hist_no")) != str(d.get("version")):
                            errors.append(
                                f"{label}: {doc_id} attachment[{a_idx}] source_hist_no mismatch "
                                f"({a.get('source_hist_no')!r} != {d.get('version')!r})"
                            )

                    att_files += 1
                    att_stats[(str(a.get("extractor", "unknown")), str(a.get("status", "unknown")))] += 1

                    op = a.get("original_path")
                    if op:
                        if not _is_safe_relpath(op, repo_dir):
                            errors.append(f"{label}: {doc_id} unsafe original_path {op!r}")
                        else:
                            nok = _norm_key(op)
                            if nok in indexed_att_norm:
                                errors.append(f"{label}: duplicate attachment path {op}")
                            else:
                                indexed_att_norm[nok] = f"{doc_id}:orig:{a_idx}"
                            indexed_att_paths.add(op)
                            fp = repo_dir / op
                            if not fp.is_file():
                                errors.append(f"{label}: missing original attachment {op}")
                            else:
                                b = fp.read_bytes()
                                if len(b) != a.get("size") or sha256_bytes(b) != a.get("sha256"):
                                    errors.append(f"{label}: original attachment size/sha mismatch {op}")
                    mp = a.get("markdown_path")
                    if mp:
                        if not _is_safe_relpath(mp, repo_dir):
                            errors.append(f"{label}: {doc_id} unsafe markdown_path {mp!r}")
                        else:
                            nmk = _norm_key(mp)
                            if nmk in indexed_att_norm:
                                errors.append(f"{label}: duplicate attachment path {mp}")
                            else:
                                indexed_att_norm[nmk] = f"{doc_id}:md:{a_idx}"
                            indexed_att_paths.add(mp)
                            mfp = repo_dir / mp
                            if not mfp.is_file():
                                errors.append(f"{label}: missing extracted attachment {mp}")
                            else:
                                mb = mfp.read_bytes()
                                if _is_hex64(a.get("markdown_sha256")) and sha256_bytes(mb) != a["markdown_sha256"]:
                                    errors.append(f"{label}: extracted attachment sha mismatch {mp}")
                                afm, _ = _parse_frontmatter_and_body(mb.decode("utf-8", errors="replace"))
                                if str(afm.get("원본_sha256")) != str(a.get("sha256")):
                                    errors.append(f"{label}: attachment frontmatter 원본_sha256 mismatch {mp}")
                                if str(afm.get("추출상태")) != str(a.get("status")):
                                    errors.append(f"{label}: attachment frontmatter 추출상태 mismatch {mp}")
            else:
                if is_repealed:
                    if d.get("attachment_status") not in {"uncollected_or_unverified", "no_attachment"}:
                        errors.append(
                            f"{label}: {doc_id} invalid empty repealed attachment_status {d.get('attachment_status')!r}"
                        )
                    if d.get("attachment_status") == "uncollected_or_unverified":
                        repealed_unverified_att_docs += 1
                else:
                    if d.get("attachment_status") != "no_attachment":
                        errors.append(
                            f"{label}: {doc_id} expected attachment_status='no_attachment', got {d.get('attachment_status')!r}"
                        )

        return (
            total_vers,
            total_renames,
            kind_counts,
            ver_kind_counts,
            att_docs,
            att_files,
            att_bytes,
            att_stats,
        )

    (
        act_vers,
        act_renames,
        act_kinds,
        act_ver_kinds,
        act_att_docs,
        act_att_files,
        act_att_bytes,
        act_att_stats,
    ) = check_doc_group(active_docs, "active", is_repealed=False)
    (
        rep_vers,
        rep_renames,
        rep_kinds,
        _rep_ver_kinds,
        rep_att_docs,
        rep_att_files,
        rep_att_bytes,
        rep_att_stats,
    ) = check_doc_group(repealed_docs, "repealed", is_repealed=True)

    # Summary checks
    if idx.get("total_documents") != len(active_docs):
        errors.append(f"total_documents mismatch: {idx.get('total_documents')} != {len(active_docs)}")
    if idx.get("total_versions") != act_vers:
        errors.append(f"total_versions mismatch: {idx.get('total_versions')} != {act_vers}")
    if idx.get("total_renames") != act_renames:
        errors.append(f"total_renames mismatch: {idx.get('total_renames')} != {act_renames}")
    if idx.get("counts_by_kind") != dict(act_kinds):
        errors.append(f"counts_by_kind mismatch: {idx.get('counts_by_kind')} != {dict(act_kinds)}")
    if idx.get("version_counts_by_kind") != dict(act_ver_kinds):
        errors.append(
            f"version_counts_by_kind mismatch: {idx.get('version_counts_by_kind')} != {dict(act_ver_kinds)}"
        )
    if idx.get("repealed_documents_count") != len(repealed_docs):
        errors.append(f"repealed_documents_count mismatch: {idx.get('repealed_documents_count')} != {len(repealed_docs)}")
    if idx.get("repealed_total_versions") != rep_vers:
        errors.append(f"repealed_total_versions mismatch: {idx.get('repealed_total_versions')} != {rep_vers}")
    if idx.get("repealed_total_renames") != rep_renames:
        errors.append(f"repealed_total_renames mismatch: {idx.get('repealed_total_renames')} != {rep_renames}")
    if idx.get("repealed_counts_by_kind") != dict(rep_kinds):
        errors.append(f"repealed_counts_by_kind mismatch: {idx.get('repealed_counts_by_kind')} != {dict(rep_kinds)}")

    act_stats_map = {f"{k[0]}:{k[1]}": v for k, v in sorted(act_att_stats.items())}
    rep_stats_map = {f"{k[0]}:{k[1]}": v for k, v in sorted(rep_att_stats.items())}
    comb_counter = Counter(act_stats_map) + Counter(rep_stats_map)
    arch_stats_map = dict(sorted(comb_counter.items()))

    _check_summary_block(
        errors,
        "active_attachments_summary",
        idx.get("active_attachments_summary"),
        expected_scope="active_only",
        expected_docs=act_att_docs,
        expected_files=act_att_files,
        expected_bytes=act_att_bytes,
        expected_stats=act_stats_map,
    )
    _check_summary_block(
        errors,
        "attachments_summary",
        idx.get("attachments_summary"),
        expected_scope="active_only",
        expected_docs=act_att_docs,
        expected_files=act_att_files,
        expected_bytes=act_att_bytes,
        expected_stats=act_stats_map,
    )
    _check_summary_block(
        errors,
        "repealed_attachments_summary",
        idx.get("repealed_attachments_summary"),
        expected_scope="repealed_only",
        expected_docs=rep_att_docs,
        expected_files=rep_att_files,
        expected_bytes=rep_att_bytes,
        expected_stats=rep_stats_map,
    )
    _check_summary_block(
        errors,
        "archive_attachments_summary",
        idx.get("archive_attachments_summary"),
        expected_scope="archive_all",
        expected_docs=act_att_docs + rep_att_docs,
        expected_files=act_att_files + rep_att_files,
        expected_bytes=act_att_bytes + rep_att_bytes,
        expected_stats=arch_stats_map,
    )

    # Scheduled versions evidence & consistency checks (F-03)
    scheduled_list = idx.get("scheduled_versions", [])
    active_id_vers = {
        (str(d.get("id")), str(d.get("version")))
        for d in active_docs
        if isinstance(d, dict) and d.get("id") is not None and d.get("version") is not None
    }
    seen_sched_keys: set[tuple[str, str]] = set()
    if isinstance(scheduled_list, list):
        for s_idx, s in enumerate(scheduled_list):
            if not isinstance(s, dict):
                errors.append(f"scheduled[{s_idx}]: entry is not an object")
                continue
            sid = str(s.get("id") or "")
            sver = str(s.get("version") or "")
            if not sid or not sver.isdigit():
                errors.append(f"scheduled[{s_idx}]: invalid id={sid!r} or version={sver!r}")
                continue
            skey = (sid, sver)
            if skey in seen_sched_keys:
                errors.append(f"scheduled[{s_idx}]: duplicate scheduled key {sid}-{sver}")
            seen_sched_keys.add(skey)
            if skey in active_id_vers:
                errors.append(f"scheduled[{s_idx}]: {sid}-{sver} overlaps active current version")
            if not s.get("name"):
                errors.append(f"scheduled[{sid}-{sver}]: missing name")
            if s.get("kind") not in ALL_KINDS:
                errors.append(f"scheduled[{sid}-{sver}]: invalid kind {s.get('kind')!r}")
            surl = str(s.get("source_url") or "")
            if f"alrNo={sid}" not in surl or f"histNo={sver}" not in surl:
                errors.append(f"scheduled[{sid}-{sver}]: source_url missing alrNo/histNo")
            if s.get("legal_effect_confirmed") is not False:
                errors.append(
                    f"scheduled[{sid}-{sver}]: legal_effect_confirmed must be strictly false, "
                    f"got {s.get('legal_effect_confirmed')!r}"
                )
            ev_status = s.get("evidence_status")
            if ev_status not in {"verified_source_html", "listing_only_unverified"}:
                errors.append(
                    f"scheduled[{sid}-{sver}]: missing or invalid evidence_status {ev_status!r}"
                )
            elif ev_status == "verified_source_html":
                for sk in SCHEDULED_VERIFIED_REQUIRED_KEYS:
                    if sk not in s or s[sk] is None or s[sk] == "":
                        errors.append(f"scheduled[{sid}-{sver}]: missing verified evidence key {sk}")
                if not _is_hex64(s.get("raw_sha256")):
                    errors.append(f"scheduled[{sid}-{sver}]: invalid raw_sha256")
                if not _is_valid_iso_datetime(s.get("observed_at")):
                    errors.append(f"scheduled[{sid}-{sver}]: invalid observed_at {s.get('observed_at')!r}")
                if not _is_valid_iso(s.get("promulgated")):
                    errors.append(f"scheduled[{sid}-{sver}]: invalid promulgated {s.get('promulgated')!r}")
                if not _is_valid_iso(s.get("scheduled_effective")):
                    errors.append(
                        f"scheduled[{sid}-{sver}]: invalid scheduled_effective {s.get('scheduled_effective')!r}"
                    )
                elif _is_valid_iso(as_of) and s["scheduled_effective"] <= as_of:
                    errors.append(
                        f"scheduled[{sid}-{sver}]: scheduled_effective {s['scheduled_effective']} <= as_of {as_of}"
                    )
                if s.get("amendment_date") and s.get("promulgated") and s["amendment_date"] != s["promulgated"]:
                    errors.append(
                        f"scheduled[{sid}-{sver}]: amendment_date {s['amendment_date']!r} != promulgated {s['promulgated']!r}"
                    )
            elif ev_status == "listing_only_unverified":
                if s.get("raw_sha256"):
                    errors.append(
                        f"scheduled[{sid}-{sver}]: raw_sha256 present with evidence_status='listing_only_unverified'"
                    )

    # Disk orphan & unexpected file check
    disk_root = repo_dir / "경기도" / "성남시"
    disk_bodies: set[str] = set()
    disk_atts: set[str] = set()
    disk_other: set[str] = set()
    if disk_root.exists():
        for p in disk_root.rglob("*"):
            if not p.is_file():
                continue
            rel = p.relative_to(repo_dir).as_posix()
            if p.name == "본문.md":
                disk_bodies.add(rel)
            elif "/별표/" in f"/{rel}":
                disk_atts.add(rel)
            else:
                disk_other.add(rel)

    orphan_bodies = sorted(disk_bodies - indexed_body_paths)
    orphan_atts = sorted(disk_atts - indexed_att_paths)
    if orphan_bodies:
        errors.append(f"unindexed orphan body files ({len(orphan_bodies)}): {orphan_bodies[:5]}")
    if orphan_atts:
        errors.append(f"unindexed orphan attachment files ({len(orphan_atts)}): {orphan_atts[:5]}")
    if disk_other:
        errors.append(f"unexpected files under 경기도/성남시/ ({len(disk_other)}): {sorted(disk_other)[:5]}")

    non_ok_att = sum(v for k, v in arch_stats_map.items() if not k.endswith(":ok"))
    return {
        "ok": len(errors) == 0,
        "error_count": len(errors),
        "errors": errors[:100],
        "active_documents": len(active_docs),
        "active_versions": act_vers,
        "active_renames": act_renames,
        "repealed_documents": len(repealed_docs),
        "repealed_versions": rep_vers,
        "repealed_renames": rep_renames,
        "active_attachments": {
            "docs": act_att_docs,
            "files": act_att_files,
            "bytes": act_att_bytes,
            "by_extractor_status": act_stats_map,
        },
        "repealed_attachments": {
            "docs": rep_att_docs,
            "files": rep_att_files,
            "bytes": rep_att_bytes,
            "by_extractor_status": rep_stats_map,
        },
        "disk_bodies": len(disk_bodies),
        "disk_attachments": len(disk_atts),
        "orphan_bodies": len(orphan_bodies),
        "orphan_attachments": len(orphan_atts),
        "unexpected_disk_files": len(disk_other),
        "caveats": {
            "null_effective_historical_versions": null_eff_hist_count,
            "repealed_attachments_uncollected_or_unverified_docs": repealed_unverified_att_docs,
            "non_ok_attachment_extractions": non_ok_att,
            "raw_html_preserved_in_public_repo": False,
            "extraction_ok_implies_lossless": False,
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify full archive integrity.")
    parser.add_argument("--repo-dir", type=Path, default=Path("."))
    args = parser.parse_args()
    result = verify_archive(args.repo_dir)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
