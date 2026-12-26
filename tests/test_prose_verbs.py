"""No figurative verbs in the repo's prose: AGENTS.md "Writing prose" has the rule.

Every hit of BANNED fails unless the phrase of an ALLOWED entry covers that hit.
The entry has to cover the word itself, so a second banned word on the same line
still fails.
"""

from __future__ import annotations

import ast
import functools
import re
import subprocess
from fnmatch import fnmatchcase
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parent.parent

BANNED = re.compile(
    r"\b(holds?|holding|held|carr(y|ies|ied|ying)|lands|landed|sits?|surfaces?|surfaced|lives? in"
    r"|serves as|silently|quietly|dead|load-bearing|blast radius|seams?|gated|fan(s|ned)? out"
    r"|takes? over|feeds?|sees|wins?|winning|beats?)\b",
    re.IGNORECASE,
)

READ = (
    "*.py", "*.md", "*.html", "*.css", "*.js", "*.sh", "*.toml", "*.yml",
    "justfile", "Dockerfile", "bin/*", "scripts/*",
)

LEFT_OUT = (
    "src/ccreport/server/static/vendor/*",  # the vendored uPlot copy
    "scripts/compare_pages.py",             # a copy that is never edited here
    "tests/golden/*",                       # report output rendered by the code
    ".dogcats/*",                           # issue history
    "tests/test_prose_verbs.py",            # has the banned words in its tables
)


class Allowed(NamedTuple):
    """A literal use. *glob* is an fnmatch pattern, where `*` also matches `/`."""

    glob: str
    phrase: str
    reason: str
    function: str | None = None
    """Allows the phrase only inside this top-level function."""


_LOCK = "a process holds a lock or a transaction: the standard term"
_HOLD = "the time a lock is held, as a noun"
_PERSON = "a person sees"
_NAME = "a Python name, not prose"
_FORWARD = "carry forward: the standard term for repeating a time series' last value"
_HASHED = "migrations.run hashes an applied step's source, so its docstring cannot change"

ALLOWED = (
    # Locks and transactions.
    Allowed(
        "*", r"\b[Hh]old(s|ing)? (a|an|the|that) ((exclusive OS|read|writer?|fetch|costs) )?lock\b", _LOCK,
    ),
    Allowed("src/ccreport/cache_db.py", r"another writer holds it", _LOCK),
    Allowed("*", r"\bheld lock\b|\block is held\b|\bheld (by another writer|the lock)\b", _LOCK),
    Allowed("src/ccreport/server/db.py", r"write transaction a push holds", _LOCK),
    Allowed("src/ccreport/server/db.py", r"transaction migrations\.run holds", _LOCK),
    Allowed("tests/test_usage_cache.py", r"holding the one WAL writer slot", _LOCK),
    Allowed("tests/test_usage_api.py", r"legitimately does while holding$", _LOCK),
    Allowed("src/ccreport/cache_db.py", r"30 s covers the hold\b", _HOLD),
    Allowed("src/ccreport/cache_db.py", r"raising the hold without raising this", _HOLD),
    Allowed("src/ccreport/cache_db.py", r"Set under the hold,", _HOLD),
    Allowed("tests/test_cache_db.py", r"the fetch hold is 80 s, the costs hold 30 s", _HOLD),
    Allowed("tests/test_cache_db.py", r"Its hold is a JSONL rescan", _HOLD),
    Allowed("tests/test_usage_api.py", r"must not stretch the hold past it", _HOLD),
    Allowed("tests/test_usage_api.py", r"a TTL below the hold$", _HOLD),
    # Time series.
    Allowed("src/ccreport/accounts.py", r"last reading carried forward", _FORWARD),
    Allowed("src/ccreport/accounts.py", r"Carried within an account and never across one", _FORWARD),
    Allowed("src/ccreport/accounts.py", r"carried the previous tier forward", _FORWARD),
    Allowed("tests/test_ccreport.py", r"_carried_tiers carries the reading forward", _FORWARD),
    # The word "forward" is on the next line in both documents.
    Allowed("AGENTS.md", r"`accounts\._carried_tiers` carries an$", _FORWARD),
    Allowed("docs/calculation-reference.md", r"`accounts\._carried_tiers` carries an$", _FORWARD),
    # People.
    Allowed("src/ccreport/server/templates/base.html", r"the text a reader sees", _PERSON),
    Allowed("tests/test_server_pages.py", r"what the person sees on the dashboard", _PERSON),
    Allowed("tests/test_statusline.py", r"a line nobody sees", _PERSON),
    # Nouns and tool terms.
    Allowed("AGENTS.md", r"against the dark surface\b", "the background colour of the pages"),
    Allowed("src/ccreport/server/static/app.css", r"invisible on this surface\b", "the background colour"),
    Allowed("tools/make_synthetic_logs.py", r"the reader's whole input surface\b", "a noun: its input"),
    Allowed("justfile", r"find dead code with vulture", "vulture's own term"),
    # Python names.
    Allowed(
        "*.py",
        r'\bheld( = |: list\[|\[[01]\]|\.(conn|append|remove)\b| is (not )?None\b)|"held"'
        r"|(flock|close)\(held\b|== held$|\bin held( if |:$)|<= held < ", _NAME,
    ),
    Allowed("src/ccreport/accounts.py", r"^\s+(carried: list\[|carried\.append\(|return carried$)", _NAME),
    Allowed("tests/test_packaging.py", r"^\s+(landed = |assert landed == )", _NAME),
    Allowed("tests/test_server_db.py", r"def hold\(\)|\btarget=hold,", _NAME),
    Allowed("tests/test_*.py", r"\bgated( = |\.(get|post)\()|\(gated\)", _NAME),
    Allowed("tests/test_server_pages.py", r"def gated\(|\(self, gated[,)]", _NAME),
    Allowed("tests/test_speed_page.py", r'tmp_path / "gated"', "a directory name"),
    Allowed(
        "tests/test_statusline.py",
        r"\bgated(: list\[|\.append\()|return fetched, ages, gated$|assert gated == ", _NAME,
    ),
    # Migration steps.
    Allowed("src/ccreport/cache_db.py", r"this column held nothing", _HASHED, "_migrate_account_source"),
    Allowed("src/ccreport/cache_db.py", r"^    than carried:", _HASHED, "_migrate_records_file_id"),
    Allowed("src/ccreport/server/db.py", r"only the machine holding$", _HASHED, "_add_request_timing"),
)


