"""progress.toml — the source of truth for intent.

Loaded with tomlkit so hand-written comments and key order survive a round trip;
editing this file in Vim is a first-class workflow, not a fallback.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import tomlkit
from tomlkit.container import OutOfOrderTableProxy
from tomlkit.items import AoT, Table

def _default_config_path() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else Path.home() / ".config"
    return base / "mission-control" / "progress.toml"


PATH = Path(os.environ["MC_CONFIG"]).expanduser() if os.environ.get("MC_CONFIG") \
    else _default_config_path()

# "paused" and "archived" are deliberately different: paused work is coming
# back and stays on the roster, archived work is filed away and does not.
VALID_STATUS = ("active", "blocked", "paused", "done", "archived", "ignored")

# Used when [meta] says nothing. Deliberately conservative: one root, and no
# assumptions about anyone's home directory layout beyond it.
DEFAULT_ROOTS = ["~/projects"]


@dataclass
class Check:
    name: str
    type: str
    value: str = ""
    done: bool = False


@dataclass
class PastPhase:
    """A finished phase, as `mc phase` recorded it when the next one began."""
    name: str
    closed: str                     # ISO date
    met: list[str] = field(default_factory=list)
    unmet: list[str] = field(default_factory=list)

    def summary(self) -> str:
        """`ACT baseline, closed 22 Nov, 4/7 met` — one line for the hero and brief."""
        try:
            when = date.fromisoformat(self.closed).strftime("%-d %b")
        except ValueError:
            when = self.closed or "?"
        total = len(self.met) + len(self.unmet)
        tail = f", {len(self.met)}/{total} met" if total else ""
        return f"{self.name}, closed {when}{tail}"


@dataclass
class Project:
    name: str
    path: Path
    status: str = "active"
    phase: str = ""
    desc: str = ""
    repos: list[Path] = field(default_factory=list)
    aliases: list[str] = field(default_factory=list)
    checks: list[Check] = field(default_factory=list)
    history: list[PastPhase] = field(default_factory=list)

    @property
    def exists(self) -> bool:
        return self.path.is_dir()

    @property
    def visible(self) -> bool:
        return self.status != "ignored"


@dataclass
class Config:
    doc: tomlkit.TOMLDocument
    projects: list[Project]
    questions: list[str]
    roots: list[Path] = field(default_factory=list)
    ignore: list[str] = field(default_factory=list)

    @property
    def paths(self) -> list[str]:
        return [str(p.path) for p in self.projects]

    @property
    def new_project_root(self) -> Path:
        """Where `mc new` puts things: the first configured root."""
        return self.roots[0] if self.roots else _expand(DEFAULT_ROOTS[0])

    # -- monthly checkpoint ------------------------------------------------
    def answers_for(self, period: str) -> list[str]:
        """Answers recorded for a "YYYY-MM" period, or empty."""
        block = (self.doc.get("checkpoints") or {}).get(period) or {}
        return [str(a) for a in block.get("answers", [])]

    def set_status(self, name: str, status: str) -> None:
        """Change a project's status in place, preserving everything else."""
        block = (self.doc.get("projects") or {}).get(name)
        if block is not None and status in VALID_STATUS:
            block["status"] = status

    def set_path(self, name: str, path: str) -> None:
        """Point a project at its new location, as `mc mv --go` leaves it."""
        block = (self.doc.get("projects") or {}).get(name)
        if block is not None:
            _set_key(block, "path", path)

    def add_ignore(self, path: str) -> None:
        """Append `path` to `[meta] ignore`, creating either if it is missing.

        No matching happens here; the caller decides what counts as already
        ignored, by slug, the way `Store.classify` reads the list.
        """
        meta = self.doc.get("meta")
        if meta is None:
            self.doc.append("meta", tomlkit.table())
            meta = self.doc["meta"]
        if meta.get("ignore") is None:
            arr = tomlkit.array()
            arr.multiline(True)
            _set_key(meta, "ignore", arr)
        meta["ignore"].append(path)
        self.ignore.append(path)

    def set_check_done(self, name: str, index: int, done: bool) -> bool:
        """Tick or untick one `manual` check. Returns whether it wrote anything.

        Addressed by position rather than by name: check names are free text and
        nothing stops two of them matching, so a name lookup could tick the wrong
        box. `load()` builds `Project.checks` straight from this array in order,
        so the index the caller is holding is the index here.

        Only `manual` is writable, and that restriction lives here because this
        is the one place that writes. Everything else is a predicate — forcing a
        `path` or `cmd` check to done would store an answer beside a measured one
        with no way to tell them apart afterwards, and the predicate would go on
        disagreeing forever.
        """
        block = (self.doc.get("projects") or {}).get(name)
        if block is None:
            return False
        arr = block.get("checks")
        if arr is None or not (0 <= index < len(arr)):
            return False
        if str(arr[index].get("type", "manual")) != "manual":
            return False
        arr[index]["done"] = done
        return True

    def close_phase(self, name: str, new_phase: str, passing: list[bool],
                    carry: bool = False) -> PastPhase | None:
        """End the current phase and start `new_phase`. Mutates `self.doc` only.

        The old phase goes into the project's `history` with the names of the
        checks it met and did not meet, then its checks are removed so the
        percentage measures the new phase alone. A percentage that spans every
        phase mostly reports how much of the past went well. With `carry`, unmet
        checks stay as the first checks of the new phase.

        `passing` lines up with the `checks` array by position, the same
        addressing `set_check_done` uses. Returns the recorded phase, or None
        when there was nothing to record (no phase name and no checks).

        The edits go through the file's text rather than tomlkit's tree, because
        tomlkit gets layout wrong in two ways here: a comment after an array
        entry counts as part of it, so deleting the last check also deleted the
        next section's heading; and an appended table lands under whatever
        comment trails the project. Checks are cut out line by line, history is
        appended at the end of the file (TOML allows a table's entries anywhere),
        and the result is re-parsed and checked before it replaces the document.
        """
        block = (self.doc.get("projects") or {}).get(name)
        if block is None:
            return None
        arr = block.get("checks")
        names = [str(c.get("name", "?")) for c in arr] if arr is not None else []
        if len(passing) != len(names):
            raise ValueError(f"{len(passing)} results for {len(names)} checks")
        old = str(block.get("phase", ""))
        past = None
        if old or names:
            past = PastPhase(
                name=old or "(unnamed)",
                closed=date.today().isoformat(),
                met=[n for n, ok in zip(names, passing) if ok],
                unmet=[n for n, ok in zip(names, passing) if not ok],
            )
        keep = [i for i, ok in enumerate(passing) if carry and not ok]
        drop = [i for i in range(len(names)) if i not in keep]
        _set_key(block, "phase", new_phase)
        tail = "\n" + _history_block(name, past) if past else ""

        text = _cut_entries(tomlkit.dumps(self.doc), name, "checks", drop)
        doc = tomlkit.parse(text.rstrip("\n") + "\n" + tail)
        left = (doc["projects"][name].get("checks") or [])
        if [str(c.get("name", "?")) for c in left] != [names[i] for i in keep]:
            # The text cut misread this file. tomlkit's own deletion is always
            # correct TOML; it may just take a trailing comment with it.
            for i in reversed(drop):
                del arr[i]
            if not keep and arr is not None:
                del block["checks"]
            doc = tomlkit.parse(tomlkit.dumps(self.doc).rstrip("\n") + "\n" + tail)
        self.doc = doc
        return past

    def set_answers(self, period: str, answers: list[str]) -> None:
        """Write answers into the document, creating the table as needed.

        Mutates `self.doc` only — call `save()` to persist. Kept separate so a
        failed write can never leave the in-memory config disagreeing with disk.
        """
        checkpoints = self.doc.get("checkpoints")
        if checkpoints is None:
            checkpoints = tomlkit.table(is_super_table=True)
            self.doc["checkpoints"] = checkpoints
        block = checkpoints.get(period)
        if block is None:
            block = tomlkit.table()
            checkpoints[period] = block
        arr = tomlkit.array()
        arr.multiline(True)
        for a in answers:
            arr.append(a)
        block["answers"] = arr
        block["answered"] = date.today().isoformat()


