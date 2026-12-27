#!/usr/bin/env python3
"""Index v3 metadata migrator & commit-pinned deterministic handover generator (N-07)."""
from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import sync_elis  # noqa: E402

SCHEMA_VERSION = "1.1.0"

PARTIAL_HWPX_TARGETS = {
    (
        "41130103246031",
        "[별지 제45호서식]성남시 선정 대리인 지정 신청서.hwp",
    ): (55543, "e1e1f73410799685b374055bb1cc85f1b99ae952bdc7bd519b4480f291d0901b"),
    (
        "41130103246031",
        "[별지 제46호서식]성남시 선정 대리인 신청 결과 통지.hwp",
    ): (53494, "005897adff96a34f80eada99af6453824ac3ded7d7c012e97a795235ea625d00"),
}

SCHEDULED_EXPECTED_RAW_SHA = {
    ("41130104201054", "005"): "628e3a0ec4f54b6177d7f82517dfa067bcdb20e3b3cbc76f1dd344678d9a9724",
    ("41130104201055", "005"): "dfece8a75fe3e75212711a1b189e3ae256132b9c00ea1c13890800509b5e0fd1",
    ("41130104204012", "002"): "f1fa57aa60993b5c8d6fbab6fad2e632538b12940ab744ae315f77b183fa34b0",
}

PROVENANCE_SEMANTICS = {
    "attachment_source_raw_sha256": (
        "Records the parent ordinance body HTML SHA-256, NOT a ZIP download receipt. "
        "Official ZIP hashes are recorded separately in attachments_zip_sha256 when fetched directly."
    ),
    "attachment_authenticity": (
        "Verified per-file sha256, byte size, and source_alr_no/source_hist_no linkage. "
        "Original file existence, extraction status, and semantic completeness are tracked separately."
    ),
    "extraction_status_semantics": (
        "status='ok' indicates extractor completion without error, NOT lossless semantic parity. "
        "74 additional hwpx:ok files contain cellSpan/lossy XML elements and remain unre-extracted "
        "under the no-bulk-re-extraction policy."
    ),
    "repealed_attachment_status": (
        "status='uncollected_or_unverified' distinguishes historical repealed ordinances whose "
        "attachments were not collected from verified 'no_attachment' active ordinances."
    ),
    "scheduled_versions_semantics": (
        "Scheduled versions carry future effective dates and legal_effect_confirmed=false; "
        "source HTML metadata is recorded from read-only SNLaw cache observations."
    ),
}


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _reextract_target_hwpx_md(repo_dir: Path, doc: dict, att: dict) -> dict:
    """Re-extract a single targeted HWPX attachment without touching its original binary."""
    orig_path = repo_dir / att["original_path"]
    raw_bytes = orig_path.read_bytes()
    exp_size, exp_sha = PARTIAL_HWPX_TARGETS[(str(doc["id"]), att["filename"])]
    actual_sha = sha256_bytes(raw_bytes)
    if len(raw_bytes) != exp_size or actual_sha != exp_sha:
        raise RuntimeError(
            f"target HWPX mismatch for {att['filename']}: "
            f"size={len(raw_bytes)}/{exp_size} sha={actual_sha}/{exp_sha}"
        )

    md_path = repo_dir / att["markdown_path"]
    old_md_bytes = md_path.read_bytes()
    old_md_sha = sha256_bytes(old_md_bytes)
    old_status = att.get("status")

    body_text, lossy_reasons = sync_elis._hwpx_to_markdown(raw_bytes)
    if not lossy_reasons:
        raise RuntimeError(f"expected lossy reasons for {att['filename']}, got none")
    status = "partial"
    note = f"> 부분 추출({', '.join(lossy_reasons)}). 원본 파일(`{att['filename']}`)과 대조하세요."
    full_body = f"{note}\n\n{body_text}"
    fm = "\n".join([
        "---",
        f"원본파일: {sync_elis.format_yaml_value(att['filename'])}",
        f"원본_sha256: {sync_elis.format_yaml_value(actual_sha)}",
        f"파일크기: {len(raw_bytes)}",
        f"추출방식: {sync_elis.format_yaml_value('hwpx')}",
        f"추출상태: {sync_elis.format_yaml_value(status)}",
        f"부분추출사유: {sync_elis.format_yaml_value(','.join(lossy_reasons))}",
        f"원문_자치법규: {sync_elis.format_yaml_value(doc['name'])}",
        f"elis_alr_no: {sync_elis.format_yaml_value(doc['id'])}",
        f"elis_hist_no: {sync_elis.format_yaml_value(doc['version'])}",
        "---",
    ])
    new_md_bytes = f"{fm}\n\n# {Path(att['filename']).stem}\n\n{full_body.strip()}\n".encode("utf-8")
    md_path.write_bytes(new_md_bytes)
    new_md_sha = sha256_bytes(new_md_bytes)

    att["extractor"] = "hwpx"
    att["status"] = status
    att["partial_reasons"] = lossy_reasons
    att["markdown_sha256"] = new_md_sha
    return {
        "id": str(doc["id"]),
        "filename": att["filename"],
        "original_size": len(raw_bytes),
        "original_sha256": actual_sha,
        "markdown_path": att["markdown_path"],
        "old_status": old_status,
        "new_status": status,
        "partial_reasons": lossy_reasons,
        "old_markdown_sha256": old_md_sha,
        "new_markdown_sha256": new_md_sha,
    }


