"""Mechanical checks before a decision sheet or a code slice reaches a human reviewer.

Each check exists because a reviewer reported that mistake more than once, or because a green
tool run hid it. Rule ids refer to the user's personal rule list (r-human.md).
"""

from __future__ import annotations

import re
import subprocess
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path

BLOCK = "block"
WARN = "warn"

MANUAL_CHECKS = (
    (
        "D1, D2, D5: read every rule row beside its source text (call again with `sources_for`), "
        "clause by clause. A ban, a hidden control or a number the source does not state is ours: "
        "mark it `internal:` or ask."
    ),
    (
        "D19: read all rows about one behaviour together (guard, error, status code, lock); they "
        "say the same thing."
    ),
    "D20: for every write, answer what a second device, tap or delivery does at the same time.",
    (
        "G2: for every review comment, write where the same mistake was searched for and the "
        "result (other rows, services, sibling sheets, stacked PRs)."
    ),
    "C1: break each main behaviour once and see its test go red before asking for a review.",
    (
        "D3: search the customer's whole function list by topic, operator side included, not only "
        "the screens of the task."
    ),
    "A finding under a blocking rule is never downgraded to low: fix it or ask the user.",
    "P1: write the PR body and line citations last, after the rebase.",
)

_SEPARATOR = re.compile(r"^\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?$")
_ID_RANGE = re.compile(r"\b([A-Z]+)-(\d+)(?:\.\.(?:[A-Z]+-)?(\d+))?\b")
_LINE_CITE = re.compile(r"(?<![\w/])((?:[\w.@\[\]()-]+/)*[\w.@\[\]()-]+\.(?:ts|tsx|yaml|yml|mjs|prisma|sql|py)):(\d+)")
_MODEL_WORDS = re.compile(
    r"\b(tables?|columns?|migrations?|routes?|DB design|this task|not built)\b", re.IGNORECASE
)
_PROVENANCE = re.compile(
    r"\bLeader\b|\bfindings?\b|\breview(?:ed)? round\b|#\d{3}\b|\b20\d\d-\d\d-\d\d\b"
)
_NUMBER = re.compile(r"(?<![\w.#-])\d{2,}(?![\w-]|\.\.)")
_VACUOUS = re.compile(r"\?\?\s*true\b|expect\(\s*true\s*\)")
_REAL_WAIT = re.compile(r"\bsetTimeout\(|\bsleep\(")
_TEST_FILE = re.compile(r"(\.(test|spec)\.tsx?$)|(^|/)tests?/")
_SCREEN_FILE = re.compile(r"^apps/(web|admin)/src/.*\.(tsx|css)$")
# An image in the body, or a link to the PR comment that holds the images.
_IMAGE = re.compile(r"!\[[^\]]*\]\(|<img\b|user-attachments/assets|#issuecomment-\d+")


@dataclass(frozen=True)
class Finding:
    rule: str
    level: str
    where: str
    message: str


class PreflightError(ValueError):
    """The request cannot be checked: wrong path, ref or sheet."""


def _split_cells(line: str) -> list[str]:
    text = line.strip().removeprefix("|").removesuffix("|")
    return [cell.replace("\\|", "|").strip() for cell in re.split(r"(?<!\\)\|", text)]


def parse_tables(text: str) -> dict[str, list[dict[str, str]]]:
    """`## name` -> the rows of its table, keyed by header."""
    sections: dict[str, list[dict[str, str]]] = {}
    rows: list[dict[str, str]] | None = None
    header: list[str] = []
    for line in text.splitlines():
        if line.startswith("## "):
            rows, header = sections.setdefault(line[3:].strip(), []), []
        elif rows is None or not line.lstrip().startswith("|") or _SEPARATOR.match(line.strip()):
            continue
        elif not header:
            header = _split_cells(line)
        else:
            cells = _split_cells(line)
            rows.append({name: cells[i] if i < len(cells) else "" for i, name in enumerate(header)})
    return sections


def expand_ids(text: str) -> set[str]:
    """Every id in `text`, with `BR-3..5` read as BR-3, BR-4 and BR-5."""
    ids: set[str] = set()
    for prefix, first, last in _ID_RANGE.findall(text):
        start, end = int(first), int(last or first)
        if start <= end <= start + 500:
            ids.update(f"{prefix}-{n}" for n in range(start, end + 1))
    return ids


def _by_number(ids: set[str]) -> list[str]:
    return sorted(ids, key=lambda i: (i.split("-")[0], int(i.split("-")[1])))