def _toml_list(items: list[str]) -> str:
    if not items:
        return "[]"
    return "[\n" + "".join(f"  {tomlkit.item(x).as_string()},\n" for x in items) + "]"


def _history_block(name: str, past: PastPhase) -> str:
    """One `[[projects."name".history]]` entry as TOML text."""
    return (f"[[projects.{tomlkit.item(name).as_string()}.history]]\n"
            f"phase  = {tomlkit.item(past.name).as_string()}\n"
            f'closed = "{past.closed}"\n'
            f"met    = {_toml_list(past.met)}\n"
            f"unmet  = {_toml_list(past.unmet)}\n")


def _cut_entries(text: str, project: str, key: str, drop: list[int]) -> str:
    """Remove entries of `[[projects."project".key]]` by position, as text.

    An entry runs from its header to its last non-blank, non-comment line
    before the next header. Comments after that belong to whatever follows and
    are left alone. Entries are numbered in file order, which is the order
    tomlkit and every other parser give the array.
    """
    if not drop:
        return text
    lines = text.splitlines(keepends=True)
    headers = [i for i, ln in enumerate(lines) if ln.lstrip().startswith("[")]
    mine = []
    for i in headers:
        line = lines[i].strip()
        if not line.startswith("[["):
            continue
        try:
            parsed = tomllib.loads(line)
        except tomllib.TOMLDecodeError:
            continue
        if list(parsed) == ["projects"] and list(parsed["projects"]) == [project] \
                and list(parsed["projects"][project]) == [key]:
            mine.append(i)
    cut: set[int] = set()
    for k in drop:
        if k >= len(mine):
            continue
        start = mine[k]
        end = next((h for h in headers if h > start), len(lines))
        while end > start + 1 and (not lines[end - 1].strip()
                                   or lines[end - 1].lstrip().startswith("#")):
            end -= 1
        if end < len(lines) and not lines[end].strip():
            end += 1                    # and one blank line, so gaps don't pile up
        cut.update(range(start, end))
    return "".join(ln for i, ln in enumerate(lines) if i not in cut)


