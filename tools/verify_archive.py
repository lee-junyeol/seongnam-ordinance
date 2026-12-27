#!/usr/bin/env python3
"""Standalone full archive tree & index.json integrity verifier."""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections import Counter
from pathlib import Path


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def compute_attachment_manifest(files: list[dict]) -> str:
    canonical = sorted(
        [[str(f["filename"]), int(f["size"]), str(f["sha256"])] for f in files]
    )
    return sha256_bytes(
        json.dumps(canonical, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    )


def verify_archive(repo_dir: Path) -> dict:
    repo_dir = Path(repo_dir).resolve()
    errors: list[str] = []
    idx = json.loads((repo_dir / "index.json").read_text(encoding="utf-8"))

    active_docs = idx.get("documents", [])
    repealed_docs = idx.get("repealed_documents", [])

    active_ids = {str(d["id"]) for d in active_docs}
    repealed_ids = {str(d["id"]) for d in repealed_docs}
    overlap = active_ids & repealed_ids
    if overlap:
        errors.append(f"active/repealed ID overlap: {sorted(overlap)[:10]}")

    indexed_body_paths: set[str] = set()
    indexed_att_paths: set[str] = set()

    def check_doc_group(group: list[dict], label: str) -> tuple[int, Counter, int, int, int, Counter]:
        total_vers = 0
        kind_counts = Counter()
        att_docs = 0
        att_files = 0
        att_bytes = 0
        att_stats = Counter()
        seen_ids: set[str] = set()

        for d in group:
            doc_id = str(d["id"])
            if doc_id in seen_ids:
                errors.append(f"{label}: duplicate doc id {doc_id}")
            seen_ids.add(doc_id)
            rel = d["path"]
            indexed_body_paths.add(rel)
            kind_counts[d["official_kind"]] += 1

            p = repo_dir / rel
            if not p.is_file():
                errors.append(f"{label}: missing body file {rel}")
            else:
                raw_md = p.read_bytes()
                if d.get("markdown_sha256") and sha256_bytes(raw_md) != d["markdown_sha256"]:
                    errors.append(f"{label}: markdown_sha256 mismatch for {rel}")

            vers = d.get("versions", [])
            total_vers += len(vers)
            if d.get("exported_versions") is not None and int(d["exported_versions"]) != len(vers):
                errors.append(
                    f"{label}: exported_versions mismatch for {doc_id}: "
                    f"{d['exported_versions']} != {len(vers)}"
                )
            if vers and d.get("sha256") != vers[-1].get("sha256"):
                errors.append(
                    f"{label}: current sha256 != versions[-1].sha256 for {doc_id}"
                )

            atts = d.get("attachments") or []
            if atts:
                att_docs += 1
                expected_manifest = compute_attachment_manifest(atts)
                if d.get("attachment_manifest_sha256") and d["attachment_manifest_sha256"] != expected_manifest:
                    errors.append(f"{label}: attachment_manifest_sha256 mismatch for {doc_id}")
                for a in atts:
                    att_files += 1
                    att_bytes += int(a.get("size", 0))
                    att_stats[(a.get("extractor", "unknown"), a.get("status", "unknown"))] += 1
                    op = a.get("original_path")
                    if op:
                        indexed_att_paths.add(op)
                        fp = repo_dir / op
                        if not fp.is_file():
                            errors.append(f"{label}: missing original attachment {op}")
                        else:
                            b = fp.read_bytes()
                            if len(b) != int(a["size"]) or sha256_bytes(b) != a["sha256"]:
                                errors.append(f"{label}: original attachment size/sha mismatch {op}")
                    mp = a.get("markdown_path")
                    if mp:
                        indexed_att_paths.add(mp)
                        mfp = repo_dir / mp
                        if not mfp.is_file():
                            errors.append(f"{label}: missing extracted attachment {mp}")
                        elif a.get("markdown_sha256") and sha256_bytes(mfp.read_bytes()) != a["markdown_sha256"]:
                            errors.append(f"{label}: extracted attachment sha mismatch {mp}")
        return total_vers, kind_counts, att_docs, att_files, att_bytes, att_stats

    act_vers, act_kinds, act_att_docs, act_att_files, act_att_bytes, act_att_stats = check_doc_group(active_docs, "active")
    rep_vers, rep_kinds, rep_att_docs, rep_att_files, rep_att_bytes, rep_att_stats = check_doc_group(repealed_docs, "repealed")

    # Summary checks
    if idx.get("total_documents") != len(active_docs):
        errors.append(f"total_documents mismatch: {idx.get('total_documents')} != {len(active_docs)}")
    if idx.get("total_versions") != act_vers:
        errors.append(f"total_versions mismatch: {idx.get('total_versions')} != {act_vers}")
    if idx.get("counts_by_kind") != dict(act_kinds):
        errors.append(f"counts_by_kind mismatch: {idx.get('counts_by_kind')} != {dict(act_kinds)}")
    if idx.get("repealed_documents_count", len(repealed_docs)) != len(repealed_docs):
        errors.append(f"repealed_documents_count mismatch")
    if idx.get("repealed_total_versions", rep_vers) != rep_vers:
        errors.append(f"repealed_total_versions mismatch")
    if idx.get("repealed_counts_by_kind", dict(rep_kinds)) != dict(rep_kinds):
        errors.append(f"repealed_counts_by_kind mismatch")

    if "active_attachments_summary" in idx:
        s = idx["active_attachments_summary"]
        if (s.get("docs_with_attachments"), s.get("total_files"), s.get("total_bytes")) != (act_att_docs, act_att_files, act_att_bytes):
            errors.append("active_attachments_summary mismatch")
    if "repealed_attachments_summary" in idx:
        s = idx["repealed_attachments_summary"]
        if (s.get("docs_with_attachments"), s.get("total_files"), s.get("total_bytes")) != (rep_att_docs, rep_att_files, rep_att_bytes):
            errors.append("repealed_attachments_summary mismatch")
    if "archive_attachments_summary" in idx:
        s = idx["archive_attachments_summary"]
        if (s.get("docs_with_attachments"), s.get("total_files"), s.get("total_bytes")) != (
            act_att_docs + rep_att_docs,
            act_att_files + rep_att_files,
            act_att_bytes + rep_att_bytes,
        ):
            errors.append("archive_attachments_summary mismatch")

    # Disk orphan check
    disk_root = repo_dir / "경기도" / "성남시"
    disk_bodies: set[str] = set()
    disk_atts: set[str] = set()
    if disk_root.exists():
        for p in disk_root.rglob("*"):
            if not p.is_file():
                continue
            rel = p.relative_to(repo_dir).as_posix()
            if p.name == "본문.md":
                disk_bodies.add(rel)
            elif "/별표/" in f"/{rel}":
                disk_atts.add(rel)

    orphan_bodies = sorted(disk_bodies - indexed_body_paths)
    orphan_atts = sorted(disk_atts - indexed_att_paths)
    if orphan_bodies:
        errors.append(f"unindexed orphan body files ({len(orphan_bodies)}): {orphan_bodies[:5]}")
    if orphan_atts:
        errors.append(f"unindexed orphan attachment files ({len(orphan_atts)}): {orphan_atts[:5]}")

    return {
        "ok": len(errors) == 0,
        "error_count": len(errors),
        "errors": errors[:100],
        "active_documents": len(active_docs),
        "active_versions": act_vers,
        "repealed_documents": len(repealed_docs),
        "repealed_versions": rep_vers,
        "active_attachments": {"docs": act_att_docs, "files": act_att_files, "bytes": act_att_bytes},
        "repealed_attachments": {"docs": rep_att_docs, "files": rep_att_files, "bytes": rep_att_bytes},
        "disk_bodies": len(disk_bodies),
        "disk_attachments": len(disk_atts),
        "orphan_bodies": len(orphan_bodies),
        "orphan_attachments": len(orphan_atts),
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