def check_slices(sheet: str, where: str) -> list[Finding]:
    """D16: every rule row has a slice that builds it, every prerequisite is named by a slice."""
    tables = parse_tables(sheet)
    slices = tables.get("D-SLICE", [])
    if not slices:
        return []
    covered = expand_ids(" ".join(row.get("Covers", "") for row in slices))
    findings = []
    for section in ("D-OWN", "D-ST", "D-BR", "D-ERR", "D-SEC"):
        missing = {row.get("ID", "") for row in tables.get(section, [])} - covered - {""}
        if missing:
            names = ", ".join(_by_number(missing))
            findings.append(Finding("D16", BLOCK, where, f"in no slice's Covers: {names}"))
    mentioned = expand_ids(" ".join(" ".join(row.values()) for row in slices))
    for row in tables.get("D-SCOPE", []):
        if row.get("Kind") != "prerequisite":
            continue
        if row.get("ID") not in mentioned:
            findings.append(
                Finding("D16", BLOCK, where, f"{row['ID']} is a prerequisite no slice names")
            )
        if "TBD" in row.get("Item", ""):
            findings.append(Finding("D21", WARN, where, f"{row['ID']} names no task that does it"))
    return findings


def check_facts(sheet: str, facts: str, sibling_sheets: str, where: str) -> list[Finding]:
    """D8: an item or message on this sheet's screens is cited here or in a sheet on the same facts."""
    screens = {
        screen.strip()
        for row in parse_tables(sheet).get("D-SLICE", [])
        for screen in row.get("Screens", "").split(",")
    } - {"", "—", "-"}
    cited = expand_ids(sheet + "\n" + sibling_sheets)
    missing = set()
    for line in facts.splitlines():
        cells = _split_cells(line) if line.startswith("|") else []
        if len(cells) < 2 or cells[1] not in screens or cells[0] in cited:
            continue
        if re.fullmatch(r"(IT|MSG)-\d+", cells[0]):
            missing.add(cells[0])
    if not missing:
        return []
    names = ", ".join(_by_number(missing))
    return [Finding("D8", WARN, where, f"on this sheet's screens but cited by no sheet: {names}")]


def _facts_rows(facts: str) -> dict[str, str]:
    """Fact id -> its whole row."""
    return {
        cells[0]: " | ".join(cells[1:])
        for line in facts.splitlines()
        if line.startswith("|") and len(cells := _split_cells(line)) > 1
    }


def _rule_rows(sheet: str) -> list[tuple[str, str, str]]:
    """(id, what the row says, its Source cell) of every behaviour row."""
    tables = parse_tables(sheet)
    return [
        (
            row.get("ID", ""),
            " | ".join(v for k, v in row.items() if k not in ("ID", "Source")),
            row.get("Source", ""),
        )
        for section in ("D-ST", "D-BR", "D-ERR", "D-SEC")
        for row in tables.get(section, [])
    ]


def source_pairs(sheet: str, facts: str, wanted: str) -> list[dict[str, object]]:
    """The wanted rows beside the text of each fact they cite, to compare clause by clause."""
    rows, ids = _facts_rows(facts), expand_ids(wanted)
    return [
        {
            "id": rule_id,
            "says": says,
            "source": source,
            "cited": {i: rows[i] for i in _by_number(expand_ids(source)) if i in rows},
        }
        for rule_id, says, source in _rule_rows(sheet)
        if rule_id in ids
    ]


def check_sources(sheet: str, facts: str, where: str) -> list[Finding]:
    """D1: a number needs a source that states it; the demo alone is no source."""
    rows = _facts_rows(facts)
    findings = []
    for rule_id, says, source in _rule_rows(sheet):
        parts = [part.strip() for part in source.split(";")]
        if "internal:" in source:
            continue
        if any(part.startswith("MOCK") for part in parts):
            findings.append(Finding("D1", WARN, where, f"{rule_id} cites the demo (MOCK) as a source"))
        if not all(re.match(r"(facts:|MOCK|RD:|SP:)", part) for part in parts):
            continue
        cited = source + " ".join(rows.get(i, "") for i in expand_ids(source))
        numbers = sorted(set(_NUMBER.findall(re.sub(r"`[^`]*`", "", says))) - set(re.findall(r"\d+", cited)), key=int)
        if numbers:
            findings.append(
                Finding(
                    "D1", WARN, where, f"{rule_id}: no cited fact states {', '.join(numbers)}"
                )
            )
    return findings


def check_model_wording(text: str, where: str) -> list[Finding]:
    """D15: a domain model says business facts only, not storage, tasks or who decided when."""
    return [
        Finding("D15", WARN, f"{where}:{number}", f"storage, task or review wording: `{found}`")
        for number, line in enumerate(text.splitlines(), 1)
        if (match := _MODEL_WORDS.search(line) or _PROVENANCE.search(line))
        and (found := match.group(0))
    ]