def _enrich_scheduled_from_raw(idx: dict, raw_dir: Path) -> list[dict]:
    enriched = []
    for item in idx.get("scheduled_versions", []):
        doc_id = str(item["id"])
        ver = str(item["version"])
        key = (doc_id, ver)
        rec = dict(item)
        rec["legal_effect_confirmed"] = False
        html_path = raw_dir / f"{doc_id}-{ver}.html"
        meta_path = raw_dir / f"{doc_id}-{ver}.meta.json"
        if html_path.is_file() and meta_path.is_file():
            raw_bytes = html_path.read_bytes()
            actual_sha = sha256_bytes(raw_bytes)
            if key in SCHEDULED_EXPECTED_RAW_SHA and actual_sha != SCHEDULED_EXPECTED_RAW_SHA[key]:
                raise RuntimeError(
                    f"scheduled raw HTML SHA mismatch for {key}: {actual_sha} != {SCHEDULED_EXPECTED_RAW_SHA[key]}"
                )
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            _title, vmeta, _body, _hist = sync_elis.extract_details(raw_bytes, doc_id)
            rec.update({
                "evidence_status": "verified_source_html",
                "source_url": meta.get("url") or rec.get("source_url"),
                "raw_sha256": actual_sha,
                "observed_at": meta.get("retrieved_at"),
                "promulgated": vmeta.get("promulgated"),
                "scheduled_effective": vmeta.get("effective"),
                "number": vmeta.get("number"),
                "scheduled_kind": "폐지 예정" if vmeta.get("repealed") else "일부개정 예정",
                "version_text": vmeta.get("version_text"),
                "note": "Read-only SNLaw cached ELIS HTML verified; future legal commencement NOT confirmed.",
            })
        elif not rec.get("raw_sha256"):
            rec["evidence_status"] = "listing_only_unverified"
        else:
            rec.setdefault("evidence_status", "verified_source_html")
        enriched.append(rec)
    return enriched