class Hit(NamedTuple):
    path: str
    line: int
    text: str


def _prose(path: str, text: str) -> str:
    """*text* without the parts that are not checked. Line numbers stay the same."""
    if path == "CHANGELOG.md":
        # A released section is already published as a GitHub Release body.
        return re.split(r"^## \d", text, maxsplit=1, flags=re.MULTILINE)[0]
    if path == "AGENTS.md":
        # The section that lists the banned words.
        return re.sub(
            r"^## Writing prose\n.*?(?=^## |\Z)", lambda m: "\n" * m[0].count("\n"),
            text, flags=re.MULTILINE | re.DOTALL,
        )
    return text


@functools.cache
def _files() -> dict[str, str]:
    listed = subprocess.run(
        ["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, text=True, check=True,
    ).stdout.split("\0")
    return {
        path: _prose(path, (ROOT / path).read_text(encoding="utf-8"))
        for path in sorted(listed)
        if any(fnmatchcase(path, glob) for glob in READ)
        and not any(fnmatchcase(path, glob) for glob in LEFT_OUT)
        # Deleted in the working tree and still in the index.
        and (ROOT / path).is_file()
    }


def _function_lines(text: str, name: str) -> range:
    for node in ast.parse(text).body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return range(node.lineno, (node.end_lineno or node.lineno) + 1)
    return range(0)


def _check(files: dict[str, str], allowed: tuple[Allowed, ...]) -> tuple[list[Hit], list[Allowed]]:
    """The hits no entry covers, and the entries that cover no hit."""
    phrases = [re.compile(entry.phrase) for entry in allowed]
    hits: list[Hit] = []
    used: set[int] = set()
    for path, text in files.items():
        entries = [i for i, entry in enumerate(allowed) if fnmatchcase(path, entry.glob)]
        scopes: dict[int, range] = {}
        for number, line in enumerate(text.split("\n"), 1):
            for hit in BANNED.finditer(line):
                covering = set()
                for i in entries:
                    if not any(m.start() <= hit.start() and hit.end() <= m.end()
                               for m in phrases[i].finditer(line)):
                        continue
                    if (function := allowed[i].function) is not None:
                        if i not in scopes:
                            scopes[i] = _function_lines(text, function)
                        if number not in scopes[i]:
                            continue
                    covering.add(i)
                used |= covering
                if not covering:
                    hits.append(Hit(path, number, line.strip()))
    # One row per line, however many banned words it has.
    return list(dict.fromkeys(hits)), [e for i, e in enumerate(allowed) if i not in used]


@functools.cache
def _result() -> tuple[list[Hit], list[Allowed]]:
    return _check(_files(), ALLOWED)


def test_no_figurative_verbs():
    hits, _ = _result()
    assert not hits, (
        'Figurative verbs; rewrite them as AGENTS.md "Writing prose" says:\n'
        + "\n".join(f"{hit.path}:{hit.line}: {hit.text}" for hit in hits)
    )


def test_allowlist_entries_are_used():
    _, stale = _result()
    assert not stale, "ALLOWED entries that match nothing; delete them:\n" + "\n".join(
        f"{entry.glob}: {entry.phrase}" for entry in stale
    )


def test_the_matcher():
    lock = Allowed("src/*", r"\bholds a lock\b", "a lock")
    step = Allowed("src/*", r"\bthan carried\b", "hashed", "step")

    def lines(text: str, path: str = "src/a.py") -> list[int]:
        return [hit.line for hit in _check({path: text}, (lock, step))[0]]

    assert lines("_hold_lock(_carried_tiers, held_back)") == []
    assert lines("fine\nthe table holds rows") == [2]
    assert lines("A push Silently LANDS") == [1]
    assert lines("it holds a lock") == []
    assert lines("it holds a lock", "docs/a.md") == [1], "the glob limits an entry"
    assert lines("it holds a lock and carries rows") == [1], "an entry covers its phrase, not the line"
    code = 'def step():\n    """Rather than carried."""\n\ndef other():\n    """Rather than carried."""\n'
    assert lines(code) == [5], "a function entry covers that function alone"


def test_the_parts_left_out_keep_the_line_numbers():
    agents = "one\n## Writing prose\nnot holds\n## Next\nit holds rows\n"
    assert _prose("AGENTS.md", agents).split("\n")[4] == "it holds rows"
    assert "not holds" not in _prose("AGENTS.md", agents)
    assert _prose("CHANGELOG.md", "## [Unreleased]\nnew\n## 1.2.3 (2026-01-01)\nit holds\n") == (
        "## [Unreleased]\nnew\n")