def _set_key(block, key: str, value) -> None:
    """Set a key on a project's table without filing it under a trailing comment.

    tomlkit appends a new key after everything in the table's body, and the
    body includes comment lines that trail the table, such as the divider for
    the next section. That is how `desc` lines ended up beneath
    `# ── archived`. A new key goes after the table's last existing key instead.
    This reaches into tomlkit's container, so anything unexpected falls back to
    a plain set, which is still correct TOML, just less tidy.
    """
    if key in block:
        block[key] = value
        return
    # A table split across the file (its checks or history further down) is a
    # proxy; its own keys live in the first real table.
    table = block._tables[0] if isinstance(block, OutOfOrderTableProxy) else block
    try:
        body = table.value.body
        last = next(k for k, v in reversed(body)
                    if k is not None and not isinstance(v, (Table, AoT)))
        table.value._insert_after(last, key, value)
    except (AttributeError, StopIteration, KeyError, ValueError):
        block[key] = value


def _expand(p: str) -> Path:
    return Path(os.path.expanduser(p))


def load(path: Path | None = None) -> Config:
    f = path or PATH
    if not f.exists():
        return Config(tomlkit.document(), [], [])
    doc = tomlkit.parse(f.read_text())
    projects = []
    for name, body in (doc.get("projects") or {}).items():
        status = str(body.get("status", "active"))
        if status not in VALID_STATUS:
            status = "active"
        projects.append(
            Project(
                name=name,
                path=_expand(str(body.get("path", ""))),
                status=status,
                phase=str(body.get("phase", "")),
                desc=str(body.get("desc", "")),
                repos=[_expand(str(r)) for r in body.get("repos", [])] or
                      [_expand(str(body.get("path", "")))],
                aliases=[str(a) for a in body.get("aliases", [])],
                checks=[
                    Check(
                        name=str(c.get("name", "?")),
                        type=str(c.get("type", "manual")),
                        value=str(c.get("value", "")),
                        done=bool(c.get("done", False)),
                    )
                    for c in body.get("checks", [])
                ],
                history=[
                    PastPhase(
                        name=str(h.get("phase", "")),
                        closed=str(h.get("closed", "")),
                        met=[str(m) for m in h.get("met", [])],
                        unmet=[str(u) for u in h.get("unmet", [])],
                    )
                    for h in body.get("history", [])
                ],
            )
        )
    meta = doc.get("meta") or {}
    questions = [str(q) for q in meta.get("checkpoint_questions", [])]
    roots = [_expand(str(r)) for r in meta.get("project_roots", DEFAULT_ROOTS)]
    ignore = [str(i) for i in meta.get("ignore", [])]
    return Config(doc, projects, questions, roots, ignore)


def save(cfg: Config, path: Path | None = None) -> None:
    (path or PATH).write_text(tomlkit.dumps(cfg.doc))
