import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from core import pr_preflight as pf
from my_agent_mcp.server import preflight_pr

SHEET = """# Decisions
WBS: X · Facts: research/x/facts.md

## D-SCOPE

| ID | Kind | Item |
|---|---|---|
| SCOPE-1 | prerequisite | sheet A |
| SCOPE-2 | prerequisite | event bus |

## D-OWN

| ID | Data | Source |
|---|---|---|
| OWN-1 | likes | src/events.yaml:2 |

## D-BR

| ID | Rule | Source |
|---|---|---|
| BR-1 | one \\| two | facts:IT-1..2 |
| BR-2 | b | MSG-1 |

## D-SLICE

| ID | Covers | Screens | Depends |
|---|---|---|---|
| S1 | BR-1..2 | detail | SCOPE-2 |
"""
FACTS = "| IT-1 | detail | a |\n| IT-2 | detail | b |\n| IT-3 | home | c |\n| MSG-1 | detail | d |\n| MSG-2 | detail | e |\n"


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout.strip()


def commit(cwd: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        (cwd / name).parent.mkdir(parents=True, exist_ok=True)
        (cwd / name).write_text(text, encoding="utf-8")
    git(cwd, "add", ".")
    git(cwd, "commit", "-m", "c")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    git(tmp_path, "init", "-b", "main")
    commit(tmp_path, {"src/events.yaml": "a\nuser.deleted\n", "research/x/facts.md": FACTS})
    git(tmp_path, "remote", "add", "origin", "https://github.com/acme/app.git")
    git(tmp_path, "checkout", "-b", "work")
    commit(
        tmp_path,
        {
            "specs/X-a/decisions.md": SHEET,
            "docs/domain-model/a.md": "# A\nThis task writes only `open`.\n",
            "apps/web/src/view.tsx": "x\n",
            "apps/web/test/a.test.tsx": "expect(state?.stale ?? true).toBe(true);\n",
        },
    )
    git(tmp_path, "checkout", "main")
    commit(tmp_path, {"src/events.yaml": "new\na\nuser.deleted\n"})
    git(tmp_path, "checkout", "work")
    return tmp_path


def rules(findings: list[pf.Finding]) -> set[tuple[str, str]]:
    return {(f.rule, f.level) for f in findings}


def test_ranges_and_escaped_pipes():
    assert pf.expand_ids("BR-3..5, ERR-1") == {"BR-3", "BR-4", "BR-5", "ERR-1"}
    assert pf.parse_tables(SHEET)["D-BR"][0]["Rule"] == "one | two"


def test_slices_name_every_row_and_prerequisite():
    messages = [f.message for f in pf.check_slices(SHEET, "s")]
    assert messages == ["in no slice's Covers: OWN-1", "SCOPE-1 is a prerequisite no slice names"]


def test_uncited_facts_on_the_sheet_screens_only():
    [finding] = pf.check_facts(SHEET, FACTS, "", "s")
    assert finding.message.endswith(": MSG-2")
    assert pf.check_facts(SHEET, FACTS, "MSG-2", "s") == []


def test_a_number_or_the_demo_without_a_source_is_reported():
    sheet = """## D-BR

| ID | Rule | Source |
|---|---|---|
| BR-1 | closes past 110 px, after 350 ms, else `401` | facts:IT-1 |
| BR-2 | closes past 110 px | facts:IT-1; internal: me |
| BR-3 | sheet closes first | facts:IT-1; MOCK |
"""
    found = [f.message for f in pf.check_sources(sheet, "| IT-1 | detail | drag down, 350 ms |", "s")]
    assert found == ["BR-1: no cited fact states 110", "BR-3 cites the demo (MOCK) as a source"]


def test_rows_come_beside_the_facts_they_cite():
    [row] = pf.source_pairs(SHEET, FACTS, "BR-1")
    assert row["says"] == "one | two"
    assert row["cited"] == {"IT-1": "detail | a", "IT-2": "detail | b"}


@pytest.mark.parametrize("line", ["Leader answer: Q1", "decided 2026-12-14", "see PR #317"])
def test_model_keeps_no_review_history(line: str):
    assert [f.rule for f in pf.check_model_wording(line, "m")] == ["D15"]


def test_local_checks_find_each_planted_mistake(repo: Path):
    findings, lines = pf.run_local_checks(pf.Repo(repo, "main"), "specs/X-a")
    assert rules(findings) == {
        ("D16", "block"), ("D5", "block"), ("D8", "warn"), ("D15", "warn"), ("C1", "block"),
    }
    assert "src/events.yaml:2 moved on main, now line 3" in [f.message for f in findings]
    assert SHEET.splitlines()[lines] == "## D-SLICE"


def test_uncommitted_change_is_reported(repo: Path):
    (repo / "src/events.yaml").write_text("edited\n", encoding="utf-8")
    findings, _ = pf.run_local_checks(pf.Repo(repo, "main"), None)
    assert ("P1", "warn") in rules(findings)


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({}, set()),
        ({"body": "9 files"}, {"P2"}),
        ({"head_sha": "ffffffff00"}, {"P2"}),
        ({"changed_files": 10}, {"P1"}),
        ({"states": {7: "merged"}}, {"P1"}),
        ({"lines_before_slices": 151}, {"P1"}),
        ({"has_screen": True}, {"P3"}),
    ],
)
def test_body_checks(changes: dict, expected: set[str]):
    args = {
        "body": "9 files\n- Lines before `## D-SLICE`: 152\n\n## Local CI\nHead `abcdef12`\n",
        "head_sha": "abcdef1234", "changed_files": 9, "has_screen": False,
        "lines_before_slices": 152, "states": {7: "open"},
    } | changes
    assert {f.rule for f in pf.check_body(args.pop("body"), **args)} == expected


