#!/usr/bin/env python3
"""Index v2 metadata migrator & deterministic handover contract generator."""
from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from collections import Counter
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import sync_elis  # noqa: E402

SCHEMA_VERSION = "1.0.0"


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def migrate_index(repo_dir: Path, *, scheduled_inventory: Path | None = None) -> dict:
    repo_dir = Path(repo_dir).resolve()
    idx_path = repo_dir / "index.json"
    idx = json.loads(idx_path.read_text(encoding="utf-8"))

    def enrich_doc(d: dict) -> None:
        md_path = repo_dir / d["path"]
        md_sha = sha256_bytes(md_path.read_bytes()) if md_path.is_file() else None
        d["markdown_sha256"] = md_sha
        vers = d.get("versions", [])
        if vers:
            vers[-1]["markdown_sha256"] = md_sha
        d["exported_versions"] = len(vers)

        atts = d.get("attachments") or []
        if atts:
            for a in atts:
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
            d["attachment_status"] = "no_attachment"

    for d in idx.get("documents", []):
        enrich_doc(d)
    for d in idx.get("repealed_documents", []):
        enrich_doc(d)

    active_att = sync_elis.recompute_attachments_summary(idx.get("documents", []), scope="active_only")
    rep_att = sync_elis.recompute_attachments_summary(idx.get("repealed_documents", []), scope="repealed_only")
    arch_att = sync_elis._merge_attachment_summaries(active_att, rep_att)

    idx["schema_version"] = SCHEMA_VERSION
    idx["jurisdiction"] = idx.get("institution", "경기도 성남시")
    idx["active_attachments_summary"] = active_att
    idx["repealed_attachments_summary"] = rep_att
    idx["archive_attachments_summary"] = arch_att
    idx["attachments_summary"] = active_att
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

    idx_path.write_text(
        json.dumps(idx, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return {
        "schema_version": SCHEMA_VERSION,
        "active_documents": len(idx.get("documents", [])),
        "repealed_documents": len(idx.get("repealed_documents", [])),
        "scheduled_versions": len(idx.get("scheduled_versions", [])),
        "active_attachments_summary": active_att,
        "repealed_attachments_summary": rep_att,
        "archive_attachments_summary": arch_att,
    }


def _git_out(git_bin: str, repo_dir: Path, *args: str) -> str:
    return subprocess.run(
        [git_bin, *args], cwd=repo_dir, capture_output=True, text=True, check=True
    ).stdout.strip()


def build_handover(
    repo_dir: Path,
    out_dir: Path,
    *,
    baseline_commit: str = "c28a4ad2c28339f28f02b7dc647739141e1fe4e3",
) -> dict:
    repo_dir = Path(repo_dir).resolve()
    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    git_bin = sync_elis.resolve_git_bin()
    head_commit = _git_out(git_bin, repo_dir, "rev-parse", "HEAD")
    head_tree = _git_out(git_bin, repo_dir, "rev-parse", "HEAD^{tree}")
    index_blob = _git_out(git_bin, repo_dir, "rev-parse", "HEAD:index.json")

    idx = json.loads((repo_dir / "index.json").read_text(encoding="utf-8"))

    # Deterministic delta against baseline_commit (no wall-clock fields inside!).
    diff_raw = _git_out(
        git_bin, repo_dir, "-c", "core.quotepath=false", "diff", "--name-status", f"{baseline_commit}..HEAD"
    )
    delta_lines: list[str] = []
    body_blob_changes = 0
    orig_att_blob_changes = 0
    ext_att_blob_changes = 0

    for line in sorted(l for l in diff_raw.splitlines() if l.strip()):
        parts = line.split("\t")
        status = parts[0]
        relpath = parts[-1]
        if relpath.endswith("/본문.md"):
            body_blob_changes += 1
            kind = "body_changed"
        elif "/별표/" in f"/{relpath}" and relpath.endswith(".md"):
            ext_att_blob_changes += 1
            kind = "extracted_attachment_changed"
        elif "/별표/" in f"/{relpath}":
            orig_att_blob_changes += 1
            kind = "original_attachment_changed"
        elif relpath == "index.json":
            kind = "index_metadata_migrated"
        elif relpath.startswith("tools/") or relpath.startswith(".github/"):
            kind = "tooling_or_workflow_updated"
        else:
            kind = "other_changed"

        old_blob = None
        new_blob = None
        try:
            old_blob = _git_out(git_bin, repo_dir, "rev-parse", f"{baseline_commit}:{relpath}")
        except subprocess.CalledProcessError:
            pass
        try:
            new_blob = _git_out(git_bin, repo_dir, "rev-parse", f"HEAD:{relpath}")
        except subprocess.CalledProcessError:
            pass

        rec = {
            "schema_version": SCHEMA_VERSION,
            "baseline_commit": baseline_commit,
            "candidate_commit": head_commit,
            "git_status": status,
            "category": kind,
            "path": relpath,
            "old_git_blob": old_blob,
            "new_git_blob": new_blob,
        }
        delta_lines.append(json.dumps(rec, ensure_ascii=False, sort_keys=True, separators=(",", ":")))

    delta_bytes = ("\n".join(delta_lines) + ("\n" if delta_lines else "")).encode("utf-8")
    (out_dir / "repository_delta.jsonl").write_bytes(delta_bytes)

    # Detailed deterministic archive ledger
    null_eff_active = sum(
        1 for d in idx["documents"] for v in d.get("versions", []) if not v.get("effective")
    )
    null_eff_rep = sum(
        1 for d in idx.get("repealed_documents", []) for v in d.get("versions", []) if not v.get("effective")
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
                "exported_versions": d.get("exported_versions"),
                "attachment_status": d.get("attachment_status"),
                "attachment_count": len(d.get("attachments", [])),
            }
            for d in sorted(idx.get("repealed_documents", []), key=lambda x: (x["path"], str(x["id"])))
        ],
    }
    ledger_bytes = (json.dumps(ledger, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    (out_dir / "archive_inventory_ledger.json").write_bytes(ledger_bytes)

    manifest = {
        "schema_version": SCHEMA_VERSION,
        "role": "read_only_archive_handover_not_legal_verification",
        "repository": "https://github.com/lee-junyeol/seongnam-ordinance",
        "jurisdiction": idx.get("jurisdiction", idx.get("institution", "경기도 성남시")),
        "baseline_commit": baseline_commit,
        "baseline_tag": "as-of-2026-12-19-full",
        "baseline_tag_object": "1c1fc1d56ee53478c8e3635f13d12624774ae6d5",
        "baseline_index_blob": "e26d9bce75c39be48f35bc1d39fe3dd97659cbec",
        "candidate_commit": head_commit,
        "candidate_tree": head_tree,
        "candidate_index_blob": index_blob,
        "data_as_of": idx["as_of"],
        "raw_html_preserved_in_public_repo": False,
        "raw_html_note": "raw_sha256 records the SHA-256 of the source ELIS HTML bytes; raw HTML files remain in internal SNLaw/local cache.",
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
        },
        "blob_preservation_vs_baseline": {
            "body_md_changed": body_blob_changes,
            "original_attachments_changed": orig_att_blob_changes,
            "extracted_attachments_changed": ext_att_blob_changes,
        },
        "active_attachments_summary": idx.get("active_attachments_summary"),
        "repealed_attachments_summary": idx.get("repealed_attachments_summary"),
        "archive_attachments_summary": idx.get("archive_attachments_summary"),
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
    parser.add_argument("--build-handover", type=Path, default=None)
    parser.add_argument("--baseline-commit", default="c28a4ad2c28339f28f02b7dc647739141e1fe4e3")
    args = parser.parse_args()

    if args.migrate_index:
        res = migrate_index(args.repo_dir, scheduled_inventory=args.scheduled_inventory)
        print(json.dumps(res, ensure_ascii=False, indent=2))
    if args.build_handover:
        res = build_handover(args.repo_dir, args.build_handover, baseline_commit=args.baseline_commit)
        print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