def migrate_index(
    repo_dir: Path,
    *,
    scheduled_inventory: Path | None = None,
    scheduled_raw_dir: Path | None = None,
    reextract_partial_hwpx_targets: bool = False,
) -> dict:
    repo_dir = Path(repo_dir).resolve()
    idx_path = repo_dir / "index.json"
    idx = json.loads(idx_path.read_text(encoding="utf-8"))
    reextracted_log: list[dict] = []

    def enrich_doc(d: dict, *, is_repealed: bool) -> None:
        md_path = repo_dir / d["path"]
        md_bytes = md_path.read_bytes() if md_path.is_file() else None
        md_sha = sha256_bytes(md_bytes) if md_bytes is not None else None
        sub_sha = (
            sync_elis.compute_substantive_hash_from_markdown(md_bytes.decode("utf-8"))
            if md_bytes is not None
            else None
        )
        d["markdown_sha256"] = md_sha
        d["substantive_sha256"] = sub_sha
        d.setdefault("doc_as_of", idx["as_of"])
        vers = d.get("versions", [])
        if vers:
            vers[-1]["markdown_sha256"] = md_sha
            vers[-1]["substantive_sha256"] = sub_sha
        d["exported_versions"] = len(vers)

        atts = d.get("attachments") or []
        if atts:
            for a in atts:
                if (
                    reextract_partial_hwpx_targets
                    and (str(d["id"]), a["filename"]) in PARTIAL_HWPX_TARGETS
                ):
                    reextracted_log.append(_reextract_target_hwpx_md(repo_dir, d, a))
                else:
                    mp = repo_dir / a["markdown_path"]
                    if mp.is_file():
                        a["markdown_sha256"] = sha256_bytes(mp.read_bytes())
                a.setdefault("source_alr_no", str(d["id"]))
                a.setdefault("source_hist_no", str(d["version"]))
                a.setdefault("source_raw_sha256", d.get("sha256"))
            d["attachment_manifest_sha256"] = sync_elis.compute_attachment_manifest(atts)
            d["attachment_status"] = (
                "partial" if any(a.get("status") != "ok" for a in atts) else "available"
            )
        else:
            d["attachment_status"] = (
                "uncollected_or_unverified" if is_repealed else "no_attachment"
            )

    for d in idx.get("documents", []):
        enrich_doc(d, is_repealed=False)
    for d in idx.get("repealed_documents", []):
        enrich_doc(d, is_repealed=True)

    active_att = sync_elis.recompute_attachments_summary(idx.get("documents", []), scope="active_only")
    rep_att = sync_elis.recompute_attachments_summary(idx.get("repealed_documents", []), scope="repealed_only")
    arch_att = sync_elis._merge_attachment_summaries(active_att, rep_att)

    idx["schema_version"] = SCHEMA_VERSION
    idx["jurisdiction"] = idx.get("institution", "경기도 성남시")
    idx["active_attachments_summary"] = active_att
    idx["repealed_attachments_summary"] = rep_att
    idx["archive_attachments_summary"] = arch_att
    idx["attachments_summary"] = active_att
    idx["provenance_semantics"] = PROVENANCE_SEMANTICS
    idx.setdefault("unverified_missing", [])
    idx.setdefault("holds", [])

    if scheduled_inventory is not None and scheduled_inventory.is_file():
        inv = json.loads(scheduled_inventory.read_text(encoding="utf-8"))
        sched = []
        seen = set()
        rows = inv.get("rows", []) + inv.get("search_differences", {}).get("search_only", [])
        for r in rows:
            if r.get("listed_label") == "예":
                key = (str(r["id"]), str(r["listed_version"]))
                if key not in seen:
                    seen.add(key)
                    sched.append(
                        {
                            "id": str(r["id"]),
                            "version": str(r["listed_version"]),
                            "name": r["name"],
                            "kind": r["kind"],
                            "amendment_date": r.get("amendment_date"),
                            "change": r.get("change", ""),
                            "source_url": sync_elis.body_url(str(r["id"]), str(r["listed_version"])),
                        }
                    )
        idx["scheduled_versions"] = sorted(sched, key=lambda x: (x["id"], int(x["version"])))
    else:
        idx.setdefault("scheduled_versions", [])

    if scheduled_raw_dir is not None:
        idx["scheduled_versions"] = _enrich_scheduled_from_raw(idx, scheduled_raw_dir)

    idx_path.write_text(
        json.dumps(idx, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return {
        "schema_version": SCHEMA_VERSION,
        "active_documents": len(idx.get("documents", [])),
        "repealed_documents": len(idx.get("repealed_documents", [])),
        "scheduled_versions": len(idx.get("scheduled_versions", [])),
        "reextracted_hwpx_targets": reextracted_log,
        "active_attachments_summary": active_att,
        "repealed_attachments_summary": rep_att,
        "archive_attachments_summary": arch_att,
    }


def _git_out(git_bin: str, repo_dir: Path, *args: str) -> str:
    return subprocess.run(
        [git_bin, *args], cwd=repo_dir, capture_output=True, text=True, check=True
    ).stdout.strip()


def _git_blob_optional(git_bin: str, repo_dir: Path, rev_path: str) -> str | None:
    proc = subprocess.run(
        [git_bin, "rev-parse", rev_path], cwd=repo_dir, capture_output=True, text=True, check=False
    )
    return proc.stdout.strip() if proc.returncode == 0 else None


def _build_document_deltas(base_idx: dict, cand_idx: dict) -> list[dict]:
    records: list[dict] = []

    def index_map(idx: dict) -> dict[str, tuple[str, dict]]:
        m: dict[str, tuple[str, dict]] = {}
        for d in idx.get("documents", []):
            m[str(d["id"])] = ("active", d)
        for d in idx.get("repealed_documents", []):
            m[str(d["id"])] = ("repealed", d)
        return m

    b_map = index_map(base_idx)
    c_map = index_map(cand_idx)

    for doc_id in sorted(set(b_map) | set(c_map)):
        b_item = b_map.get(doc_id)
        c_item = c_map.get(doc_id)
        if b_item is None and c_item is not None:
            c_grp, cd = c_item
            records.append({
                "record_type": "document_delta",
                "schema_version": SCHEMA_VERSION,
                "id": doc_id,
                "change_kinds": ["added"],
                "old_group": None,
                "new_group": c_grp,
                "old_path": None,
                "new_path": cd.get("path"),
                "old_version": None,
                "new_version": cd.get("version"),
                "old_revision_count": 0,
                "new_revision_count": len(cd.get("versions", [])),
                "old_attachment_status": None,
                "new_attachment_status": cd.get("attachment_status"),
                "changed_attachments": [],
            })
            continue
        if b_item is not None and c_item is None:
            b_grp, bd = b_item
            records.append({
                "record_type": "document_delta",
                "schema_version": SCHEMA_VERSION,
                "id": doc_id,
                "change_kinds": ["removed"],
                "old_group": b_grp,
                "new_group": None,
                "old_path": bd.get("path"),
                "new_path": None,
                "old_version": bd.get("version"),
                "new_version": None,
                "old_revision_count": len(bd.get("versions", [])),
                "new_revision_count": 0,
                "old_attachment_status": bd.get("attachment_status"),
                "new_attachment_status": None,
                "changed_attachments": [],
            })
            continue

        b_grp, bd = b_item  # type: ignore[misc]
        c_grp, cd = c_item  # type: ignore[misc]
        kinds: list[str] = []
        if b_grp != c_grp and c_grp == "repealed":
            kinds.append("repealed")
        if bd.get("path") != cd.get("path"):
            kinds.append("renamed")
        if str(bd.get("version")) != str(cd.get("version")):
            kinds.append("version_changed")
        if len(bd.get("versions", [])) != len(cd.get("versions", [])):
            kinds.append("revision_added")

        b_atts = {a["filename"]: a for a in (bd.get("attachments") or [])}
        c_atts = {a["filename"]: a for a in (cd.get("attachments") or [])}
        changed_atts = []
        for fn in sorted(set(b_atts) | set(c_atts)):
            ba = b_atts.get(fn)
            ca = c_atts.get(fn)
            if ba is None or ca is None or (
                ba.get("sha256") != ca.get("sha256")
                or ba.get("status") != ca.get("status")
                or ba.get("markdown_sha256") != ca.get("markdown_sha256")
            ):
                changed_atts.append({
                    "filename": fn,
                    "old_sha256": ba.get("sha256") if ba else None,
                    "new_sha256": ca.get("sha256") if ca else None,
                    "old_status": ba.get("status") if ba else None,
                    "new_status": ca.get("status") if ca else None,
                    "old_markdown_sha256": ba.get("markdown_sha256") if ba else None,
                    "new_markdown_sha256": ca.get("markdown_sha256") if ca else None,
                })
        if changed_atts:
            kinds.append("attachment_changed")

        if not kinds and bd.get("attachment_status") != cd.get("attachment_status"):
            kinds.append("metadata_only")

        if kinds:
            records.append({
                "record_type": "document_delta",
                "schema_version": SCHEMA_VERSION,
                "id": doc_id,
                "change_kinds": sorted(kinds),
                "old_group": b_grp,
                "new_group": c_grp,
                "old_path": bd.get("path"),
                "new_path": cd.get("path"),
                "old_version": bd.get("version"),
                "new_version": cd.get("version"),
                "old_revision_count": len(bd.get("versions", [])),
                "new_revision_count": len(cd.get("versions", [])),
                "old_attachment_status": bd.get("attachment_status"),
                "new_attachment_status": cd.get("attachment_status"),
                "changed_attachments": changed_atts,
            })
    return records


def build_handover(
    repo_dir: Path,
    out_dir: Path,
    *,
    target_ref: str = "HEAD",
    baseline_commit: str = "c28a4ad2c28339f28f02b7dc647739141e1fe4e3",
    baseline_tag: str = "as-of-2026-12-19-full",
    allow_dirty: bool = False,
) -> dict:
    """Build deterministic handover package strictly from committed Git objects (N-07)."""
    repo_dir = Path(repo_dir).resolve()
    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    git_bin = sync_elis.resolve_git_bin()

    # N-07: Refuse dirty working tree unless caller explicitly requests pinned-object read.
    dirty_out = _git_out(git_bin, repo_dir, "status", "--porcelain")
    if dirty_out and not allow_dirty:
        raise RuntimeError(
            f"dirty working tree rejected; commit changes before building handover ({dirty_out.splitlines()[0]})"
        )

    head_commit = _git_out(git_bin, repo_dir, "rev-parse", f"{target_ref}^{{commit}}")
    head_tree = _git_out(git_bin, repo_dir, "rev-parse", f"{head_commit}^{{tree}}")
    index_blob = _git_out(git_bin, repo_dir, "rev-parse", f"{head_commit}:index.json")

    base_commit = _git_out(git_bin, repo_dir, "rev-parse", f"{baseline_commit}^{{commit}}")
    base_tree = _git_out(git_bin, repo_dir, "rev-parse", f"{base_commit}^{{tree}}")
    base_index_blob = _git_out(git_bin, repo_dir, "rev-parse", f"{base_commit}:index.json")

    tag_obj = _git_blob_optional(git_bin, repo_dir, f"refs/tags/{baseline_tag}")
    if tag_obj is not None:
        tag_target = _git_out(git_bin, repo_dir, "rev-parse", f"refs/tags/{baseline_tag}^{{commit}}")
        if tag_target != base_commit:
            tag_obj = None

    # Read BOTH candidate and baseline index strictly from Git objects (NEVER working tree!).
    idx = json.loads(_git_out(git_bin, repo_dir, "show", f"{head_commit}:index.json"))
    base_idx = json.loads(_git_out(git_bin, repo_dir, "show", f"{base_commit}:index.json"))

    # Structured git file diffs with rename detection (-M) preserving old_path and new_path.
    diff_raw = _git_out(
        git_bin,
        repo_dir,
        "-c",
        "core.quotepath=false",
        "diff",
        "-M",
        "--name-status",
        f"{base_commit}..{head_commit}",
    )
    delta_lines: list[str] = []
    body_blob_changes = 0
    orig_att_blob_changes = 0
    ext_att_blob_changes = 0

    for line in sorted(ln for ln in diff_raw.splitlines() if ln.strip()):
        parts = line.split("\t")
        status = parts[0]
        if status.startswith("R") and len(parts) >= 3:
            old_path, new_path = parts[1], parts[2]
        elif status.startswith("D"):
            old_path, new_path = parts[1], None
        elif status.startswith("A"):
            old_path, new_path = None, parts[1]
        else:
            old_path, new_path = parts[1], parts[-1]

        ref_path = new_path or old_path or ""
        if ref_path.endswith("/본문.md"):
            body_blob_changes += 1
            kind = "body_changed"
        elif "/별표/" in f"/{ref_path}" and ref_path.endswith(".md"):
            ext_att_blob_changes += 1
            kind = "extracted_attachment_changed"
        elif "/별표/" in f"/{ref_path}":
            orig_att_blob_changes += 1
            kind = "original_attachment_changed"
        elif ref_path == "index.json":
            kind = "index_metadata_migrated"
        elif ref_path.startswith("tools/") or ref_path.startswith(".github/"):
            kind = "tooling_or_workflow_updated"
        else:
            kind = "other_changed"

        old_blob = _git_blob_optional(git_bin, repo_dir, f"{base_commit}:{old_path}") if old_path else None
        new_blob = _git_blob_optional(git_bin, repo_dir, f"{head_commit}:{new_path}") if new_path else None

        rec = {
            "record_type": "git_file_diff",
            "schema_version": SCHEMA_VERSION,
            "baseline_commit": base_commit,
            "candidate_commit": head_commit,
            "git_status": status,
            "category": kind,
            "path": ref_path,
            "old_path": old_path,
            "new_path": new_path,
            "old_git_blob": old_blob,
            "new_git_blob": new_blob,
        }
        delta_lines.append(json.dumps(rec, ensure_ascii=False, sort_keys=True, separators=(",", ":")))

    # Structured per-document deltas (version, revision, rename, attachment changes).
    for drec in _build_document_deltas(base_idx, idx):
        delta_lines.append(json.dumps(drec, ensure_ascii=False, sort_keys=True, separators=(",", ":")))

    # State deltas (scheduled_versions, unverified_missing, holds).
    for skey in ("scheduled_versions", "unverified_missing", "holds"):
        old_val = base_idx.get(skey, [])
        new_val = idx.get(skey, [])
        if old_val != new_val:
            srec = {
                "record_type": "state_delta",
                "schema_version": SCHEMA_VERSION,
                "field": skey,
                "old_count": len(old_val),
                "new_count": len(new_val),
                "old_items": old_val,
                "new_items": new_val,
            }
            delta_lines.append(json.dumps(srec, ensure_ascii=False, sort_keys=True, separators=(",", ":")))

    delta_bytes = ("\n".join(delta_lines) + ("\n" if delta_lines else "")).encode("utf-8")
    (out_dir / "repository_delta.jsonl").write_bytes(delta_bytes)

    null_eff_active = sum(
        1 for d in idx["documents"] for v in d.get("versions", []) if not v.get("effective")
    )
    null_eff_rep = sum(
        1 for d in idx["repealed_documents"] for v in d.get("versions", []) if not v.get("effective")
    )
    rep_unverified_docs = sum(
        1 for d in idx["repealed_documents"] if d.get("attachment_status") == "uncollected_or_unverified"
    )

    ledger = {
        "schema_version": SCHEMA_VERSION,
        "candidate_commit": head_commit,
        "candidate_tree": head_tree,
        "index_blob_sha1": index_blob,
        "as_of": idx["as_of"],
        "null_effective_historical_versions": {
            "active_versions": null_eff_active,
            "repealed_versions": null_eff_rep,
            "total": null_eff_active + null_eff_rep,
        },
        "active_documents": [
            {
                "id": d["id"],
                "version": d["version"],
                "official_kind": d["official_kind"],
                "name": d["name"],
                "path": d["path"],
                "raw_sha256": d["sha256"],
                "markdown_sha256": d.get("markdown_sha256"),
                "substantive_sha256": d.get("substantive_sha256"),
                "exported_versions": d.get("exported_versions"),
                "attachment_status": d.get("attachment_status"),
                "attachment_manifest_sha256": d.get("attachment_manifest_sha256"),
                "attachment_count": len(d.get("attachments", [])),
            }
            for d in sorted(idx["documents"], key=lambda x: (x["path"], str(x["id"])))
        ],
        "repealed_documents": [
            {
                "id": d["id"],
                "version": d["version"],
                "official_kind": d["official_kind"],
                "name": d["name"],
                "path": d["path"],
                "raw_sha256": d["sha256"],
                "markdown_sha256": d.get("markdown_sha256"),
                "substantive_sha256": d.get("substantive_sha256"),
                "exported_versions": d.get("exported_versions"),
                "attachment_status": d.get("attachment_status"),
                "attachment_count": len(d.get("attachments", [])),
            }
            for d in sorted(idx["repealed_documents"], key=lambda x: (x["path"], str(x["id"])))
        ],
    }
    ledger_bytes = (json.dumps(ledger, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    (out_dir / "archive_inventory_ledger.json").write_bytes(ledger_bytes)

    manifest = {
        "schema_version": SCHEMA_VERSION,
        "role": "read_only_archive_handover_not_legal_verification",
        "repository": "https://github.com/lee-junyeol/seongnam-ordinance",
        "jurisdiction": idx.get("jurisdiction", idx.get("institution", "경기도 성남시")),
        "baseline_commit": base_commit,
        "baseline_tree": base_tree,
        "baseline_tag": baseline_tag,
        "baseline_tag_object": tag_obj,
        "baseline_index_blob": base_index_blob,
        "candidate_commit": head_commit,
        "candidate_tree": head_tree,
        "candidate_index_blob": index_blob,
        "data_as_of": idx["as_of"],
        "raw_html_preserved_in_public_repo": False,
        "raw_html_note": (
            "raw_sha256 records the SHA-256 of the source ELIS HTML bytes; "
            "raw HTML files remain in internal SNLaw/local cache."
        ),
        "counts": {
            "active_documents": idx["total_documents"],
            "active_versions": idx["total_versions"],
            "active_renames": idx["total_renames"],
            "repealed_documents": idx.get("repealed_documents_count", 0),
            "repealed_versions": idx.get("repealed_total_versions", 0),
            "repealed_renames": idx.get("repealed_total_renames", 0),
            "scheduled_versions": len(idx.get("scheduled_versions", [])),
            "unverified_missing": len(idx.get("unverified_missing", [])),
            "holds": len(idx.get("holds", [])),
            "null_effective_historical_versions": null_eff_active + null_eff_rep,
            "repealed_uncollected_or_unverified_attachment_docs": rep_unverified_docs,
        },
        "blob_preservation_vs_baseline": {
            "body_md_changed": body_blob_changes,
            "original_attachments_changed": orig_att_blob_changes,
            "extracted_attachments_changed": ext_att_blob_changes,
        },
        "active_attachments_summary": idx.get("active_attachments_summary"),
        "repealed_attachments_summary": idx.get("repealed_attachments_summary"),
        "archive_attachments_summary": idx.get("archive_attachments_summary"),
        "provenance_semantics": idx.get("provenance_semantics", PROVENANCE_SEMANTICS),
        "caveats": {
            "raw_html_preserved_in_public_repo": False,
            "extraction_ok_implies_lossless": False,
            "additional_hwpx_with_lossy_xml_unreextracted": 74,
            "legacy_hwp3_unsupported": 48,
            "hwp_extraction_failed": 2,
            "null_effective_historical_versions": null_eff_active + null_eff_rep,
            "repealed_attachments_uncollected_or_unverified_docs": rep_unverified_docs,
            "scheduled_legal_effect_confirmed": False,
        },
        "referenced_artifacts": {
            "repository_delta.jsonl": sha256_bytes(delta_bytes),
            "archive_inventory_ledger.json": sha256_bytes(ledger_bytes),
        },
        "null_semantics": "null indicates unavailable or unverified in ELIS source header; never inferred or fabricated.",
    }
    manifest_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    (out_dir / "repository_source_manifest.json").write_bytes(manifest_bytes)

    return {
        "repository_source_manifest.json": sha256_bytes(manifest_bytes),
        "repository_delta.jsonl": sha256_bytes(delta_bytes),
        "archive_inventory_ledger.json": sha256_bytes(ledger_bytes),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo-dir", type=Path, default=Path("."))
    parser.add_argument("--migrate-index", action="store_true")
    parser.add_argument("--scheduled-inventory", type=Path, default=None)
    parser.add_argument("--scheduled-raw-dir", type=Path, default=None)
    parser.add_argument("--reextract-partial-hwpx-targets", action="store_true")
    parser.add_argument("--build-handover", type=Path, default=None)
    parser.add_argument("--target-ref", default="HEAD")
    parser.add_argument("--baseline-commit", default="c28a4ad2c28339f28f02b7dc647739141e1fe4e3")
    parser.add_argument("--baseline-tag", default="as-of-2026-12-19-full")
    parser.add_argument("--allow-dirty", action="store_true")
    args = parser.parse_args()

    if args.migrate_index:
        res = migrate_index(
            args.repo_dir,
            scheduled_inventory=args.scheduled_inventory,
            scheduled_raw_dir=args.scheduled_raw_dir,
            reextract_partial_hwpx_targets=args.reextract_partial_hwpx_targets,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
    if args.build_handover:
        res = build_handover(
            args.repo_dir,
            args.build_handover,
            target_ref=args.target_ref,
            baseline_commit=args.baseline_commit,
            baseline_tag=args.baseline_tag,
            allow_dirty=args.allow_dirty,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
