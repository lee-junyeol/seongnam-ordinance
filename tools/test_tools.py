from __future__ import annotations

import io
import json
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import build_handover  # noqa: E402
import check_pr  # noqa: E402
import sync_elis  # noqa: E402
import verify_archive  # noqa: E402


def _elis_html(title: str, header: str, body: str, history_html: str = "") -> bytes:
    return (
        "<html><body><div id='bdtSrch'>"
        f"<div class='title-area'><strong class='tit'>{title}</strong>"
        f"<p class='txt'>{header}</p></div>"
        f"<div class='cont-area no-scroll'>{body}</div>"
        f"{history_html}"
        "</div></body></html>"
    ).encode("utf-8")


def _info(doc_id: str, ver: str, raw: bytes) -> dict:
    return {
        "url": sync_elis.body_url(doc_id, ver),
        "sha256": sync_elis.digest(raw),
    }


def _make_zip(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _init_temp_repo(tmp_path: Path, initial_doc: dict, *, zip_bytes: bytes | None = None) -> tuple[Path, dict, str]:
    git_bin = sync_elis.resolve_git_bin()
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    sync_elis.run_git(git_bin, ["init", "-b", "main"], cwd=repo)
    sync_elis.run_git(git_bin, ["config", "user.name", "Test"], cwd=repo)
    sync_elis.run_git(git_bin, ["config", "user.email", "test@local"], cwd=repo)

    rel = sync_elis.doc_relpath(initial_doc)
    target = repo / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    md_bytes = sync_elis.render_markdown(initial_doc).encode("utf-8")
    target.write_bytes(md_bytes)
    md_sha = sync_elis.digest(md_bytes)
    sub_sha = sync_elis.compute_substantive_content_hash(initial_doc)

    atts = []
    zip_sha = None
    manifest_sha = None
    att_status = "no_attachment"
    if zip_bytes is not None:
        atts = sync_elis._sync_doc_attachments(repo, git_bin, {**initial_doc, "path": rel}, zip_bytes)
        zip_sha = sync_elis.digest(zip_bytes)
        manifest_sha = sync_elis.compute_attachment_manifest(atts)
        att_status = "partial" if any(a["status"] != "ok" for a in atts) else "available"

    doc_entry = {
        "id": initial_doc["id"],
        "version": initial_doc["version"],
        "name": initial_doc["name"],
        "official_kind": initial_doc["official_kind"],
        "department": initial_doc["department"],
        "promulgated": initial_doc["promulgated"],
        "effective": initial_doc["effective"],
        "number": initial_doc["number"],
        "change": initial_doc["change"],
        "status": initial_doc["status"],
        "doc_as_of": initial_doc.get("as_of") or "2026-12-19",
        "history_count": initial_doc["history_count"],
        "exported_versions": 1,
        "sha256": initial_doc["sha256"],
        "markdown_sha256": md_sha,
        "substantive_sha256": sub_sha,
        "attachment_status": att_status,
        "source_url": initial_doc["source_url"],
        "path": rel,
        "versions": [
            {
                "revision_seq": 1,
                "revision_kind": "enactment_or_amendment",
                "version": initial_doc["version"],
                "name": initial_doc["name"],
                "official_kind": initial_doc["official_kind"],
                "promulgated": initial_doc["promulgated"],
                "effective": initial_doc["effective"],
                "number": initial_doc["number"],
                "change": initial_doc["change"],
                "status": initial_doc["status"],
                "sha256": initial_doc["sha256"],
                "markdown_sha256": md_sha,
                "substantive_sha256": sub_sha,
                "source_url": initial_doc["source_url"],
                "path": rel,
                "previous_path": None,
            }
        ],
    }
    if atts:
        doc_entry["attachments"] = atts
        doc_entry["attachment_manifest_sha256"] = manifest_sha
        doc_entry["attachments_zip_sha256"] = zip_sha

    act_sum = sync_elis.recompute_attachments_summary([doc_entry], scope="active_only")
    rep_sum = sync_elis.recompute_attachments_summary([], scope="repealed_only")
    idx = {
        "schema_version": "1.1.0",
        "mode": "history",
        "as_of": "2026-12-19",
        "institution": "경기도 성남시",
        "jurisdiction": "경기도 성남시",
        "total_documents": 1,
        "total_versions": 1,
        "total_renames": 0,
        "counts_by_kind": {initial_doc["official_kind"]: 1},
        "version_counts_by_kind": {initial_doc["official_kind"]: 1},
        "documents": [doc_entry],
        "repealed_documents_count": 0,
        "repealed_total_versions": 0,
        "repealed_total_renames": 0,
        "repealed_counts_by_kind": {},
        "repealed_documents": [],
        "attachments_summary": act_sum,
        "active_attachments_summary": act_sum,
        "repealed_attachments_summary": rep_sum,
        "archive_attachments_summary": sync_elis._merge_attachment_summaries(act_sum, rep_sum),
        "scheduled_versions": [],
        "unverified_missing": [],
        "holds": [],
    }
    (repo / "index.json").write_text(
        json.dumps(idx, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    sync_elis.run_git(git_bin, ["add", "."], cwd=repo)
    sync_elis._commit_with_date(git_bin, repo, "init", "2020-01-01")
    return repo, idx, git_bin


# V-01: Mandatory byte-for-byte rendering parity using decoupled pinned fixture (NO silent return!)
def test_sync_elis_matches_snlaw_rendering_byte_for_byte():
    repo_root = TOOLS_DIR.parent
    fixture_html = TOOLS_DIR / "fixtures" / "41130101250017-006.html"
    fixture_meta = TOOLS_DIR / "fixtures" / "41130101250017-006.meta.json"
    fixture_expected = TOOLS_DIR / "fixtures" / "41130101250017-006.expected.md"
    assert fixture_html.is_file(), "Mandatory pinned ELIS fixture missing"
    assert fixture_meta.is_file(), "Mandatory pinned ELIS fixture meta missing"
    assert fixture_expected.is_file(), "Mandatory pinned expected Markdown missing"

    raw = fixture_html.read_bytes()
    meta = json.loads(fixture_meta.read_text(encoding="utf-8"))
    pinned_ver = meta["version"]
    pinned_as_of = meta["as_of"]
    row = {
        "id": meta["id"],
        "listed_version": pinned_ver,
        "kind": meta["kind"],
        "department": meta["department"],
        "amendment_date": meta["amendment_date"],
        "change": meta["change"],
    }
    parsed = sync_elis.parse_elis_document(
        raw, row, meta, pinned_ver, pinned_as_of, is_current=True
    )
    rendered = sync_elis.render_markdown(parsed)
    assert rendered == fixture_expected.read_text(encoding="utf-8")

    # Also verify live repo parity only while index.json still holds this exact pinned version/as_of
    idx = json.loads((repo_root / "index.json").read_text(encoding="utf-8"))
    target = next((d for d in idx["documents"] if d["id"] == meta["id"]), None)
    if target is not None and str(target["version"]) == pinned_ver and idx.get("as_of") == pinned_as_of:
        assert rendered == (repo_root / target["path"]).read_text(encoding="utf-8")


def _mk_std_doc(
    ver: str = "001",
    name: str = "성남시 시험 조례",
    pub: str = "2020-01-01",
    eff: str = "2020-01-01",
    change: str = "제정",
    extra_body: str = "",
) -> tuple[bytes, dict]:
    raw = _elis_html(
        name,
        f"[시행 {eff}] ({change}) {pub.replace('-', '.')} 조례 제300{int(ver)}호",
        "<div id='0001001'><strong class='color-jo'>제1조(목적)</strong> 목적 본문이다.</div>"
        + extra_body,
    )
    doc = sync_elis.parse_elis_document(
        raw,
        {"id": "41130000000001", "kind": "조례", "department": "시험과"},
        _info("41130000000001", ver, raw),
        ver,
        "2026-12-19",
    )
    return raw, doc


# R-01: Attachment manifest comparison without baseline ZIP SHA + ZIP metadata-only + HOLD on failure
def test_r01_attachment_manifest_and_failure_hold(tmp_path: Path):
    raw, base = _mk_std_doc(
        extra_body="<div><a id='attList001' href=\"javascript:fnAttListDown('41130000000001','001','001')\">[별표] 기준</a></div>"
    )
    z1 = _make_zip({"[별표] 기준.txt": "기존 표".encode("utf-8")})
    z2 = _make_zip({"[별표] 기준.txt": "수정된 표".encode("utf-8")})
    repo, idx, _git = _init_temp_repo(tmp_path, base, zip_bytes=z1)
    # Remove baseline attachments_zip_sha256 to simulate baseline c28 index.json!
    idx["documents"][0].pop("attachments_zip_sha256", None)
    row = {"id": base["id"], "listed_version": "001", "kind": "조례", "name": base["name"], "department": "시험과"}

    class FakeHttp:
        def get(self, url):
            return raw

    # Changed attachment file content detected even without baseline ZIP SHA
    with patch.object(sync_elis, "fetch_attachment_zip", return_value=z2):
        plan = sync_elis.plan_sync_changes(idx, [row], "2026-12-27", FakeHttp(), verify_hashes=True)
    assert plan["unchanged"] == 0
    assert len(plan["corrections"]) == 1
    assert plan["corrections"][0]["_revision_kind"] == "attachment_correction"

    # Attachment fetch failure -> HOLD (never counted as unchanged)
    with patch.object(sync_elis, "fetch_attachment_zip", return_value=None):
        plan_fail = sync_elis.plan_sync_changes(idx, [row], "2026-12-27", FakeHttp(), verify_hashes=True)
    assert plan_fail["unchanged"] == 0
    assert any(h["reason"] == "attachment_fetch_failed" for h in plan_fail["holds"])

    # Same unpacked content with different ZIP bytes (compression/metadata-only) -> NOT a correction
    buf_alt = io.BytesIO()
    with zipfile.ZipFile(buf_alt, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[별표] 기준.txt", "기존 표".encode("utf-8"))
    z1_alt = buf_alt.getvalue()
    assert sync_elis.digest(z1_alt) != sync_elis.digest(z1)
    idx["documents"][0]["attachments_zip_sha256"] = sync_elis.digest(z1)
    with patch.object(sync_elis, "fetch_attachment_zip", return_value=z1_alt):
        plan_meta = sync_elis.plan_sync_changes(idx, [row], "2026-12-27", FakeHttp(), verify_hashes=True)
    assert plan_meta["unchanged"] == 1
    assert len(plan_meta["corrections"]) == 0
    assert len(plan_meta["zip_metadata_only"]) == 1

    # CSRF-only raw HTML change (identical rendered legal Markdown) -> NOT a false correction
    csrf_raw = raw.replace(b"<html>", b"<html><meta name='_csrf' content='new-uuid'/>")
    class CsrfHttp:
        def get(self, url):
            return csrf_raw
    with patch.object(sync_elis, "fetch_attachment_zip", return_value=z1):
        plan_csrf = sync_elis.plan_sync_changes(idx, [row], "2026-12-27", CsrfHttp(), verify_hashes=True)
    assert plan_csrf["unchanged"] == 1
    assert len(plan_csrf["corrections"]) == 0


# R-02: Scheduled-only state change commits and persists; repeated no-op stays idempotent
def test_r02_scheduled_only_commits_and_is_idempotent(tmp_path: Path):
    _, base = _mk_std_doc()
    repo, idx, git = _init_temp_repo(tmp_path, base)
    row = {"id": base["id"], "listed_version": "001", "kind": "조례", "name": base["name"], "department": "시험과"}
    sched = [{"id": base["id"], "version": "002", "name": base["name"], "kind": "조례"}]
    plan = sync_elis.plan_sync_changes(idx, [row], "2026-12-27", None, scheduled_rows=sched)
    res = sync_elis.apply_sync_commits(repo, idx, plan, dry_run=False, git_bin=git)
    assert res["committed"] is True
    assert res["state_changed"] is True
    assert res["scheduled_count"] == 1
    idx2 = json.loads((repo / "index.json").read_text(encoding="utf-8"))
    assert idx2["scheduled_versions"] == sched

    # Re-run identical input -> idempotent no-op
    plan2 = sync_elis.plan_sync_changes(idx2, [row], "2026-12-27", None, scheduled_rows=sched)
    res2 = sync_elis.apply_sync_commits(repo, idx2, plan2, dry_run=False, git_bin=git)
    assert res2["committed"] is False
    assert res2["state_changed"] is False


# R-03: Strict eligibility gates (future, missing dates, partial commencement, date boundaries)
def test_r03_future_unknown_and_partial_commencement_held(tmp_path: Path):
    _, base = _mk_std_doc()
    repo, idx, _git = _init_temp_repo(tmp_path, base)
    row_v2 = {"id": base["id"], "listed_version": "002", "kind": "조례", "name": base["name"], "department": "시험과"}

    # Future without earlier (synthetic boundary: 2026-12-31 vs 2027-01-01)
    fut_raw = _elis_html(
        base["name"],
        "[시행 2027.01.01] (일부개정) 2026.12.20 조례 제4500호",
        "<div id='0001001'><strong class='color-jo'>제1조(목적)</strong> 미래.</div>",
    )
    with patch.object(sync_elis, "_fetch_doc_version", return_value=(fut_raw, _info(base["id"], "002", fut_raw))):
        p_fut = sync_elis.plan_sync_changes(idx, [row_v2], "2026-12-31", None)
    assert p_fut["new_versions"] == []
    assert any(h["reason"] == "future_without_valid_earlier" for h in p_fut["holds"])

    # Same version becomes eligible on 2027-01-01
    with patch.object(sync_elis, "_fetch_doc_version", return_value=(fut_raw, _info(base["id"], "002", fut_raw))):
        p_ok = sync_elis.plan_sync_changes(idx, [row_v2], "2027-01-01", None)
    assert len(p_ok["new_versions"]) == 1
    assert p_ok["holds"] == []

    # Missing effective date -> HOLD
    unk_raw = _elis_html(
        base["name"],
        "(일부개정) 2026.12.20 조례 제4500호",
        "<div id='0001001'><strong class='color-jo'>제1조(목적)</strong> 미상.</div>",
    )
    with patch.object(sync_elis, "_fetch_doc_version", return_value=(unk_raw, _info(base["id"], "002", unk_raw))):
        p_unk = sync_elis.plan_sync_changes(idx, [row_v2], "2027-04-26", None)
    assert p_unk["new_versions"] == []
    assert any(h["reason"] == "missing_effective_or_promulgated" for h in p_unk["holds"])

    # Partial commencement -> HOLD
    part_raw = _elis_html(
        base["name"],
        "[시행 2026.12.20] (일부개정) 2026.12.20 조례 제4500호",
        "<div id='0001001'><strong class='color-jo'>제1조(목적)</strong> 본문.</div>"
        "<div id='BUC0001'><strong>부칙</strong><br/>각 호의 구분에 따른 날부터 시행한다.</div>",
    )
    with patch.object(sync_elis, "_fetch_doc_version", return_value=(part_raw, _info(base["id"], "002", part_raw))):
        p_part = sync_elis.plan_sync_changes(idx, [row_v2], "2026-12-27", None)
    assert p_part["new_versions"] == []
    assert any(h["reason"] == "partial_commencement_ambiguous" for h in p_part["holds"])


# R-04: Repeal list conflict / future repeal -> HOLD
def test_r04_repeal_verification_holds_conflicts(tmp_path: Path):
    _, base = _mk_std_doc()
    repo, idx, _git = _init_temp_repo(tmp_path, base)
    rep_row = {"id": base["id"], "listed_version": "002", "listed_label": "폐", "kind": "조례", "name": base["name"], "department": "시험과"}

    # Future repeal & non-repealed body -> HOLD
    bad_rep_raw = _elis_html(
        base["name"],
        "[시행 2027.01.01] (일부개정) 2026.12.20 조례 제4510호",
        "<div id='0001001'><strong class='color-jo'>제1조(목적)</strong> 존속.</div>",
    )
    with patch.object(sync_elis, "_fetch_doc_version", return_value=(bad_rep_raw, _info(base["id"], "002", bad_rep_raw))):
        p_bad = sync_elis.plan_sync_changes(idx, [], "2026-12-27", None, repealed_map={base["id"]: rep_row})
    assert p_bad["confirmed_repeals"] == []
    assert any(h["reason"] == "repeal_effective_in_future" for h in p_bad["holds"])

    # Valid past repeal with explicit repeal supplement -> CONFIRMED
    ok_rep_raw = _elis_html(
        base["name"],
        "[시행 2026.12.20] (폐지) 2026.12.20 조례 제4510호",
        "<div id='BUC0001'><strong>부칙 &lt;폐지 2026.12.20. 조례 제4510호&gt;</strong><br/>이 조례는 폐지한다.</div>",
    )
    with patch.object(sync_elis, "_fetch_doc_version", return_value=(ok_rep_raw, _info(base["id"], "002", ok_rep_raw))):
        p_ok = sync_elis.plan_sync_changes(idx, [], "2026-12-27", None, repealed_map={base["id"]: rep_row})
    assert len(p_ok["confirmed_repeals"]) == 1
    assert p_ok["holds"] == []


# R-05, R-06, R-07, R-08: Revision invariant, atomic rename hold, repeal move + verify_archive
def test_r05_r06_r07_r08_invariants_and_archive_verifier(tmp_path: Path):
    raw, base = _mk_std_doc(
        extra_body="<div><a id='attList001' href=\"javascript:fnAttListDown('41130000000001','001','001')\">[별표] 기준</a></div>"
    )
    z1 = _make_zip({"별표.txt": "기존 자료".encode("utf-8")})
    repo, idx, git = _init_temp_repo(tmp_path, base, zip_bytes=z1)
    assert verify_archive.verify_archive(repo)["ok"] is True

    # R-05: same-histNo correction appends revision so current == versions[-1]
    corr = {**base, "sha256": "b" * 64, "_is_correction": True, "_revision_kind": "content_correction",
            "sections": ["## 제1조(목적)\n정정됨.", "## 별표·서식\n- [별표] 기준"]}
    sync_elis.apply_sync_commits(repo, idx, {
        "as_of": "2026-12-27", "unchanged": 0, "new_versions": [], "corrections": [corr],
        "confirmed_repeals": [], "unverified_missing": [], "holds": [], "scheduled_versions": [],
    }, git_bin=git)
    idx_c = json.loads((repo / "index.json").read_text(encoding="utf-8"))
    e = idx_c["documents"][0]
    assert e["sha256"] == e["versions"][-1]["sha256"] == "b" * 64
    assert e["exported_versions"] == len(e["versions"]) == 2
    assert verify_archive.verify_archive(repo)["ok"] is True

    # R-06: rename with failed attachment fetch -> HOLD, old files untouched
    _, renamed = _mk_std_doc(
        ver="002", name="성남시 개명 조례", pub="2026-12-27", eff="2026-12-27", change="일부개정",
        extra_body="<div><a id='attList001' href=\"javascript:fnAttListDown('41130000000001','002','001')\">[별표] 기준</a></div>",
    )
    renamed["_attachment_fetch_state"] = "failed"
    res_hold = sync_elis.apply_sync_commits(repo, idx_c, {
        "as_of": "2026-12-27", "unchanged": 0, "new_versions": [renamed], "corrections": [],
        "confirmed_repeals": [], "unverified_missing": [], "holds": [], "scheduled_versions": [],
    }, git_bin=git)
    assert res_hold["holds_count"] == 1
    assert (repo / e["path"]).is_file()
    assert (repo / e["attachments"][0]["original_path"]).is_file()
    assert verify_archive.verify_archive(repo)["ok"] is True

    # R-07: confirmed repeal moves 본문.md & 별표/, rewrites paths, fixes counts/summaries
    idx_pre = json.loads((repo / "index.json").read_text(encoding="utf-8"))
    rep_raw = _elis_html(
        base["name"],
        "[시행 2026.12.28] (폐지) 2026.12.28 조례 제4510호",
        "<div id='BUC0001'><strong>부칙 &lt;폐지 2026.12.28. 조례 제4510호&gt;</strong><br/>이 조례는 폐지한다.</div>",
    )
    rep_doc = sync_elis.parse_elis_document(
        rep_raw, {"id": base["id"], "kind": "조례", "department": "시험과"},
        _info(base["id"], "003", rep_raw), "003", "2026-12-28",
    )
    sync_elis.apply_sync_commits(repo, idx_pre, {
        "as_of": "2026-12-28", "unchanged": 0, "new_versions": [], "corrections": [],
        "confirmed_repeals": [{
            "id": base["id"], "name": base["name"], "official_kind": "조례",
            "path": idx_pre["documents"][0]["path"], "rep_doc": rep_doc,
            "repeal_basis": {"label": "폐", "repeal_date": "2026-12-28"},
        }],
        "unverified_missing": [], "holds": [], "scheduled_versions": [],
    }, git_bin=git)
    idx_r = json.loads((repo / "index.json").read_text(encoding="utf-8"))
    re_entry = idx_r["repealed_documents"][0]
    assert (repo / re_entry["attachments"][0]["original_path"]).is_file()
    assert re_entry["attachments"][0]["original_path"].startswith("경기도/성남시/폐지/")
    assert re_entry["exported_versions"] == len(re_entry["versions"]) == 3
    assert len(re_entry["merged_from"]) == 2
    assert idx_r["active_attachments_summary"]["total_files"] == 0
    assert idx_r["repealed_attachments_summary"]["total_files"] == 1
    assert idx_r["archive_attachments_summary"]["total_files"] == 1
    v_res = verify_archive.verify_archive(repo)
    assert v_res["ok"] is True, v_res["errors"]


# C-01: All original 5 + 4 new checker counterexamples
def test_c01_check_pr_all_counterexamples(tmp_path: Path):
    git_bin = check_pr.resolve_git_bin()
    repo = tmp_path / "pr_repo"
    repo.mkdir()
    subprocess.run([git_bin, "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run([git_bin, "config", "user.name", "Test"], cwd=repo, check=True)
    subprocess.run([git_bin, "config", "user.email", "test@local"], cwd=repo, check=True)

    def write_md(rel: str, name: str, body: str, status: str = "시행"):
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(
            f"---\n자치법규명: '{name}'\n자치법규종류: '조례'\n지자체기관명: '경기도 성남시'\n"
            f"소관부서: '시험과'\n공포일자: 2026-01-01\n공포번호: '100'\n시행일자: 2026-01-01\n"
            f"제개정구분: '제정'\n상태: '{status}'\n기준일: 2026-12-19\nelis_alr_no: '1'\n"
            f"elis_hist_no: '001'\n연혁건수: 1\n원문_sha256: 'abc'\n출처: 'https://www.elis.go.kr'\n---\n\n"
            f"# {name}\n\n{body}\n",
            encoding="utf-8",
        )

    write_md("경기도/성남시/폐지/조례/성남시 옛 조례/본문.md", "성남시 옛 조례", "## 제1조(목적)\n내용.", status="폐지")
    rel_a = "경기도/성남시/조례/성남시 테스트 조례/본문.md"
    write_md(
        rel_a,
        "성남시 테스트 조례",
        "## 제1조(단항)\n"
        "1. 첫째 호.\n"
        "2. 삭제\n"
        "제1조부터 제3조까지 및 제1조~제3조를 적용한다.\n"
        "법 제1조부터 제3조까지를 적용한다.\n"
        "「성남시 존재하지 않는 조례」 제1조와 「성남시 옛 조례」를 본다.\n"
        "제1조제2항, 제1조제9호, 제1조제2호, 제1조제1항제2호의2, 제3조제2항제5호를 따른다.\n\n"
        "## 제2조(삭제조문)\n<삭제 2024.01.01>\n\n"
        "## 제3조(중복항)\n① 가\n② 나\n② 다\n1. 호 하나.",
    )
    subprocess.run([git_bin, "add", "."], cwd=repo, check=True)
    subprocess.run([git_bin, "commit", "-m", "base"], cwd=repo, check=True, capture_output=True)

    corpus = check_pr.load_corpus_provisions(repo)
    repealed = check_pr.load_repealed_provisions(repo)
    errs, warns = check_pr.validate_file(repo, rel_a, corpus, repealed_corpus=repealed, base_ref="HEAD", git_bin=git_bin)
    assert errs == []
    assert any("중복 항 번호" in w and "제3조" in w for w in warns)
    assert any("삭제 조문 포함" in w and "제1조부터 제3조까지" in w and "제2조" in w for w in warns)
    assert any("삭제 조문 포함" in w and "제1조~제3조" in w and "제2조" in w for w in warns)
    assert any("외부/상위법령 범위 인용 보류" in w for w in warns)
    assert not any("내부 범위 인용 확인 필요" in w and "제1조부터 제3조까지" in w for w in warns)
    assert any("존재하지 않는 성남시 자치법규 인용" in w and "성남시 존재하지 않는 조례" in w for w in warns)
    assert any("폐지된 성남시 자치법규 인용" in w and "성남시 옛 조례" in w for w in warns)
    assert any("제1조제2항" in w and "단항 조문" in w for w in warns)
    assert any("제1조제9호" in w for w in warns)
    assert any("삭제 호" in w and "제1조제2호" in w for w in warns)
    assert any("제1조제1항제2호의2" in w for w in warns)
    assert any("제3조제2항제5호" in w for w in warns)


# C-02 & C-03: Mixed HWPX BEFORE/CELL/AFTER + merged cells partial + signature-first routing
def test_c02_c03_hwpx_mixed_and_signature_routing():
    hwpx = _make_zip({
        "Contents/section0.xml": (
            b"<sec><p><run><t>BEFORE</t>"
            b"<tbl><tr><tc><p><run><t>CELL</t></run></p></tc></tr></tbl>"
            b"<t>AFTER</t></run></p></sec>"
        )
    })
    ext, st, md = sync_elis.extract_attachment_markdown("fixture.bin", hwpx)
    assert ext == "hwpx" and st == "ok"
    assert md.index("BEFORE") < md.index("CELL") < md.index("AFTER")

    hwpx_merged = _make_zip({
        "Contents/section0.xml": (
            b"<sec><p><run><tbl><tr><tc><cellSpan colSpan='2' rowSpan='1'/>"
            b"<p><run><t>MERGED</t></run></p></tc></tr></tbl></run></p></sec>"
        )
    })
    ext2, st2, md2 = sync_elis.extract_attachment_markdown("merged.hwp", hwpx_merged)
    assert ext2 == "hwpx" and st2 == "partial" and "merged_cells" in md2

    random_zip = _make_zip({"hello.txt": b"not hwpx"})
    ext3, st3, _ = sync_elis.extract_attachment_markdown("random.hwp", random_zip)
    assert ext3 == "zip_archive" and st3 == "unsupported_archive"

    ext4, st4, _ = sync_elis.extract_attachment_markdown("mystery.bin", b"\x00\x01\x02\x03\x99\x88")
    assert ext4 == "unknown_binary" and st4 == "hold_unknown_format"


# ---------------------------------------------------------------------------
# Archive v3 Regression Tests (N-01 through N-07)
# ---------------------------------------------------------------------------

def test_n01_zip_duplicate_entry_names_and_stem_collisions(tmp_path: Path):
    _, base = _mk_std_doc(
        extra_body="<div><a id='attList001' href=\"javascript:fnAttListDown('41130000000001','001','001')\">dup</a></div>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("dup.txt", b"first")
        zf.writestr("dup.txt", b"second")
        zf.writestr("CASE.txt", b"upper")
        zf.writestr("case.txt", b"lower")
        zf.writestr("same_stem.hwp", b"hwp-content")
        zf.writestr("same_stem.hwpx", b"hwpx-content")
    dup_zip = buf.getvalue()

    repo, idx, _git = _init_temp_repo(tmp_path, base, zip_bytes=dup_zip)
    atts = idx["documents"][0]["attachments"]
    assert len(atts) == 6
    orig_paths = [a["original_path"] for a in atts]
    md_paths = [a["markdown_path"] for a in atts]
    assert len(set(orig_paths)) == 6
    assert len(set(md_paths)) == 6

    contents = sorted((repo / a["original_path"]).read_bytes() for a in atts)
    assert contents == sorted([b"first", b"second", b"upper", b"lower", b"hwp-content", b"hwpx-content"])
    assert all(a.get("name_collision_resolved") is True for a in atts)
    assert len({a["entry_id"] for a in atts}) == 6

    v_res = verify_archive.verify_archive(repo)
    assert v_res["ok"] is True, v_res["errors"]


def test_n02_atomic_staging_and_full_rollback(tmp_path: Path):
    _, base = _mk_std_doc(
        extra_body="<div><a id='attList001' href=\"javascript:fnAttListDown('41130000000001','001','001')\">ok</a></div>"
    )
    good_zip = _make_zip({"ok.txt": b"original-attachment"})
    repo, idx, git = _init_temp_repo(tmp_path, base, zip_bytes=good_zip)
    orig_head = sync_elis.run_git(git, ["rev-parse", "HEAD"], cwd=repo).stdout.strip()
    orig_index_bytes = (repo / "index.json").read_bytes()
    orig_body_path = repo / idx["documents"][0]["path"]
    orig_body_bytes = orig_body_path.read_bytes()
    orig_att_path = repo / idx["documents"][0]["attachments"][0]["original_path"]
    orig_att_bytes = orig_att_path.read_bytes()

    def assert_repo_untouched():
        assert sync_elis.run_git(git, ["rev-parse", "HEAD"], cwd=repo).stdout.strip() == orig_head
        assert sync_elis.run_git(git, ["status", "--porcelain"], cwd=repo).stdout.strip() == ""
        assert (repo / "index.json").read_bytes() == orig_index_bytes
        assert orig_body_path.read_bytes() == orig_body_bytes
        assert orig_att_path.read_bytes() == orig_att_bytes

    # 1. Corrupt ZIP on same-path update
    corr_bad = {
        **base,
        "sha256": "c" * 64,
        "sections": ["## 제1조(목적)\n수정.", "## 별표·서식\n- ok"],
        "_is_correction": True,
        "_revision_kind": "attachment_correction",
        "_zip_bytes": b"NOT-A-ZIP",
        "_attachment_fetch_state": "available",
    }
    with pytest.raises(zipfile.BadZipFile):
        sync_elis.apply_sync_commits(repo, idx, {
            "as_of": "2026-12-27", "unchanged": 0, "new_versions": [], "corrections": [corr_bad],
            "confirmed_repeals": [], "unverified_missing": [], "holds": [], "scheduled_versions": [],
        }, git_bin=git)
    assert_repo_untouched()

    # 2. Bad CRC ZIP on rename
    bad_crc_buf = bytearray(good_zip)
    # Flip a byte inside the compressed/stored payload area to break CRC32
    idx_payload = bad_crc_buf.find(b"original-attachment")
    assert idx_payload > 0
    bad_crc_buf[idx_payload] ^= 0xFF
    _, renamed_bad = _mk_std_doc(
        ver="002", name="성남시 개명 실패 조례", pub="2026-12-27", eff="2026-12-27", change="일부개정",
        extra_body="<div><a id='attList001' href=\"javascript:fnAttListDown('41130000000001','002','001')\">ok</a></div>",
    )
    renamed_bad["_zip_bytes"] = bytes(bad_crc_buf)
    renamed_bad["_attachment_fetch_state"] = "available"
    with pytest.raises(zipfile.BadZipFile):
        sync_elis.apply_sync_commits(repo, idx, {
            "as_of": "2026-12-27", "unchanged": 0, "new_versions": [renamed_bad], "corrections": [],
            "confirmed_repeals": [], "unverified_missing": [], "holds": [], "scheduled_versions": [],
        }, git_bin=git)
    assert_repo_untouched()

    # 3. Simulated mid-write/commit failure on reclass (조례 -> 규칙) triggers full rollback
    raw_reclass = _elis_html(
        "성남시 재분류 규칙",
        "[시행 2026.12.27] (일부개정) 2026.12.27 규칙 제9001호",
        "<div id='0001001'><strong class='color-jo'>제1조(목적)</strong> 재분류.</div>"
        "<div><a id='attList001' href=\"javascript:fnAttListDown('41130000000001','002','001')\">ok</a></div>",
    )
    reclass_doc = sync_elis.parse_elis_document(
        raw_reclass, {"id": base["id"], "kind": "규칙", "department": "시험과"},
        _info(base["id"], "002", raw_reclass), "002", "2026-12-27",
    )
    reclass_doc["_zip_bytes"] = _make_zip({"ok.txt": b"new-reclass-attachment"})
    reclass_doc["_attachment_fetch_state"] = "available"
    real_commit = sync_elis._commit_with_date
    call_count = {"n": 0}
    def boom_on_second_commit(*args, **kwargs):
        call_count["n"] += 1
        if call_count["n"] == 1:
            raise OSError("simulated commit disk failure")
        return real_commit(*args, **kwargs)
    with patch.object(sync_elis, "_commit_with_date", side_effect=boom_on_second_commit):
        with pytest.raises(OSError, match="simulated commit disk failure"):
            sync_elis.apply_sync_commits(repo, idx, {
                "as_of": "2026-12-27", "unchanged": 0, "new_versions": [reclass_doc], "corrections": [],
                "confirmed_repeals": [], "unverified_missing": [], "holds": [], "scheduled_versions": [],
            }, git_bin=git)
    assert_repo_untouched()
    assert not (repo / "경기도/성남시/규칙/성남시 재분류 규칙").exists()


def test_n03_same_histno_eligibility_gate_real_and_mocked(tmp_path: Path):
    raw_base, base = _mk_std_doc()
    repo, idx, _git = _init_temp_repo(tmp_path, base)
    row = {"id": base["id"], "listed_version": "001", "kind": "조례", "name": base["name"], "department": "시험과"}

    # Real HTML parser cases
    real_cases = {
        "future": _elis_html(
            base["name"], "[시행 2027.06.01] (제정) 2020.01.01 조례 제3001호",
            "<div id='0001001'><strong class='color-jo'>제1조(목적)</strong> 미래.</div>",
        ),
        "missing_effective": _elis_html(
            base["name"], "(제정) 2020.01.01 조례 제3001호",
            "<div id='0001001'><strong class='color-jo'>제1조(목적)</strong> 미상.</div>",
        ),
        "repealed": _elis_html(
            base["name"], "[시행 2020.01.01] (폐지) 2020.01.01 조례 제3001호",
            "<div id='BUC0001'><strong>부칙</strong><br/>이 조례는 폐지한다.</div>",
        ),
        "partial": _elis_html(
            base["name"], "[시행 2020.01.01] (제정) 2020.01.01 조례 제3001호",
            "<div id='0001001'><strong class='color-jo'>제1조(목적)</strong> 본문.</div>"
            "<div id='BUC0001'><strong>부칙</strong><br/>이 조례는 공포한 날부터 시행한다. 다만, 제3조는 2027년 1월 1일부터 시행한다.</div>",
        ),
    }
    for label, html_bytes in real_cases.items():
        class HtmlHttp:
            def get(self, url, payload=html_bytes):
                return payload
        plan = sync_elis.plan_sync_changes(idx, [row], "2026-12-27", HtmlHttp(), verify_hashes=True, repo_dir=repo)
        assert plan["corrections"] == [], f"{label} real HTML promoted to correction"
        assert len(plan["holds"]) == 1, f"{label} real HTML missing HOLD"

    # Mocked parse_elis_document boundary cases
    class BaseHttp:
        def get(self, url):
            return raw_base
    mock_cases = {
        "future": {**base, "effective": "2027-06-01", "sha256": "1" * 64},
        "missing_effective": {**base, "effective": None, "sha256": "2" * 64},
        "repealed": {**base, "status": "폐지", "sha256": "3" * 64},
        "partial": {
            **base,
            "sha256": "4" * 64,
            "sections": [
                "## 제1조(목적)\n본문.",
                "## 부칙\n이 조례는 공포한 날부터 시행한다. 다만, 제3조의 개정규정은 2027년 1월 1일부터 시행한다.",
            ],
        },
    }
    for label, mocked in mock_cases.items():
        with patch.object(sync_elis, "parse_elis_document", return_value=mocked):
            plan = sync_elis.plan_sync_changes(idx, [row], "2026-12-27", BaseHttp(), verify_hashes=True, repo_dir=repo)
        assert plan["corrections"] == [], f"{label} mocked parse promoted to correction"
        assert len(plan["holds"]) == 1, f"{label} mocked parse missing HOLD"


def test_n04_partial_commencement_proviso_patterns():
    assert sync_elis._has_partial_commencement({
        "version_text": "",
        "sections": ["## 부칙\n이 조례는 공포한 날부터 시행한다. 다만, 제3조는 2027년 1월 1일부터 시행한다."],
    }) is True
    assert sync_elis._has_partial_commencement({
        "version_text": "",
        "sections": ["## 부칙\n이 조례는 공포한 날부터 시행한다. 다만, 제3조의 개정규정은 2027년 1월 1일부터 시행한다."],
    }) is True
    assert sync_elis._has_partial_commencement({
        "version_text": "",
        "sections": ["## 부칙\n제1조(시행일) 이 규칙은 공포한 날부터 시행한다. 다만, 별표 1의 개정규정은 공포 후 1년이 경과한 날부터 시행한다."],
    }) is True
    assert sync_elis._has_partial_commencement({
        "version_text": "",
        "sections": ["## 부칙\n제1조(시행일) 이 조례는 공포한 날부터 시행한다."],
    }) is False


def test_n05_verify_archive_rejects_all_five_tamperings(tmp_path: Path):
    _, base = _mk_std_doc(
        extra_body="<div><a id='attList001' href=\"javascript:fnAttListDown('41130000000001','001','001')\">ok</a></div>"
    )
    good_zip = _make_zip({"ok.txt": b"data"})
    base_repo, _, _ = _init_temp_repo(tmp_path, base, zip_bytes=good_zip)
    assert verify_archive.verify_archive(base_repo)["ok"] is True

    def run_tamper(label: str, fn) -> dict:
        t_repo = tmp_path / f"tamper_{label}"
        shutil.copytree(base_repo, t_repo)
        t_idx = json.loads((t_repo / "index.json").read_text(encoding="utf-8"))
        fn(t_idx)
        (t_repo / "index.json").write_text(json.dumps(t_idx, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return verify_archive.verify_archive(t_repo)

    r1 = run_tamper("current_mismatch", lambda i: i["documents"][0].update({"version": "999", "effective": "2099-01-01", "status": "폐지"}))
    assert not r1["ok"] and any("versions[-1]" in e for e in r1["errors"])

    def drop_hashes(i):
        i["documents"][0].pop("markdown_sha256", None)
        i["documents"][0].pop("substantive_sha256", None)
        i["documents"][0].pop("attachment_manifest_sha256", None)
        i["documents"][0]["attachments"][0].pop("markdown_sha256", None)
    r2 = run_tamper("missing_hashes", drop_hashes)
    assert not r2["ok"] and any("missing required field" in e for e in r2["errors"])

    def tamper_summary(i):
        i["active_attachments_summary"]["by_extractor_status"] = {"fake:ok": 999}
        i["version_counts_by_kind"] = {"조례": 999}
    r3 = run_tamper("summary_tamper", tamper_summary)
    assert not r3["ok"] and any("by_extractor_status" in e for e in r3["errors"]) and any("version_counts_by_kind" in e for e in r3["errors"])

    def tamper_att_src(i):
        i["documents"][0]["attachments"][0]["source_alr_no"] = "99999999999999"
        i["documents"][0]["attachments"][0]["source_hist_no"] = "999"
    r4 = run_tamper("att_source_tamper", tamper_att_src)
    assert not r4["ok"] and any("source_alr_no" in e for e in r4["errors"]) and any("source_hist_no" in e for e in r4["errors"])

    def dup_body(i):
        dup = json.loads(json.dumps(i["documents"][0]))
        dup["id"] = "41130000000002"
        dup["source_url"] = sync_elis.body_url("41130000000002", "001")
        dup.pop("attachments", None)
        dup.pop("attachment_manifest_sha256", None)
        dup["attachment_status"] = "no_attachment"
        i["documents"].append(dup)
        i["total_documents"] = 2
        i["total_versions"] = 2
        i["counts_by_kind"]["조례"] = 2
        i["version_counts_by_kind"]["조례"] = 2
    r5 = run_tamper("dup_body_path", dup_body)
    assert not r5["ok"] and any("duplicate body path" in e for e in r5["errors"])


def test_n06_substantive_hash_immune_to_global_as_of_and_csrf(tmp_path: Path):
    raw, base = _mk_std_doc()
    repo, idx, git = _init_temp_repo(tmp_path, base)
    # Verify exact parity between doc-based and markdown-based substantive hashes
    md_text = (repo / idx["documents"][0]["path"]).read_text(encoding="utf-8")
    assert sync_elis.compute_substantive_content_hash(base) == sync_elis.compute_substantive_hash_from_markdown(md_text)

    # Bump global as_of & rotate CSRF token -> unchanged=1, corrections=0
    idx["as_of"] = "2026-12-27"
    csrf_raw = raw.replace(b"<html>", b"<html><meta name='_csrf' content='rotated-uuid'/>")
    row = {"id": base["id"], "listed_version": "001", "kind": "조례", "name": base["name"], "department": "시험과"}

    class CsrfHttp:
        def get(self, url):
            return csrf_raw
    plan = sync_elis.plan_sync_changes(idx, [row], "2026-12-27", CsrfHttp(), verify_hashes=True, repo_dir=repo)
    assert plan["unchanged"] == 1
    assert plan["corrections"] == []

    # Substantive text change -> detected as correction
    changed_raw = raw.replace("목적 본문이다.".encode("utf-8"), "목적 본문이 변경되었다.".encode("utf-8"))
    class ChangedHttp:
        def get(self, url):
            return changed_raw
    plan_chg = sync_elis.plan_sync_changes(idx, [row], "2026-12-27", ChangedHttp(), verify_hashes=True, repo_dir=repo)
    assert len(plan_chg["corrections"]) == 1

    # State-only update preserves data as_of and appends state_history
    idx_orig = json.loads((repo / "index.json").read_text(encoding="utf-8"))
    sched = [{"id": base["id"], "version": "002", "name": base["name"], "kind": "조례"}]
    plan_state = sync_elis.plan_sync_changes(idx_orig, [row], "2026-12-27", None, scheduled_rows=sched)
    res_state = sync_elis.apply_sync_commits(repo, idx_orig, plan_state, git_bin=git)
    assert res_state["committed"] is True
    idx_after = json.loads((repo / "index.json").read_text(encoding="utf-8"))
    assert idx_after["as_of"] == "2026-12-19"
    assert idx_after["state_observed_as_of"] == "2026-12-27"
    assert len(idx_after["state_history"]) == 1
    assert idx_after["documents"][0]["exported_versions"] == 1


def test_n07_build_handover_commit_pinned_and_dirty_rejected(tmp_path: Path):
    _, base = _mk_std_doc(ver="001")
    repo, idx, git = _init_temp_repo(tmp_path, base)
    base_sha = sync_elis.run_git(git, ["rev-parse", "HEAD"], cwd=repo).stdout.strip()

    # Commit a rename (001 -> 002) to verify structured delta preserves old/new paths
    _, renamed = _mk_std_doc(ver="002", name="성남시 개명 조례", pub="2026-12-27", eff="2026-12-27", change="일부개정")
    sync_elis.apply_sync_commits(repo, idx, {
        "as_of": "2026-12-27", "unchanged": 0, "new_versions": [renamed], "corrections": [],
        "confirmed_repeals": [], "unverified_missing": [], "holds": [], "scheduled_versions": [],
    }, git_bin=git)
    head_sha = sync_elis.run_git(git, ["rev-parse", "HEAD"], cwd=repo).stdout.strip()

    # Dirty working tree index with bogus version 999
    dirty_idx = json.loads((repo / "index.json").read_text(encoding="utf-8"))
    dirty_idx["documents"][0]["version"] = "999"
    (repo / "index.json").write_text(json.dumps(dirty_idx, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # Default MUST reject dirty working tree
    with pytest.raises(RuntimeError, match="dirty working tree rejected"):
        build_handover.build_handover(repo, tmp_path / "ho_fail", baseline_commit=base_sha)

    # With allow_dirty=True, MUST read strictly from HEAD (002, never 999)
    h1 = build_handover.build_handover(repo, tmp_path / "ho_1", baseline_commit=base_sha, allow_dirty=True)
    h2 = build_handover.build_handover(repo, tmp_path / "ho_2", baseline_commit=base_sha, allow_dirty=True)
    assert h1 == h2  # deterministic byte-identical hashes

    ledger = json.loads((tmp_path / "ho_1" / "archive_inventory_ledger.json").read_text(encoding="utf-8"))
    assert ledger["candidate_commit"] == head_sha
    assert ledger["active_documents"][0]["version"] == "002"

    delta_records = [
        json.loads(line)
        for line in (tmp_path / "ho_1" / "repository_delta.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    doc_deltas = [r for r in delta_records if r.get("record_type") == "document_delta"]
    assert any(
        r["id"] == base["id"]
        and "renamed" in r["change_kinds"]
        and "version_changed" in r["change_kinds"]
        and r["old_path"] != r["new_path"]
        for r in doc_deltas
    )