@pytest.mark.parametrize("proof", ["![ja](x.png)", "[Screens](https://x/pull/5#issuecomment-9)"])
def test_screens_may_sit_in_the_body_or_in_a_linked_comment(proof: str):
    found = pf.check_body(
        f"{proof}\n## Local CI\nabcdef12\n",
        head_sha="abcdef1234", changed_files=1, has_screen=True, lines_before_slices=None, states={},
    )
    assert found == []


def test_only_prs_called_open_are_looked_up():
    body = "Depends on: PR #416. Decision PR #414 is still open. Sheet A, #377, is merged; see #12."
    assert pf.referenced_open_prs(body) == {414, 416}


@pytest.mark.asyncio
async def test_tool_checks_the_body_of_the_pr(repo: Path):
    head = git(repo, "rev-parse", "HEAD")
    prs = {
        5: {
            "body": "4 files. Depends on #4", "head": {"sha": head}, "changed_files": 4,
            "user": {"login": "me"},
        },
        4: {"state": "closed", "merged_at": "2026-12-25T00:00:00Z"},
    }
    fetch = AsyncMock(side_effect=lambda owner, name, number: prs[number])
    threads = [
        SimpleNamespace(comments=[SimpleNamespace(author="lead")]),
        SimpleNamespace(comments=[SimpleNamespace(author="lead"), SimpleNamespace(author="me")]),
    ]
    coordinator = "my_agent_mcp.server._git_review_coordinator"
    with (
        patch(f"{coordinator}.get_pull_request", fetch),
        patch(f"{coordinator}.fetch_pr_threads", AsyncMock(return_value=threads)),
    ):
        result = await preflight_pr(str(repo), pull_number=5, base_ref="main")
    assert result["status"] == "ok" and result["verdict"] == "fail"
    assert {"P1", "P2", "P3", "C1"} <= {f["rule"] for f in result["findings"]}
    assert "1 review threads have no reply" in [f["message"] for f in result["findings"]]
    assert result["manual_checks"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "kwargs"),
    [
        ("missing", {}),
        ("", {"base_ref": "--output=x"}),
        ("", {"base_ref": "main", "spec": "../.."}),
    ],
)
async def test_tool_refuses_a_bad_request(repo: Path, path: str, kwargs: dict):
    result = await preflight_pr(str(repo / path), **kwargs)
    assert result["status"] == "error"