def check_added_tests(added: list[tuple[str, int, str]]) -> list[Finding]:
    """C1, C4: an assertion that cannot fail, or a wait on real time, in an added test line."""
    findings = []
    for path, number, line in added:
        if not _TEST_FILE.search(path):
            continue
        if _VACUOUS.search(line):
            findings.append(
                Finding("C1", BLOCK, f"{path}:{number}", "this assertion passes when nothing happened")
            )
        if _REAL_WAIT.search(line):
            findings.append(Finding("C4", WARN, f"{path}:{number}", "waits on real time"))
    return findings


def check_body(
    body: str,
    *,
    head_sha: str,
    changed_files: int,
    has_screen: bool,
    lines_before_slices: int | None,
    states: dict[int, str],
) -> list[Finding]:
    """P1, P2, P3: the PR body describes the head it is shown with."""
    where = "PR body"
    findings = []
    section = re.search(r"^## Local CI\b(.*?)(?=^## |\Z)", body, re.MULTILINE | re.DOTALL)
    if section is None:
        findings.append(Finding("P2", BLOCK, where, "no `## Local CI` section"))
    else:
        shas = re.findall(r"\b[0-9a-f]{7,40}\b", section.group(1))
        if not any(head_sha.startswith(sha) for sha in shas):
            findings.append(
                Finding("P2", BLOCK, where, f"`## Local CI` does not name the head {head_sha[:8]}")
            )
    if (size := re.search(r"(\d+) files", body)) and int(size.group(1)) != changed_files:
        findings.append(
            Finding("P1", BLOCK, where, f"says {size.group(1)} files, the PR has {changed_files}")
        )
    stated = re.search(r"Lines before `## D-SLICE`: (\d+)", body)
    if stated and lines_before_slices is not None and int(stated.group(1)) != lines_before_slices:
        findings.append(
            Finding("P1", BLOCK, where, f"says {stated.group(1)} lines, there are {lines_before_slices}")
        )
    for number, state in sorted(states.items()):
        if state != "open":
            findings.append(
                Finding("P1", BLOCK, where, f"names #{number} as open or a dependency; it is {state}")
            )
    if has_screen and not _IMAGE.search(body):
        findings.append(Finding("P3", BLOCK, where, "screens changed but no screenshot or link to one"))
    return findings


def referenced_open_prs(body: str) -> set[int]:
    """PR numbers the body calls open, stacked on or depended on (its own text, not a merged note)."""
    numbers: set[int] = set()
    for sentence in re.split(r"\n|(?<=[.;])\s", body):
        if re.search(r"\b(open|stacked|depends on)\b", sentence, re.IGNORECASE) and not re.search(
            r"\bmerged\b", sentence, re.IGNORECASE
        ):
            numbers.update(int(n) for n in re.findall(r"#(\d+)\b", sentence))
    return numbers


class Repo:
    """Read-only git access to one worktree."""

    def __init__(self, path: str | Path, base_ref: str) -> None:
        self.path = Path(path).expanduser().resolve()
        if not self.path.is_dir():
            raise PreflightError(f"not a directory: {self.path}")
        if not re.fullmatch(r"[\w][\w./-]*", base_ref):
            raise PreflightError("base_ref is not a branch or commit name")
        self.path = Path(self.git("rev-parse", "--show-toplevel").strip())
        self.base_ref = base_ref
        self.base = self.git("rev-parse", "--verify", f"{base_ref}^{{commit}}").strip()
        self.fork = self.git("merge-base", "HEAD", self.base).strip()
        self.head = self.git("rev-parse", "HEAD").strip()

    def git(self, *args: str) -> str:
        done = subprocess.run(
            ["git", *args], cwd=self.path, capture_output=True, text=True, timeout=60, check=False
        )
        if done.returncode != 0:
            raise PreflightError(f"git {args[0]}: {done.stderr.strip()[:300]}")
        return done.stdout

    def file_at(self, ref: str, path: str) -> list[str] | None:
        try:
            return self.git("show", f"{ref}:{path}").splitlines()
        except PreflightError:
            return None

    def read(self, path: str) -> str:
        target = (self.path / path).resolve()
        if not target.is_relative_to(self.path) or not target.is_file():
            raise PreflightError(f"no such file in the worktree: {path}")
        return target.read_text(encoding="utf-8")

    def changed(self) -> list[str]:
        return self.git("diff", "--name-only", self.fork).splitlines()

    def added_lines(self) -> list[tuple[str, int, str]]:
        added, path, number = [], "", 0
        for line in self.git("diff", "-U0", "--no-ext-diff", "--no-color", self.fork).splitlines():
            if line.startswith("+++ "):
                path = line[4:].removeprefix("b/")
            elif hunk := re.match(r"@@ -\S+ \+(\d+)", line):
                number = int(hunk.group(1))
            elif line.startswith("+"):
                added.append((path, number, line[1:]))
                number += 1
        return added


