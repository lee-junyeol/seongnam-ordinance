from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import check_pr  # noqa: E402
import sync_elis  # noqa: E402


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


def _init_temp_repo(tmp_path: Path, initial_doc: dict) -> tuple[Path, dict, str]:
    git_bin = sync_elis.resolve_git_bin()
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    sync_elis.run_git(git_bin, ["init", "-b", "main"], cwd=repo)
    sync_elis.run_git(git_bin, ["config", "user.name", "Test"], cwd=repo)
    sync_elis.run_git(git_bin, ["config", "user.email", "test@local"], cwd=repo)

    rel = sync_elis.doc_relpath(initial_doc)
    target = repo / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(sync_elis.render_markdown(initial_doc), encoding="utf-8")

    idx = {
        "mode": "history",
        "as_of": "2026-12-19",
        "institution": "경기도 성남시",
        "total_documents": 1,
        "total_versions": 1,
        "total_renames": 0,
        "counts_by_kind": {initial_doc["official_kind"]: 1},
        "version_counts_by_kind": {initial_doc["official_kind"]: 1},
        "documents": [
            {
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
                "history_count": initial_doc["history_count"],
                "exported_versions": 1,
                "sha256": initial_doc["sha256"],
                "source_url": initial_doc["source_url"],
                "path": rel,
                "versions": [
                    {
                        "version": initial_doc["version"],
                        "name": initial_doc["name"],
                        "official_kind": initial_doc["official_kind"],
                        "promulgated": initial_doc["promulgated"],
                        "effective": initial_doc["effective"],
                        "number": initial_doc["number"],
                        "change": initial_doc["change"],
                        "status": initial_doc["status"],
                        "sha256": initial_doc["sha256"],
                        "source_url": initial_doc["source_url"],
                        "path": rel,
                        "previous_path": None,
                    }
                ],
            }
        ],
    }
    (repo / "index.json").write_text(
        json.dumps(idx, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    sync_elis.run_git(git_bin, ["add", "."], cwd=repo)
    sync_elis._commit_with_date(git_bin, repo, "init", "2020-01-01")
    return repo, idx, git_bin


def test_sync_elis_matches_snlaw_rendering_byte_for_byte():
    repo_root = TOOLS_DIR.parent
    raw_dir = repo_root.parent / "phase-2.0.2" / "raw" / "elis"
    index_path = repo_root / "index.json"
    if not (raw_dir.exists() and index_path.exists()):
        return

    idx = json.loads(index_path.read_text(encoding="utf-8"))
    target = next(d for d in idx["documents"] if d["id"] == "41130101250017")
    raw_path = raw_dir / f"{target['id']}-{target['version']}.html"
    if not raw_path.exists():
        return

    raw = raw_path.read_bytes()
    meta = json.loads(raw_path.with_suffix(".meta.json").read_text(encoding="utf-8"))
    row = {
        "id": target["id"],
        "listed_version": target["version"],
        "kind": target["official_kind"],
        "department": target["department"],
        "amendment_date": target["promulgated"],
        "change": target["change"],
    }
    parsed = sync_elis.parse_elis_document(
        raw, row, meta, target["version"], idx["as_of"], is_current=True
    )
    expected = (repo_root / target["path"]).read_text(encoding="utf-8")
    assert sync_elis.render_markdown(parsed) == expected


def test_sync_elis_add_rename_delete_and_dry_run(tmp_path: Path):
    shared_body = "".join(
        f"<div id='000{i}001'><strong class='color-jo'>제{i}조(규정{i})</strong> 공통 조문 내용이다 {i}.</div>"
        for i in range(2, 10)
    )
    old_raw = _elis_html(
        "성남시 기존 조례",
        "[시행 2020.01.01] (제정) 2020.01.01 조례 제3000호",
        "<div id='0001001'><strong class='color-jo'>제1조(목적)</strong> 구 목적.</div>"
        + shared_body,
    )
    old_doc = sync_elis.parse_elis_document(
        old_raw,
        {"id": "100", "kind": "조례", "department": "기획과"},
        _info("100", "001", old_raw),
        "001",
        "2026-12-19",
    )
    repo, idx, git_bin = _init_temp_repo(tmp_path, old_doc)

    # Plan: rename 100 v002 + add new doc 200 v001
    new_100_raw = _elis_html(
        "성남시 개명 조례",
        "[시행 2026.12.20] (일부개정) 2026.12.20 조례 제4500호",
        "<div id='0001001'><strong class='color-jo'>제1조(목적)</strong> 신 목적.</div>"
        + shared_body,
    )
    doc_100_v2 = sync_elis.parse_elis_document(
        new_100_raw,
        {"id": "100", "kind": "조례", "department": "기획과"},
        _info("100", "002", new_100_raw),
        "002",
        "2026-12-27",
    )
    doc_200_raw = _elis_html(
        "성남시 신규 조례",
        "[시행 2026.12.22] (제정) 2026.12.22 조례 제4501호",
        "<div id='0001001'><strong class='color-jo'>제1조(목적)</strong> 신규.</div>",
    )
    doc_200 = sync_elis.parse_elis_document(
        doc_200_raw,
        {"id": "200", "kind": "조례", "department": "총무과"},
        _info("200", "001", doc_200_raw),
        "001",
        "2026-12-27",
    )
    plan = {
        "as_of": "2026-12-27",
        "unchanged": 0,
        "new_docs": [doc_200],
        "new_versions": [doc_100_v2, doc_200],
        "removals": [],
    }

    # Dry-run leaves repo untouched
    head_before = sync_elis.run_git(git_bin, ["rev-parse", "HEAD"], cwd=repo).stdout.strip()
    dry = sync_elis.apply_sync_commits(repo, idx, plan, dry_run=True, git_bin=git_bin)
    assert dry["committed"] is False
    assert sync_elis.run_git(git_bin, ["rev-parse", "HEAD"], cwd=repo).stdout.strip() == head_before

    # Real apply commits rename + new doc + metadata
    applied = sync_elis.apply_sync_commits(repo, idx, plan, dry_run=False, git_bin=git_bin)
    assert applied["committed"] is True
    assert applied["renames_count"] == 1
    assert not (repo / "경기도/성남시/조례/성남시 기존 조례/본문.md").exists()
    assert (repo / "경기도/성남시/조례/성남시 개명 조례/본문.md").is_file()
    assert (repo / "경기도/성남시/조례/성남시 신규 조례/본문.md").is_file()

    follow = sync_elis.run_git(
        git_bin,
        ["log", "--follow", "--oneline", "--", "경기도/성남시/조례/성남시 개명 조례/본문.md"],
        cwd=repo,
    ).stdout.strip().splitlines()
    assert len(follow) == 2

    updated_idx = json.loads((repo / "index.json").read_text(encoding="utf-8"))
    assert updated_idx["total_documents"] == 2
    assert updated_idx["total_versions"] == 3
    assert updated_idx["total_renames"] == 1

    # Removal commit
    rem_plan = {
        "as_of": "2026-12-28",
        "unchanged": 1,
        "new_docs": [],
        "new_versions": [],
        "removals": [
            {
                "id": "200",
                "name": "성남시 신규 조례",
                "official_kind": "조례",
                "path": "경기도/성남시/조례/성남시 신규 조례/본문.md",
            }
        ],
    }
    rem_res = sync_elis.apply_sync_commits(repo, updated_idx, rem_plan, dry_run=False, git_bin=git_bin)
    assert rem_res["committed"] is True
    assert not (repo / "경기도/성남시/조례/성남시 신규 조례/본문.md").exists()
    repealed_file = repo / "경기도/성남시/폐지/조례/성남시 신규 조례/본문.md"
    assert repealed_file.is_file()
    assert "상태: '폐지'" in repealed_file.read_text(encoding="utf-8")
    final_idx = json.loads((repo / "index.json").read_text(encoding="utf-8"))
    assert final_idx["total_documents"] == 1
    assert final_idx["repealed_documents_count"] == 1


def _sample_md(name: str, body: str, kind: str = "조례") -> str:
    return (
        "---\n"
        f"자치법규명: '{name}'\n"
        f"자치법규종류: '{kind}'\n"
        "지자체기관명: '경기도 성남시'\n"
        "소관부서: '기획과'\n"
        "공포일자: 2026-01-01\n"
        "공포번호: '100'\n"
        "시행일자: 2026-01-01\n"
        "제개정구분: '제정'\n"
        "상태: '시행'\n"
        "기준일: 2026-12-19\n"
        "elis_alr_no: '41130101000001'\n"
        "elis_hist_no: '001'\n"
        "연혁건수: 1\n"
        "원문_sha256: 'abc'\n"
        "출처: 'https://www.elis.go.kr'\n"
        "---\n\n"
        f"# {name}\n\n"
        f"{body}\n"
    )


def test_check_pr_validation_and_citations(tmp_path: Path):
    git_bin = check_pr.resolve_git_bin()
    repo = tmp_path / "pr_repo"
    repo.mkdir()
    subprocess.run([git_bin, "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run([git_bin, "config", "user.name", "Test"], cwd=repo, check=True)
    subprocess.run([git_bin, "config", "user.email", "test@local"], cwd=repo, check=True)

    rel_a = "경기도/성남시/조례/성남시 기준 조례/본문.md"
    path_a = repo / rel_a
    path_a.parent.mkdir(parents=True)
    path_a.write_text(
        _sample_md(
            "성남시 기준 조례",
            "## 제1조(목적)\n이 조례는 기준이다.\n\n## 제2조(준용)\n제1조를 따른다.",
        ),
        encoding="utf-8",
    )
    subprocess.run([git_bin, "add", "."], cwd=repo, check=True)
    subprocess.run([git_bin, "commit", "-m", "base"], cwd=repo, check=True, capture_output=True)

    corpus = check_pr.load_corpus_provisions(repo)
    errs, warns = check_pr.validate_file(repo, rel_a, corpus, base_ref="HEAD", git_bin=git_bin)
    assert errs == []
    assert warns == []

    # Introduce bad citations + duplicate active article in working copy
    path_a.write_text(
        _sample_md(
            "성남시 기준 조례",
            "## 제1조(목적)\n제99조 및 「성남시 기준 조례」 제88조를 따른다.\n\n"
            "## 제1조(중복)\n중복 조문이다.",
        ),
        encoding="utf-8",
    )
    corpus2 = check_pr.load_corpus_provisions(repo)
    errs2, warns2 = check_pr.validate_file(repo, rel_a, corpus2, base_ref="HEAD", git_bin=git_bin)
    assert any("중복 활성 조문 번호" in e and "PR에서 신규 발생" in e for e in errs2)
    assert any("제99조" in w for w in warns2)
    assert any("제88조" in w for w in warns2)

    # Bad H1 / path mismatch fails
    rel_bad = "경기도/성남시/규칙/성남시 틀린 규칙/본문.md"
    path_bad = repo / rel_bad
    path_bad.parent.mkdir(parents=True)
    path_bad.write_text(_sample_md("성남시 다른 이름 규칙", "## 제1조(목적)\n내용.", kind="조례"), encoding="utf-8")
    errs_bad, _ = check_pr.validate_file(repo, rel_bad, corpus2)
    assert any("경로 불일치" in e for e in errs_bad)

    # Valid repealed path passes
    rel_rep = "경기도/성남시/폐지/조례/성남시 폐지 조례/본문.md"
    path_rep = repo / rel_rep
    path_rep.parent.mkdir(parents=True)
    path_rep.write_text(
        _sample_md("성남시 폐지 조례", "## 제1조(목적)\n내용.").replace("상태: '시행'", "상태: '폐지'"),
        encoding="utf-8",
    )
    errs_rep, _ = check_pr.validate_file(repo, rel_rep, corpus2)
    assert errs_rep == []
