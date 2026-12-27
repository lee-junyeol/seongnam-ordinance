from __future__ import annotations

import io
import json
import subprocess
import sys
import zipfile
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


def _make_zip(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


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


def test_sync_elis_unverified_missing_vs_confirmed_repeal_and_attachments(tmp_path: Path):
    shared_body = "".join(
        f"<div id='000{i}001'><strong class='color-jo'>제{i}조(규정{i})</strong> 공통 조문 내용이다 {i}.</div>"
        for i in range(2, 10)
    )
    old_raw = _elis_html(
        "성남시 기존 조례",
        "[시행 2020.01.01] (제정) 2020.01.01 조례 제3000호",
        "<div id='0001001'><strong class='color-jo'>제1조(목적)</strong> 구 목적.</div>"
        + shared_body
        + "<div><a id='attList001' href=\"javascript:fnAttListDown('100','001','001')\">[별표] 기준</a></div>",
    )
    old_doc = sync_elis.parse_elis_document(
        old_raw,
        {"id": "100", "kind": "조례", "department": "기획과"},
        _info("100", "001", old_raw),
        "001",
        "2026-12-19",
    )
    repo, idx, git_bin = _init_temp_repo(tmp_path, old_doc)

    # 1. Unverified omission must NOT be moved to 폐지/.
    class FakeHttp:
        def __init__(self, mapping):
            self.mapping = mapping

        def get(self, url):
            return self.mapping[url]

    plan_missing = sync_elis.plan_sync_changes(
        idx, [], "2026-12-27", FakeHttp({}), repealed_map={}
    )
    assert plan_missing["confirmed_repeals"] == []
    assert len(plan_missing["unverified_missing"]) == 1
    dry = sync_elis.apply_sync_commits(repo, idx, plan_missing, dry_run=False, git_bin=git_bin)
    assert dry["committed"] is False
    assert (repo / "경기도/성남시/조례/성남시 기존 조례/본문.md").is_file()

    # 2. Rename with updated attachment ZIP preserves attachments and moves old 별표/.
    new_100_raw = _elis_html(
        "성남시 개명 조례",
        "[시행 2026.12.20] (일부개정) 2026.12.20 조례 제4500호",
        "<div id='0001001'><strong class='color-jo'>제1조(목적)</strong> 신 목적.</div>"
        + shared_body
        + "<div><a id='attList001' href=\"javascript:fnAttListDown('100','002','001')\">[별표] 신기준</a></div>",
    )
    doc_100_v2 = sync_elis.parse_elis_document(
        new_100_raw,
        {"id": "100", "kind": "조례", "department": "기획과"},
        _info("100", "002", new_100_raw),
        "002",
        "2026-12-27",
    )
    doc_100_v2["_zip_bytes"] = _make_zip({"[별표] 신기준.txt": "표 내용".encode("utf-8")})
    applied = sync_elis.apply_sync_commits(
        repo,
        idx,
        {
            "as_of": "2026-12-27",
            "unchanged": 0,
            "new_versions": [doc_100_v2],
            "corrections": [],
            "confirmed_repeals": [],
            "unverified_missing": [],
            "scheduled_versions": [],
        },
        git_bin=git_bin,
    )
    assert applied["renames_count"] == 1
    assert (repo / "경기도/성남시/조례/성남시 개명 조례/별표/[별표] 신기준.md").is_file()
    idx2 = json.loads((repo / "index.json").read_text(encoding="utf-8"))
    assert len(idx2["documents"][0]["attachments"]) == 1
    assert idx2["attachments_summary"]["total_files"] == 1

    # 3. Same-histNo silent correction detected by verify_hashes=True
    corrected_raw = new_100_raw.replace("신 목적.".encode("utf-8"), "정정 목적.".encode("utf-8"))
    fake_http = FakeHttp({
        sync_elis.body_url("100", "002"): corrected_raw,
        sync_elis.ATT_ZIP_URL + "?alrNo=100&histNo=002": doc_100_v2["_zip_bytes"],
    })
    corr_plan = sync_elis.plan_sync_changes(
        idx2,
        [{"id": "100", "listed_version": "002", "kind": "조례", "name": "성남시 개명 조례", "department": "기획과"}],
        "2026-12-28",
        fake_http,
        verify_hashes=True,
    )
    assert len(corr_plan["corrections"]) == 1

    # 4. Confirmed repeal merges operative text + repeal supplement AND moves 별표/.
    rep_raw = _elis_html(
        "성남시 개명 조례",
        "[시행 2026.12.29] (폐지) 2026.12.29 조례 제4510호",
        "<div id='BUC0001'><strong>부칙 &lt;폐지 2026.12.29. 조례 제4510호&gt;</strong><br/>이 조례를 폐지한다.</div>",
    )
    rep_doc = sync_elis.parse_elis_document(
        rep_raw,
        {"id": "100", "kind": "조례", "department": "기획과"},
        _info("100", "003", rep_raw),
        "003",
        "2026-12-29",
    )
    rep_res = sync_elis.apply_sync_commits(
        repo,
        idx2,
        {
            "as_of": "2026-12-29",
            "unchanged": 0,
            "new_versions": [],
            "corrections": [],
            "confirmed_repeals": [
                {
                    "id": "100",
                    "name": "성남시 개명 조례",
                    "official_kind": "조례",
                    "path": "경기도/성남시/조례/성남시 개명 조례/본문.md",
                    "rep_doc": rep_doc,
                }
            ],
            "unverified_missing": [],
            "scheduled_versions": [],
        },
        git_bin=git_bin,
    )
    assert rep_res["removals_count"] == 1
    rep_md_path = repo / "경기도/성남시/폐지/조례/성남시 개명 조례/본문.md"
    assert rep_md_path.is_file()
    rep_md = rep_md_path.read_text(encoding="utf-8")
    assert "상태: '폐지'" in rep_md
    assert "제1조(목적)" in rep_md
    assert "부칙 <폐지 2026.12.29." in rep_md
    assert (repo / "경기도/성남시/폐지/조례/성남시 개명 조례/별표/[별표] 신기준.md").is_file()
    readme_text = (repo / "README.md").read_text(encoding="utf-8")
    assert "폐지된 자치법규" in readme_text
    assert "별표·서식 첨부" in readme_text


def _sample_md(name: str, body: str, kind: str = "조례", status: str = "시행") -> str:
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
        f"상태: '{status}'\n"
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


def test_check_pr_catches_all_five_counterexamples(tmp_path: Path):
    git_bin = check_pr.resolve_git_bin()
    repo = tmp_path / "pr_repo"
    repo.mkdir()
    subprocess.run([git_bin, "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run([git_bin, "config", "user.name", "Test"], cwd=repo, check=True)
    subprocess.run([git_bin, "config", "user.email", "test@local"], cwd=repo, check=True)

    rel_rep = "경기도/성남시/폐지/조례/성남시 옛 조례/본문.md"
    (repo / rel_rep).parent.mkdir(parents=True)
    (repo / rel_rep).write_text(
        _sample_md("성남시 옛 조례", "## 제1조(목적)\n내용.", status="폐지"),
        encoding="utf-8",
    )

    rel_a = "경기도/성남시/조례/성남시 테스트 조례/본문.md"
    path_a = repo / rel_a
    path_a.parent.mkdir(parents=True)
    path_a.write_text(
        _sample_md(
            "성남시 테스트 조례",
            "## 제1조(단항)\n"
            "1. 첫째 호.\n"
            "제1조부터 제3조까지를 적용한다.\n"
            "「성남시 존재하지 않는 조례」 제1조와 「성남시 옛 조례」를 본다.\n"
            "제1조제2항 및 제1조제9호 및 제3조제2항제5호를 따른다.\n\n"
            "## 제2조(삭제조문)\n<삭제 2024.01.01>\n\n"
            "## 제3조(중복항)\n① 가\n② 나\n② 다\n1. 호 하나.",
        ),
        encoding="utf-8",
    )
    subprocess.run([git_bin, "add", "."], cwd=repo, check=True)
    subprocess.run([git_bin, "commit", "-m", "base"], cwd=repo, check=True, capture_output=True)

    corpus = check_pr.load_corpus_provisions(repo)
    repealed = check_pr.load_repealed_provisions(repo)
    errs, warns = check_pr.validate_file(
        repo, rel_a, corpus, repealed_corpus=repealed, base_ref="HEAD", git_bin=git_bin
    )
    assert errs == []
    # 1. Duplicate ② inside same article
    assert any("중복 항 번호" in w and "제3조" in w for w in warns)
    # 2. Deleted article inside range
    assert any("내부 범위 인용 중 삭제 조문 포함" in w and "제2조" in w for w in warns)
    # 3. Non-existent and repealed Seongnam-si ordinances
    assert any("존재하지 않는 성남시 자치법규 인용" in w and "성남시 존재하지 않는 조례" in w for w in warns)
    assert any("폐지된 성남시 자치법규 인용" in w and "성남시 옛 조례" in w for w in warns)
    # 4. Non-existent paragraph on single-paragraph article (단항)
    assert any("제1조제2항" in w and "단항 조문" in w for w in warns)
    # 5. Non-existent item (호)
    assert any("제1조제9호" in w for w in warns)
    assert any("제3조제2항제5호" in w for w in warns)

    # Valid repealed path passes cleanly
    errs_rep, _ = check_pr.validate_file(repo, rel_rep, corpus, repealed_corpus=repealed)
    assert errs_rep == []