def check_citations(repo: Repo, sheet: str, where: str) -> list[Finding]:
    """D5: a cited `file:line` still holds the same line on the current base."""
    tree = repo.git("ls-tree", "-r", "--name-only", "HEAD").splitlines()
    files = [f for f in tree if "fixtures/" not in f]
    findings = []
    for cited, line in sorted(set(_LINE_CITE.findall(sheet))):
        paths = [f for f in files if f == cited or f.endswith("/" + cited)]
        if len(paths) > 1:
            # A short name stands for the file the sheet cites in full elsewhere.
            paths = [p for p in paths if p in sheet] or paths
        if len(paths) != 1:
            if paths:
                findings.append(
                    Finding("D5", WARN, where, f"{cited}:{line} names {len(paths)} files, not checked")
                )
            continue
        number = int(line)
        ours, theirs = repo.file_at("HEAD", paths[0]), repo.file_at(repo.base, paths[0])
        if ours is None or number > len(ours):
            findings.append(Finding("D5", BLOCK, where, f"{cited}:{line} is past the end of the file"))
        elif theirs is None:
            findings.append(Finding("D5", BLOCK, where, f"{cited} is gone on {repo.base_ref}"))
        elif number > len(theirs) or theirs[number - 1] != ours[number - 1]:
            now = [i for i, text in enumerate(theirs, 1) if text == ours[number - 1]]
            hint = f", now line {now[0]}" if len(now) == 1 else ""
            findings.append(
                Finding("D5", BLOCK, where, f"{cited}:{line} moved on {repo.base_ref}{hint}")
            )
    return findings


def _sibling_sheets(repo: Repo, facts_path: str, own: str) -> str:
    texts = []
    for sheet in sorted((repo.path / "specs").glob("*/decisions.md")):
        text = sheet.read_text(encoding="utf-8")
        if str(sheet.relative_to(repo.path)) != own and facts_path in text:
            texts.append(text)
    return "\n".join(texts)


def run_local_checks(repo: Repo, spec: str | None) -> tuple[list[Finding], int | None]:
    """All checks that need no network; also the sheet's line count before D-SLICE."""
    findings: list[Finding] = []
    lines_before = None
    if spec is not None:
        path = f"{spec.rstrip('/')}/decisions.md"
        sheet = repo.read(path)
        lines_before = next(
            (i for i, line in enumerate(sheet.splitlines()) if line.strip() == "## D-SLICE"), None
        )
        findings += check_slices(sheet, path)
        findings += check_citations(repo, sheet, path)
        if facts := re.search(r"Facts: (\S+\.md)", sheet):
            siblings = _sibling_sheets(repo, facts.group(1), path)
            facts_text = repo.read(facts.group(1))
            findings += check_facts(sheet, facts_text, siblings, path)
            findings += check_sources(sheet, facts_text, path)
    added = repo.added_lines()
    models: dict[str, list[tuple[int, str]]] = {}
    for file, number, line in added:
        if file.startswith("docs/domain-model/") and not file.endswith("README.md"):
            models.setdefault(file, []).append((number, line))
    for file, lines in models.items():
        for number, line in lines:
            findings += [
                Finding(f.rule, f.level, f"{file}:{number}", f.message)
                for f in check_model_wording(line, file)
            ]
    findings += check_added_tests(added)
    if repo.git("status", "--porcelain", "--untracked-files=no").strip():
        findings.append(Finding("P1", WARN, "worktree", "has uncommitted changes the PR does not show"))
    return findings, lines_before


def sources_of(repo: Repo, spec: str, wanted: str) -> list[dict[str, object]]:
    sheet = repo.read(f"{spec.rstrip('/')}/decisions.md")
    facts = re.search(r"Facts: (\S+\.md)", sheet)
    if facts is None:
        raise PreflightError("the sheet header names no facts file")
    return source_pairs(sheet, repo.read(facts.group(1)), wanted)


def changes_screens(files: list[str]) -> bool:
    return any(_SCREEN_FILE.match(file) for file in files)


def summarise(findings: list[Finding]) -> dict[str, object]:
    order = sorted(findings, key=lambda f: (f.level != BLOCK, f.rule, f.where))
    counts = Counter(f.level for f in order)
    return {
        "verdict": "fail" if counts[BLOCK] else "pass_mechanical",
        "blocking": counts[BLOCK],
        "warnings": counts[WARN],
        "findings": [asdict(f) for f in order],
        "manual_checks": list(MANUAL_CHECKS),
    }
