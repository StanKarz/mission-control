"""Tests for the pure logic.

Weighted towards the places where a bug is silent and expensive: slug encoding
(gets it wrong and history is orphaned), reconcile planning (gets it wrong and
history is *moved* somewhere wrong), and the date arithmetic behind reports.

Anything touching the real ~/.claude store or a live tmux server is left to
manual verification — the value there was in observing real behaviour, and a
mock of a wrong assumption just enshrines the wrong assumption.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from mission_control import checks, config, modals, report
from mission_control.reconcile import plan_move, plan_repair
from mission_control.sessions import slug


# ── slug encoding ────────────────────────────────────────────────────────
@pytest.mark.parametrize("path,expected", [
    ("/Users/x/projects/blog", "-Users-x-projects-blog"),
    ("/Users/x/my_app", "-Users-x-my-app"),          # underscore -> dash
    ("/Users/x/.config/ghostty", "-Users-x--config-ghostty"),   # dot -> dash
    ("/Users/x/a.b_c-d", "-Users-x-a-b-c-d"),
])
def test_slug_encodes_forwards(path, expected):
    assert slug(path) == expected


def test_slug_is_lossy_and_therefore_never_decodable():
    """Three different paths collapse to one slug. This is *why* the code only
    ever encodes forwards and recovers real paths from the cwd field."""
    assert slug("/x/my-app") == slug("/x/my_app") == slug("/x/my.app")


# ── reconcile planning ───────────────────────────────────────────────────
def test_plan_move_carries_nested_sub_repos(tmp_path, monkeypatch):
    """A sub-repo inside a project has its own slug. Moving the parent must
    re-slug the whole subtree, or the nested session is silently orphaned."""
    store = tmp_path / "store"
    store.mkdir()
    src, dst = Path("/w/proj"), Path("/w/archive/proj")
    for name in (slug(src), slug(src) + "-vendor-lib"):
        (store / name).mkdir()
    monkeypatch.setattr("mission_control.reconcile.STORE", store)

    ops = plan_move(src, dst)
    slugs = {o.dst.name for o in ops if o.kind == "slug"}
    assert slug(dst) in slugs
    assert slug(dst) + "-vendor-lib" in slugs, "nested sub-repo was dropped"
    assert sum(o.kind == "dir" for o in ops) == 1


def test_plan_move_is_a_noop_shape_when_nothing_is_tracked(tmp_path, monkeypatch):
    store = tmp_path / "store"
    store.mkdir()
    monkeypatch.setattr("mission_control.reconcile.STORE", store)
    ops = plan_move(Path("/w/proj"), Path("/w/other"))
    assert [o.kind for o in ops] == ["dir"]


def test_plan_repair_only_renames_the_slug(tmp_path):
    ops = plan_repair(tmp_path / "-old-slug", Path("/w/projects/blog"))
    assert len(ops) == 1 and ops[0].kind == "slug"
    assert ops[0].dst.name == slug("/w/projects/blog")


# ── checks engine ────────────────────────────────────────────────────────
def _project(tmp_path, checks_):
    return config.Project(name="p", path=tmp_path, checks=checks_)


def test_path_check_reflects_the_filesystem(tmp_path):
    c = config.Check(name="artifact", type="path", value="out/result.json")
    p = _project(tmp_path, [c])
    assert checks.evaluate_fast(p, c) is False
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "result.json").touch()
    assert checks.evaluate_fast(p, c) is True


def test_manual_check_uses_its_flag(tmp_path):
    done = config.Check(name="a", type="manual", done=True)
    todo = config.Check(name="b", type="manual", done=False)
    p = _project(tmp_path, [done, todo])
    assert checks.evaluate_fast(p, done) is True
    assert checks.evaluate_fast(p, todo) is False


def test_progress_is_recomputed_not_remembered(tmp_path):
    c = config.Check(name="artifact", type="path", value="done.txt")
    p = _project(tmp_path, [c, config.Check(name="m", type="manual", done=True)])
    assert checks.progress(p) == (1, 2, 50.0)
    (tmp_path / "done.txt").touch()
    assert checks.progress(p) == (2, 2, 100.0), "must re-measure, not cache"


def test_no_checks_reports_zero_total_not_zero_percent(tmp_path):
    passing, total, pct = checks.progress(_project(tmp_path, []))
    assert (passing, total) == (0, 0)


def test_slow_checks_are_not_evaluated_inline(tmp_path):
    """cmd/gh_pr must never run during a render — they shell out or hit
    the network, and `brief` runs on every session start."""
    cmd = config.Check(name="tests", type="cmd", value="exit 0")
    assert checks.is_fast(cmd) is False
    assert checks.evaluate_fast(_project(tmp_path, [cmd]), cmd) is None


def test_unresolved_slow_checks_never_overstate_progress(tmp_path):
    p = _project(tmp_path, [config.Check(name="t", type="cmd", value="true")])
    assert checks.progress(p)[0] == 0


# ── checkpoint window ────────────────────────────────────────────────────
@pytest.mark.parametrize("day,expected", [
    (date(2026, 7, 28), False), (date(2026, 7, 29), True), (date(2026, 7, 31), True),
    (date(2026, 12, 29), True),                        # year rollover
    (date(2026, 2, 25), False), (date(2026, 2, 26), True),   # 28-day February
    (date(2024, 2, 26), False), (date(2024, 2, 27), True),   # leap February
    (date(2026, 8, 1), False),
])
def test_checkpoint_opens_only_at_month_end(day, expected):
    assert modals.is_open(day) is expected


# ── report periods ───────────────────────────────────────────────────────
def test_week_bounds_run_monday_to_sunday():
    start, end = report.week_bounds(date(2026, 7, 29))   # a Wednesday
    assert start == date(2026, 7, 27) and start.weekday() == 0
    assert end == date(2026, 8, 2) and end.weekday() == 6


def test_week_bounds_go_backwards():
    assert report.week_bounds(date(2026, 7, 29), back=1)[0] == date(2026, 7, 20)


@pytest.mark.parametrize("day,first,last", [
    (date(2026, 7, 15), date(2026, 7, 1), date(2026, 7, 31)),
    (date(2026, 2, 10), date(2026, 2, 1), date(2026, 2, 28)),
    (date(2024, 2, 10), date(2024, 2, 1), date(2024, 2, 29)),   # leap
    (date(2026, 12, 5), date(2026, 12, 1), date(2026, 12, 31)),
])
def test_month_bounds(day, first, last):
    assert report.month_bounds(day) == (first, last)


def test_month_bounds_walk_back_across_january():
    assert report.month_bounds(date(2026, 1, 15), back=1) == (
        date(2025, 12, 1), date(2025, 12, 31))


# ── config round trip ────────────────────────────────────────────────────
CONFIG = """\
# a comment that must survive
[meta]
project_roots = ["~/code"]
ignore = ["~/Desktop"]
checkpoint_questions = ["What shipped?"]

[projects."demo"]
path = "{path}"
status = "active"
phase = "building"

  [[projects."demo".checks]]
  name = "readme"
  type = "path"
  value = "README.md"

  [[projects."demo".checks]]
  name = "outline written"
  type = "manual"
"""


def _write(tmp_path) -> Path:
    f = tmp_path / "progress.toml"
    f.write_text(CONFIG.format(path=tmp_path))
    return f


def test_load_parses_meta_and_projects(tmp_path):
    cfg = config.load(_write(tmp_path))
    assert [p.name for p in cfg.projects] == ["demo"]
    assert cfg.questions == ["What shipped?"]
    assert cfg.roots == [Path.home() / "code"]
    assert cfg.ignore == ["~/Desktop"]
    assert cfg.projects[0].checks[0].type == "path"


def test_saving_preserves_comments_and_structure(tmp_path):
    f = _write(tmp_path)
    cfg = config.load(f)
    cfg.set_answers("2026-07", ["shipped the thing"])
    config.save(cfg, f)
    text = f.read_text()
    assert "# a comment that must survive" in text
    assert config.load(f).answers_for("2026-07") == ["shipped the thing"]
    assert len(config.load(f).projects) == 1


def test_set_status_rejects_unknown_values(tmp_path):
    f = _write(tmp_path)
    cfg = config.load(f)
    cfg.set_status("demo", "nonsense")
    config.save(cfg, f)
    assert config.load(f).projects[0].status == "active"

    cfg.set_status("demo", "done")
    config.save(cfg, f)
    assert config.load(f).projects[0].status == "done"


def test_ticking_a_manual_check_round_trips(tmp_path):
    """The `done` key is absent in the fixture, so this also covers writing one
    that was never there — /init-project does not always emit it."""
    f = _write(tmp_path)
    cfg = config.load(f)
    assert cfg.projects[0].checks[1].done is False

    assert cfg.set_check_done("demo", 1, True) is True
    config.save(cfg, f)
    assert "# a comment that must survive" in f.read_text()
    assert config.load(f).projects[0].checks[1].done is True

    cfg.set_check_done("demo", 1, False)
    config.save(cfg, f)
    assert config.load(f).projects[0].checks[1].done is False


def test_only_manual_checks_can_be_ticked(tmp_path):
    """Progress is measured, never remembered. A hand-set `done` beside a
    predicate would leave two answers and no way to tell which one you meant."""
    f = _write(tmp_path)
    cfg = config.load(f)
    before = f.read_text()
    assert cfg.set_check_done("demo", 0, True) is False   # a path check
    config.save(cfg, f)
    assert f.read_text() == before


@pytest.mark.parametrize("name,index", [("demo", 7), ("demo", -1), ("ghost", 0)])
def test_ticking_refuses_anything_it_cannot_address(tmp_path, name, index):
    f = _write(tmp_path)
    cfg = config.load(f)
    assert cfg.set_check_done(name, index, True) is False


def test_missing_config_is_empty_not_an_error(tmp_path):
    cfg = config.load(tmp_path / "nope.toml")
    assert cfg.projects == [] and cfg.questions == []


# ── transcript tailing ───────────────────────────────────────────────────
def _entry(**kw):
    kw.setdefault("timestamp", datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"))
    return json.dumps(kw)


def test_tail_survives_a_truncated_first_line(tmp_path):
    from mission_control.sessions import _tail_entries
    f = tmp_path / "s.jsonl"
    f.write_text("{ this is not valid json\n" + _entry(type="user") + "\n")
    entries = _tail_entries(f)
    assert [e["type"] for e in entries] == ["user"]


def test_tail_reads_only_the_window(tmp_path):
    from mission_control.sessions import _tail_entries
    f = tmp_path / "s.jsonl"
    f.write_text("\n".join(_entry(type="user", n=i) for i in range(500)) + "\n")
    assert len(_tail_entries(f, window=2_000)) < 500


# ── merge collisions ─────────────────────────────────────────────────────
def test_merge_never_replaces_a_longer_transcript_with_a_stub(tmp_path, monkeypatch):
    """Two slug dirs can hold the same session id: a live session keeps writing
    to its old slug after a move, regenerating a short stub of a transcript
    that also exists, far longer, in the new one. The stub has the *newer*
    mtime, so newest-wins would silently destroy real history."""
    import os
    from mission_control import reconcile

    store = tmp_path / "store"
    src = store / "-old-slug"
    dst = store / "-new-slug"
    src.mkdir(parents=True)
    dst.mkdir(parents=True)
    name = "aaaa-bbbb.jsonl"
    (dst / name).write_text("\n".join(f'{{"n":{i}}}' for i in range(500)) + "\n")
    (src / name).write_text("\n".join(f'{{"n":{i}}}' for i in range(20)) + "\n")
    # the stub is the most recently written file
    os.utime(dst / name, (1, 1))

    monkeypatch.setattr(reconcile, "STORE", store)
    monkeypatch.setattr(reconcile, "ARCHIVE", tmp_path / "archive")
    ok, log = reconcile.apply([reconcile.Op("slug", src, dst)])

    surviving = sum(1 for _ in (dst / name).open())
    assert surviving == 500, f"history was truncated to {surviving} lines"
    assert ok, f"verification should pass: {log}"


def test_merge_keeps_files_unique_to_each_side(tmp_path, monkeypatch):
    from mission_control import reconcile
    store = tmp_path / "store"
    src, dst = store / "-a", store / "-b"
    src.mkdir(parents=True)
    dst.mkdir(parents=True)
    (src / "one.jsonl").write_text('{"a":1}\n')
    (dst / "two.jsonl").write_text('{"b":1}\n')
    monkeypatch.setattr(reconcile, "STORE", store)
    monkeypatch.setattr(reconcile, "ARCHIVE", tmp_path / "archive")
    ok, log = reconcile.apply([reconcile.Op("slug", src, dst)])
    assert {f.name for f in dst.glob("*.jsonl")} == {"one.jsonl", "two.jsonl"}
    assert ok, log


def test_merge_refuses_to_resolve_divergent_transcripts(tmp_path, monkeypatch):
    """Two continuations of the same session id where neither contains the
    other. Choosing by size or mtime destroys whichever loses, so the merge
    must report it and leave both alone."""
    from mission_control import reconcile
    store = tmp_path / "store"
    src, dst = store / "-old", store / "-new"
    src.mkdir(parents=True)
    dst.mkdir(parents=True)
    name = "s.jsonl"
    (dst / name).write_text("\n".join(f'{{"n":{i}}}' for i in range(60)) + "\n")
    (src / name).write_text("\n".join(f'{{"x":{i}}}' for i in range(20)) + "\n")
    monkeypatch.setattr(reconcile, "STORE", store)
    monkeypatch.setattr(reconcile, "ARCHIVE", tmp_path / "archive")

    ok, log = reconcile.apply([reconcile.Op("slug", src, dst)])
    assert not ok, "a divergent merge must not report success"
    assert any("divergent" in l for l in log), log
    assert (src / name).exists(), "the divergent file must be left in place"
    assert sum(1 for _ in (dst / name).open()) == 60, "target must be untouched"


def test_merge_drops_a_redundant_prefix_and_removes_the_empty_dir(tmp_path, monkeypatch):
    from mission_control import reconcile
    store = tmp_path / "store"
    src, dst = store / "-old", store / "-new"
    src.mkdir(parents=True)
    dst.mkdir(parents=True)
    name = "s.jsonl"
    full = "\n".join(f'{{"n":{i}}}' for i in range(60)) + "\n"
    (dst / name).write_text(full)
    (src / name).write_text("\n".join(f'{{"n":{i}}}' for i in range(20)) + "\n")
    monkeypatch.setattr(reconcile, "STORE", store)
    monkeypatch.setattr(reconcile, "ARCHIVE", tmp_path / "archive")

    ok, log = reconcile.apply([reconcile.Op("slug", src, dst)])
    assert ok, log
    assert (dst / name).read_text() == full
    assert not src.exists(), "stale slug dir should be gone once redundant"


# ── tmux target resolution ───────────────────────────────────────────────
def _fake_tmux(layout: str, extra: dict | None = None):
    """Stand in for the tmux binary, returning a fixed pane layout."""
    extra = extra or {}
    def run(*args, timeout=5):
        if args[0] == "list-panes":
            return 0, layout
        if args[0] == "display-message":
            for k, v in extra.items():
                if k in args:
                    return 0, v
            return 0, ""
        return 0, ""
    return run


def test_neighbour_left_is_geometry_not_focus(monkeypatch):
    """tmux resolves {left-of} against the *active* pane, which is not always
    the pane asking — after opening a work pane, focus moves there, and the
    query can wrap around to point back at the roster itself."""
    from mission_control import launcher
    layout = "\n".join([
        "%1 0 108 0 44",       # left pane
        "%2 109 179 0 44",     # roster, right
    ])
    monkeypatch.setenv("TMUX", "1")
    monkeypatch.setenv("TMUX_PANE", "%2")
    monkeypatch.setattr(launcher, "_tmux", _fake_tmux(layout))
    assert launcher._neighbour_left() == "%1"


def test_no_neighbour_when_alone_in_the_window(monkeypatch):
    from mission_control import launcher
    monkeypatch.setenv("TMUX", "1")
    monkeypatch.setenv("TMUX_PANE", "%1")
    monkeypatch.setattr(launcher, "_tmux", _fake_tmux("%1 0 179 0 44"))
    assert launcher._neighbour_left() is None

    t = launcher.resolve_target()
    assert t.reason == "no-pane"
    assert t.can_split, "alone in the window means build the layout, not refuse"


def test_stacked_panes_are_not_left_neighbours(monkeypatch):
    """A pane above or below shares no vertical span, so it is not 'to the
    left' however its columns happen to line up."""
    from mission_control import launcher
    layout = "\n".join([
        "%1 0 179 0 21",       # full-width, above
        "%2 0 179 22 44",      # full-width, below (us)
    ])
    monkeypatch.setenv("TMUX", "1")
    monkeypatch.setenv("TMUX_PANE", "%2")
    monkeypatch.setattr(launcher, "_tmux", _fake_tmux(layout))
    assert launcher._neighbour_left() is None


def test_nearest_left_pane_wins(monkeypatch):
    from mission_control import launcher
    layout = "\n".join([
        "%1 0 49 0 44",
        "%2 50 108 0 44",      # nearer to us
        "%3 109 179 0 44",     # us
    ])
    monkeypatch.setenv("TMUX", "1")
    monkeypatch.setenv("TMUX_PANE", "%3")
    monkeypatch.setattr(launcher, "_tmux", _fake_tmux(layout))
    assert launcher._neighbour_left() == "%2"


def test_busy_neighbour_is_refused_not_split(monkeypatch):
    """Splitting again on every press would fragment the window."""
    from mission_control import launcher
    layout = "%1 0 108 0 44\n%2 109 179 0 44"
    monkeypatch.setenv("TMUX", "1")
    monkeypatch.setenv("TMUX_PANE", "%2")
    monkeypatch.setattr(launcher, "_tmux",
                        _fake_tmux(layout, {"#{pane_current_command}": "claude"}))
    t = launcher.resolve_target()
    assert t.pane == "%1"
    assert t.reason == "busy" and not t.usable and not t.can_split


def test_idle_shell_neighbour_is_usable(monkeypatch):
    from mission_control import launcher
    layout = "%1 0 108 0 44\n%2 109 179 0 44"
    monkeypatch.setenv("TMUX", "1")
    monkeypatch.setenv("TMUX_PANE", "%2")
    monkeypatch.setattr(launcher, "_tmux",
                        _fake_tmux(layout, {"#{pane_current_command}": "zsh"}))
    t = launcher.resolve_target()
    assert t.pane == "%1" and t.usable


# ── retire / unretire ────────────────────────────────────────────────────
def _seed_project(tmp_path, monkeypatch, sizes=(("", 40), ("-vendor-lib", 12))):
    from mission_control import reconcile
    store, arch = tmp_path / "store", tmp_path / "archive"
    store.mkdir()
    monkeypatch.setattr(reconcile, "STORE", store)
    monkeypatch.setattr(reconcile, "ARCHIVE", arch)
    proj = tmp_path / "projects" / "demo"
    proj.mkdir(parents=True)
    for suffix, n in sizes:
        d = store / (slug(proj) + suffix)
        d.mkdir()
        (d / "s.jsonl").write_text("\n".join(f'{{"i":{i}}}' for i in range(n)) + "\n")
        (d / "memory").mkdir()
        (d / "memory" / "note.md").write_text("keep me\n")
    return reconcile, store, arch, proj


def test_retire_then_unretire_round_trips(tmp_path, monkeypatch):
    """The retire docstring promises 'moving the directory back fully restores
    it'. That has to hold for the whole slug subtree, not just the root."""
    reconcile, store, arch, proj = _seed_project(tmp_path, monkeypatch)
    before = {d.name: sum(1 for _ in (d / "s.jsonl").open()) for d in store.iterdir()}

    ok, _ = reconcile.retire("demo", reconcile.slugs_under(proj))
    assert ok and not list(store.iterdir()), "retire should empty the store"

    ok, _ = reconcile.unretire("demo")
    after = {d.name: sum(1 for _ in (d / "s.jsonl").open()) for d in store.iterdir()}
    assert ok
    assert after == before, "line counts must survive the round trip"
    assert all((d / "memory" / "note.md").exists() for d in store.iterdir())
    assert not (arch / "shipped" / "demo").exists(), "empty archive dir should go"


def test_unretire_reports_when_there_is_nothing_to_restore(tmp_path, monkeypatch):
    reconcile, *_ = _seed_project(tmp_path, monkeypatch)
    ok, log = reconcile.unretire("never-retired")
    assert not ok and "nothing retired" in log[0]


def test_unretire_dry_run_moves_nothing(tmp_path, monkeypatch):
    reconcile, store, arch, proj = _seed_project(tmp_path, monkeypatch)
    reconcile.retire("demo", reconcile.slugs_under(proj))
    ok, log = reconcile.unretire("demo", dry_run=True)
    assert ok and len(log) == 2
    assert not list(store.iterdir()), "dry run must not restore anything"


# ── what tmux reports for a pane running Claude Code ─────────────────────
def test_a_pane_running_claude_is_named_claude_not_a_version(monkeypatch):
    """Claude Code sets its process title to its own version, so tmux answers
    `2.1.284` for `pane_current_command`. Reported raw, the refusal reads like
    a version problem rather than "claude is already running in that pane"."""
    from mission_control import launcher
    monkeypatch.setattr(launcher, "in_tmux", lambda: True)
    monkeypatch.setattr(launcher, "_neighbour_left", lambda: "%3")
    monkeypatch.setenv("TMUX_PANE", "%9")
    monkeypatch.setattr(launcher, "_tmux", lambda *a, **k: (0, "2.1.284"))

    t = launcher.resolve_target()
    assert t.reason == "busy" and not t.usable
    assert "claude is running there" in t.problem
    assert "2.1.284" not in t.problem


@pytest.mark.parametrize("cmd", ["nvim", "python3.13", "uv", "htop"])
def test_other_busy_commands_keep_their_real_name(monkeypatch, cmd):
    from mission_control import launcher
    monkeypatch.setattr(launcher, "in_tmux", lambda: True)
    monkeypatch.setattr(launcher, "_neighbour_left", lambda: "%3")
    monkeypatch.setenv("TMUX_PANE", "%9")
    monkeypatch.setattr(launcher, "_tmux", lambda *a, **k: (0, cmd))
    assert launcher.resolve_target().problem.startswith(f"{cmd} is running there")


# ── the CLI's front door ─────────────────────────────────────────────────
def _run(argv, monkeypatch) -> int:
    from mission_control import __main__ as cli
    monkeypatch.setattr("sys.argv", ["mc", *argv])
    return cli.main()


@pytest.mark.parametrize("flag", ["--help", "-h", "help"])
def test_help_prints_usage_to_stdout_and_exits_zero(flag, monkeypatch, capsys):
    assert _run([flag], monkeypatch) == 0
    out = capsys.readouterr()
    assert "usage: mc" in out.out
    assert out.err == "", "help is not an error"


def test_unknown_command_is_an_error_that_points_at_help(monkeypatch, capsys):
    """It used to print the whole command list, which reads as "here are some
    commands" rather than "that is not one of them"."""
    assert _run(["wat"], monkeypatch) == 2
    out = capsys.readouterr()
    assert "unknown command 'wat'" in out.err
    assert "mc --help" in out.err
    assert "mc doctor" not in out.err, "don't dump the whole list on a typo"


def test_every_command_in_the_usage_text_actually_dispatches():
    """The usage block is hand-written, so it can drift from the dispatch."""
    import re
    from mission_control import __main__ as cli
    named = set(re.findall(r"^  mc ([a-z][a-z-]*)", cli.__doc__, re.M))
    source = Path(cli.__file__).read_text()
    for name in named:
        assert f'"{name}"' in source, f"usage lists `mc {name}` but nothing dispatches it"


# ── report colours ───────────────────────────────────────────────────────
def test_each_project_gets_its_own_colour_in_a_report():
    from mission_control.report import colours_for
    names = ["blog", "robo-scholar", "sql-cheat-sheet", "tui-mission-control"]
    got = colours_for(names)
    assert len(set(got.values())) == len(names), "two projects shared a colour"


def test_a_projects_colour_is_the_same_every_run():
    """Derived from the name, not from position, so a project keeps its colour
    week to week. It only moves when another project got there first, which is
    the price of guaranteeing they differ inside one report."""
    from mission_control.report import colours_for
    week1 = colours_for(["blog", "robo-scholar", "tui-mission-control"])
    week2 = colours_for(["robo-scholar", "blog", "tui-mission-control"])
    assert week1 == week2, "colour must not depend on report order"

    # a project that nobody collides with keeps its colour as the report grows
    alone = colours_for(["robo-scholar"])["robo-scholar"]
    assert colours_for(["blog", "robo-scholar"])["robo-scholar"] == alone


def test_more_projects_than_colours_still_renders():
    from mission_control import report
    pal = report.palette()
    names = [f"p{i}" for i in range(len(pal) + 3)]
    got = report.colours_for(names)
    assert len(got) == len(names)
    assert all(v in pal for v in got.values())


def test_no_two_palette_entries_are_shades_of_one_colour():
    """The first palette paired 36/96 and 33/93 — the normal and bright form of
    one hue, which themes render as the same colour twice. Two projects then
    looked identical even though the code had given them different codes."""
    from mission_control import report
    for pal in (report.PALETTE, report.PALETTE_8):
        bare = [c.split(";")[-1] for c in pal]
        assert len(set(bare)) == len(bare)
        # 3x and 9x are the same hue in the basic range
        basic = [int(c) for c in bare if len(c) == 2 and c.isdigit()]
        assert not any((a % 10) == (b % 10) and a != b
                       for a in basic for b in basic), "bright/normal pair in palette"


def test_falls_back_to_basic_colours_without_256_support(monkeypatch):
    from mission_control import report
    monkeypatch.setenv("TERM", "vt100")
    monkeypatch.delenv("COLORTERM", raising=False)
    assert report.palette() == report.PALETTE_8
    monkeypatch.setenv("TERM", "xterm-256color")
    assert report.palette() == report.PALETTE


# ── the working layout: two panes, never three ───────────────────────────
def test_alone_in_the_window_splits(monkeypatch):
    from mission_control import launcher
    monkeypatch.setattr(launcher, "in_tmux", lambda: True)
    monkeypatch.setenv("TMUX_PANE", "%1")
    monkeypatch.setattr(launcher, "_tmux", _fake_tmux("%1 0 179 0 44"))
    assert launcher.plan_roster().action == "split"


def test_an_already_split_window_uses_the_pane_it_has(monkeypatch):
    """The whole point: running this in a hand-split window used to make a
    third pane. Two panes in, two panes out."""
    from mission_control import launcher
    layout = "%1 0 99 0 44\n%2 101 199 0 44"
    monkeypatch.setattr(launcher, "in_tmux", lambda: True)
    monkeypatch.setenv("TMUX_PANE", "%1")
    monkeypatch.setattr(launcher, "_tmux",
                        _fake_tmux(layout, {"#{pane_current_command}": "zsh"}))
    monkeypatch.setattr(launcher, "runs_roster", lambda pane: False)
    plan = launcher.plan_roster()
    assert plan.action == "send", "must not split a window that is already split"
    assert plan.pane == "%2", "the roster belongs on the right"


def test_a_busy_neighbour_is_refused_rather_than_typed_into(monkeypatch):
    from mission_control import launcher
    layout = "%1 0 99 0 44\n%2 101 199 0 44"
    monkeypatch.setattr(launcher, "in_tmux", lambda: True)
    monkeypatch.setenv("TMUX_PANE", "%1")
    monkeypatch.setattr(launcher, "_tmux",
                        _fake_tmux(layout, {"#{pane_current_command}": "2.1.284"}))
    monkeypatch.setattr(launcher, "runs_roster", lambda pane: False)
    plan = launcher.plan_roster()
    assert plan.action == "refuse"
    assert "claude is running" in plan.problem


def test_a_second_run_notices_the_roster_is_already_up(monkeypatch):
    from mission_control import launcher
    layout = "%1 0 99 0 44\n%2 101 199 0 44"
    monkeypatch.setattr(launcher, "in_tmux", lambda: True)
    monkeypatch.setenv("TMUX_PANE", "%1")
    monkeypatch.setattr(launcher, "_tmux", _fake_tmux(layout))
    monkeypatch.setattr(launcher, "runs_roster", lambda pane: True)
    plan = launcher.plan_roster()
    assert plan.action == "already" and plan.pane == "%2"


def test_from_the_right_hand_pane_it_falls_back_to_the_left(monkeypatch):
    """Still two panes. Better than a third, even though the roster ends up on
    the wrong side of the convention."""
    from mission_control import launcher
    layout = "%1 0 99 0 44\n%2 101 199 0 44"
    monkeypatch.setattr(launcher, "in_tmux", lambda: True)
    monkeypatch.setenv("TMUX_PANE", "%2")
    monkeypatch.setattr(launcher, "_tmux",
                        _fake_tmux(layout, {"#{pane_current_command}": "zsh"}))
    monkeypatch.setattr(launcher, "runs_roster", lambda pane: False)
    plan = launcher.plan_roster()
    assert plan.action == "send" and plan.pane == "%1"


def test_stacked_panes_are_not_side_neighbours(monkeypatch):
    """A horizontal split has no left or right neighbour, so there is nowhere
    to put the roster except a new pane."""
    from mission_control import launcher
    layout = "%1 0 179 0 21\n%2 0 179 23 44"
    monkeypatch.setattr(launcher, "in_tmux", lambda: True)
    monkeypatch.setenv("TMUX_PANE", "%1")
    monkeypatch.setattr(launcher, "_tmux", _fake_tmux(layout))
    monkeypatch.setattr(launcher, "runs_roster", lambda pane: False)
    assert launcher.plan_roster().action == "refuse"


# ── live state: a finished session that is still open ────────────────────
def _transcript(store, project, entries, age):
    """Write a transcript for `project` whose last write was `age` seconds ago."""
    import os
    import time

    from mission_control.sessions import slug
    d = store / slug(project)
    d.mkdir(parents=True, exist_ok=True)
    f = d / "abc.jsonl"
    f.write_text("\n".join(json.dumps(e) for e in entries) + "\n")
    t = time.time() - age
    os.utime(f, (t, t))
    return f


FINISHED = [
    {"type": "user", "timestamp": "2026-11-22T10:00:00Z",
     "message": {"content": "do the thing"}},
    {"type": "assistant", "timestamp": "2026-11-22T10:01:00Z",
     "message": {"stop_reason": "end_turn", "content": []}},
]


def test_needs_you_outlasts_the_cutoff_while_claude_is_open(tmp_path, monkeypatch):
    """Claude writes nothing while it waits, so recency alone let "needs you"
    expire after 90 seconds, exactly when you had looked away."""
    from mission_control import sessions
    monkeypatch.setattr(sessions, "STORE", tmp_path / "store")
    proj = tmp_path / "proj"
    proj.mkdir()
    _transcript(tmp_path / "store", proj, FINISHED, age=600)
    store = sessions.Store()
    assert store.live_state(str(proj), is_open=True).state == "needs-you"


def test_without_an_open_pane_recency_still_decides(tmp_path, monkeypatch):
    """Outside tmux nothing vouches for the process, so an old transcript is a
    closed session, not one waiting on you."""
    from mission_control import sessions
    monkeypatch.setattr(sessions, "STORE", tmp_path / "store")
    proj = tmp_path / "proj"
    proj.mkdir()
    _transcript(tmp_path / "store", proj, FINISHED, age=600)
    store = sessions.Store()
    assert store.live_state(str(proj), is_open=False).state == "idle"
    _transcript(tmp_path / "store", proj, FINISHED, age=5)
    assert store.live_state(str(proj), is_open=False).state == "needs-you"


def test_claude_dirs_picks_out_panes_running_claude(monkeypatch):
    """Claude Code titles its process with its version, so that is what tmux
    reports; a shell in the same directory is not a session."""
    from mission_control import launcher
    listing = "\n".join([
        "zsh\t/Users/x/projects/alpha",
        "2.1.330\t/Users/x/projects/Beta",
        "claude\t/Users/x/projects/gamma/",
        "nvim\t/Users/x/projects/delta",
    ])
    monkeypatch.setattr(launcher, "_tmux", lambda *a, **k: (0, listing))
    assert launcher.claude_dirs() == {"/users/x/projects/beta",
                                      "/users/x/projects/gamma"}


def test_runs_claude_matches_the_launch_directory_only(tmp_path):
    """Sessions are keyed on the launch directory, so Claude running in a
    subdirectory writes someone else's transcript."""
    from mission_control import launcher
    proj = tmp_path / "Proj"
    (proj / "src").mkdir(parents=True)
    root = str(proj.resolve()).lower()
    assert launcher.runs_claude(proj, {root})
    assert not launcher.runs_claude(proj, {root + "/src"})
    assert not launcher.runs_claude(proj, set())


# ── mc add / mc init / mc install-skill ──────────────────────────────────
def test_add_lands_below_meta_in_a_starter_config(tmp_path):
    """The starter header lists the valid statuses, "archived" among them, and
    that comment used to be taken for the archived section."""
    from mission_control import __main__ as cli
    cfg = tmp_path / "progress.toml"
    cfg.write_text(cli.STARTER)
    cli._add_block(cfg, "demo", tmp_path / "demo")
    text = cfg.read_text()
    assert text.index("[meta]") < text.index('[projects."demo"]')
    assert config.load(cfg).projects[0].name == "demo"


def test_add_goes_before_a_hand_drawn_archived_divider(tmp_path):
    from mission_control import __main__ as cli
    cfg = tmp_path / "progress.toml"
    cfg.write_text(
        "# status: active | done | archived\n\n[meta]\n\n"
        "# ── active ──────\n\n[projects.\"a\"]\npath = \"/a\"\n\n"
        "# ── archived ────\n\n[projects.\"z\"]\npath = \"/z\"\nstatus = \"archived\"\n"
    )
    cli._add_block(cfg, "new", tmp_path / "new")
    text = cfg.read_text()
    assert text.index('[projects."a"]') < text.index('[projects."new"]') \
        < text.index("# ── archived")


def test_init_force_overwrites_and_its_absence_refuses(tmp_path, monkeypatch):
    """The refusal told you to pass --force, which the parser threw away."""
    import sys

    from mission_control import __main__ as cli
    cfg = tmp_path / "progress.toml"
    cfg.write_text("mine")
    monkeypatch.setattr(config, "PATH", cfg)
    monkeypatch.setattr(sys, "argv", ["mc", "init"])
    assert cli.main() == 2 and cfg.read_text() == "mine"
    monkeypatch.setattr(sys, "argv", ["mc", "init", "--force"])
    assert cli.main() == 0 and cfg.read_text() == cli.STARTER


def test_the_skills_ship_inside_the_package():
    from mission_control import __main__ as cli
    assert cli.shipped_skills() == ["init-project", "next-phase"]
    for name in cli.shipped_skills():
        text = (cli.SKILLS_SRC / name / "SKILL.md").read_text()
        assert text.startswith(f"---\nname: {name}\n")
        assert "~/dotfiles" not in text and "Desktop" not in text, \
            "a shipped skill must not point at one machine's layout"


def test_install_skill_links_once_and_never_clobbers(tmp_path, monkeypatch):
    from mission_control import __main__ as cli
    monkeypatch.setattr(cli, "SKILLS_DST", tmp_path / "skills")
    dst = tmp_path / "skills" / "init-project" / "SKILL.md"
    other = tmp_path / "skills" / "next-phase" / "SKILL.md"

    assert cli.cmd_install_skill(force=False) == 0
    assert dst.is_symlink() and other.is_symlink()
    assert dst.resolve() == (cli.SKILLS_SRC / "init-project" / "SKILL.md").resolve()
    assert cli.cmd_install_skill(force=False) == 0, "a second run is a no-op"

    dst.unlink()
    other.unlink()
    dst.write_text("someone's own edits")
    assert cli.cmd_install_skill(force=False) == 2
    assert dst.read_text() == "someone's own edits"
    assert other.is_symlink(), "one skill in the way must not block the rest"

    assert cli.cmd_install_skill(force=True) == 0
    assert dst.is_symlink()
    assert (dst.parent / "SKILL.md.bak").read_text() == "someone's own edits"


# ── mc phase: closing one phase and starting the next ────────────────────
PHASED = """\
[meta]
project_roots = ["{root}"]

[projects."demo"]
path  = "{proj}"
phase = "baselines"

[[projects."demo".checks]]
name  = "baseline run"
type  = "path"
value = "results.json"

[[projects."demo".checks]]
name  = "suite green"
type  = "cmd"
value = "false"

[[projects."demo".checks]]
name  = "picked the reward"
type  = "manual"
done  = true
"""


def _phased(tmp_path, monkeypatch):
    from mission_control import checks
    proj = tmp_path / "projects" / "demo"
    proj.mkdir(parents=True)
    (proj / "results.json").write_text("{}")
    cfg = tmp_path / "progress.toml"
    cfg.write_text(PHASED.format(root=proj.parent, proj=proj))
    monkeypatch.setattr(config, "PATH", cfg)
    monkeypatch.setattr(checks, "CACHE", tmp_path / "checks.json")
    return cfg, proj


def _demo(cfg):
    return next(p for p in config.load(cfg).projects if p.name == "demo")


def test_phase_records_the_old_one_and_clears_its_checks(tmp_path, monkeypatch, capsys):
    cfg, _ = _phased(tmp_path, monkeypatch)
    assert _run(["phase", "demo", "writeup", "draft"], monkeypatch) == 0
    p = _demo(cfg)
    assert p.phase == "writeup draft", "unquoted words join into one name"
    assert p.checks == [], "the new phase starts from its own checks, not the old 2/3"
    [past] = p.history
    assert past.name == "baselines"
    assert past.met == ["baseline run", "picked the reward"]
    assert past.unmet == ["suite green"]
    assert "2/3 checks met" in capsys.readouterr().out


def test_phase_carry_keeps_only_the_unmet_checks(tmp_path, monkeypatch):
    cfg, _ = _phased(tmp_path, monkeypatch)
    assert _run(["phase", "demo", "writeup", "--carry"], monkeypatch) == 0
    p = _demo(cfg)
    assert [c.name for c in p.checks] == ["suite green"]
    assert p.checks[0].value == "false", "a carried check keeps its predicate"
    assert p.history[0].unmet == ["suite green"], "carried or not, it was unmet"


def test_phase_runs_slow_checks_fresh_rather_than_trusting_the_cache(tmp_path, monkeypatch):
    """The record should say what was true at the close. A pass cached last
    week for a command that now fails must not be written into history."""
    from mission_control import checks
    cfg, _ = _phased(tmp_path, monkeypatch)
    checks.record(_demo(cfg), {"suite green": True})
    assert _run(["phase", "demo", "writeup"], monkeypatch) == 0
    assert _demo(cfg).history[0].unmet == ["suite green"]


def test_phase_refuses_the_phase_it_is_already_in(tmp_path, monkeypatch):
    cfg, _ = _phased(tmp_path, monkeypatch)
    before = cfg.read_text()
    assert _run(["phase", "demo", "baselines"], monkeypatch) == 2
    assert _run(["phase", "demo"], monkeypatch) == 2, "no new name is a usage error"
    assert cfg.read_text() == before


def test_history_accumulates_in_order(tmp_path, monkeypatch):
    cfg, _ = _phased(tmp_path, monkeypatch)
    _run(["phase", "demo", "writeup"], monkeypatch)
    _run(["phase", "demo", "ship"], monkeypatch)
    p = _demo(cfg)
    assert [h.name for h in p.history] == ["baselines", "writeup"]
    assert p.history[1].met == [] and p.history[1].unmet == []
    assert p.history[1].summary().startswith("writeup, closed ")
    assert "met" not in p.history[1].summary(), "no checks means no x/y to report"


def test_brief_names_the_previous_phase(tmp_path, monkeypatch):
    from mission_control import __main__ as cli
    _, proj = _phased(tmp_path, monkeypatch)
    _run(["phase", "demo", "writeup"], monkeypatch)
    lines = cli._brief_lines(str(proj))
    assert any(ln.startswith("previous phase: baselines, closed ") and ln.endswith("2/3 met")
               for ln in lines), lines


# ── mc mv takes the config with it ───────────────────────────────────────
def test_mv_go_points_the_config_at_the_new_path(tmp_path, monkeypatch):
    """It used to stop at "now update `path` in progress.toml", so a moved
    project read "path missing" until edited by hand."""
    import os
    import time
    _, store, _, proj = _seed_project(tmp_path, monkeypatch, sizes=(("", 5),))
    old = time.time() - 3600         # not a live session
    for f in store.rglob("*.jsonl"):
        os.utime(f, (old, old))
    cfg = tmp_path / "progress.toml"
    cfg.write_text(f'[projects."demo"]\npath = "{proj}"\nstatus = "active"\n')
    monkeypatch.setattr(config, "PATH", cfg)
    dest = tmp_path / "archived"
    dest.mkdir()

    assert _run(["mv", "demo", str(dest), "--go"], monkeypatch) == 0
    p = config.load(cfg).projects[0]
    assert p.path == dest / "demo" and p.exists
    assert [d.name for d in store.iterdir()] == [slug(dest / "demo")]


def test_mv_dry_run_leaves_the_config_alone(tmp_path, monkeypatch):
    _, _, _, proj = _seed_project(tmp_path, monkeypatch, sizes=(("", 5),))
    cfg = tmp_path / "progress.toml"
    cfg.write_text(f'[projects."demo"]\npath = "{proj}"\n')
    monkeypatch.setattr(config, "PATH", cfg)
    before = cfg.read_text()
    assert _run(["mv", "demo", str(tmp_path)], monkeypatch) == 0
    assert cfg.read_text() == before and proj.is_dir()


# ── mc new opens straight into /init-project ─────────────────────────────
def _new_env(tmp_path, monkeypatch, has_skill: bool):
    import os

    from mission_control import __main__ as cli
    root = tmp_path / "projects"
    cfg = tmp_path / "progress.toml"
    cfg.write_text(f'[meta]\nproject_roots = ["{root}"]\n')
    monkeypatch.setattr(config, "PATH", cfg)
    monkeypatch.setattr(cli, "SKILLS_DST", tmp_path / "skills")
    if has_skill:
        (tmp_path / "skills" / "init-project").mkdir(parents=True)
        (tmp_path / "skills" / "init-project" / "SKILL.md").write_text("x")
    monkeypatch.chdir(tmp_path)      # cmd_new chdirs; this puts it back afterwards
    calls = []
    monkeypatch.setattr(os, "execvp", lambda f, argv: calls.append(argv))
    return cli, root, calls


def test_new_opens_claude_on_init_project(tmp_path, monkeypatch):
    import os
    cli, root, calls = _new_env(tmp_path, monkeypatch, has_skill=True)
    cli.cmd_new("demo", launch=True)
    assert calls == [["claude", "/init-project"]], "exactly one exec, with the skill"
    assert Path(os.getcwd()) == (root / "demo").resolve()
    assert (root / "demo" / ".git").is_dir()


def test_new_without_the_skill_opens_plain_claude(tmp_path, monkeypatch, capsys):
    cli, _, calls = _new_env(tmp_path, monkeypatch, has_skill=False)
    cli.cmd_new("demo", launch=True)
    assert calls == [["claude"]]
    assert "mc install-skill" in capsys.readouterr().out


def test_new_takes_a_name_not_a_path(tmp_path, monkeypatch):
    cli, _, calls = _new_env(tmp_path, monkeypatch, has_skill=True)
    assert cli.cmd_new("../escape", launch=True) == 2
    assert not (tmp_path / "escape").exists() and calls == []


# ── mc fix after a plain mv ──────────────────────────────────────────────
def test_fix_repairs_the_path_and_the_sessions_after_a_plain_mv(tmp_path, monkeypatch, capsys):
    """After `mv`, the stale path in the config still matches the old slug, so
    nothing looked stranded and `fix` said so. It has to fix the path first."""
    import os
    import shutil
    import time
    _, store, _, proj = _seed_project(tmp_path, monkeypatch, sizes=(("", 5),))
    old = time.time() - 3600
    for f in store.rglob("*.jsonl"):
        # real transcripts record the launch directory; `fix` matches on it
        f.write_text("".join(json.dumps({"cwd": str(proj), "i": i}) + "\n" for i in range(5)))
        os.utime(f, (old, old))
    archived = tmp_path / "archived"
    archived.mkdir()
    cfg = tmp_path / "progress.toml"
    cfg.write_text(f'[meta]\nproject_roots = ["{proj.parent}", "{archived}"]\n\n'
                   f'[projects."demo"]\npath = "{proj}"\n')
    monkeypatch.setattr(config, "PATH", cfg)
    monkeypatch.setattr("mission_control.sessions.STORE", store)
    shutil.move(str(proj), str(archived / "demo"))

    before = cfg.read_text()
    assert _run(["fix"], monkeypatch) == 0
    out = capsys.readouterr().out
    assert "update 1 path(s) and relink 1" in out, out
    assert cfg.read_text() == before, "a dry run writes nothing"

    assert _run(["fix", "--go"], monkeypatch) == 0
    assert config.load(cfg).projects[0].path == archived / "demo"
    assert [d.name for d in store.iterdir()] == [slug(archived / "demo")]
    assert _run(["fix"], monkeypatch) == 0
    assert "nothing stranded" in capsys.readouterr().out


LAYOUT = """\
[projects."demo"]
path   = "/nowhere/demo"
status = "active"
# ── archived ──────────

[projects."old"]
path = "/nowhere/old"

[[projects."demo".checks]]
name  = "a"
type  = "manual"
done  = true

[[projects."demo".checks]]
name  = "b"
type  = "manual"
done  = false

# ── the next section's heading ──────────

[[projects."old".checks]]
name  = "x"
type  = "manual"
"""


def test_closing_a_phase_keeps_the_comments_around_it():
    """tomlkit counts a comment after an array entry as part of the entry, so
    deleting the last check deleted the next section's heading with it; and a
    new key lands under whatever comment trails the table."""
    import tomlkit
    cfg = config.Config(tomlkit.parse(LAYOUT), [], [])
    cfg.close_phase("demo", "next", [True, False])
    out = tomlkit.dumps(cfg.doc)
    assert "# ── the next section's heading" in out
    assert out.index('phase = "next"') < out.index("# ── archived"), \
        "a new key belongs above the divider that trails its table"
    assert out.rstrip().endswith('unmet  = [\n  "b",\n]')
    assert [c["name"] for c in cfg.doc["projects"]["old"]["checks"]] == ["x"]


def test_closing_a_phase_falls_back_to_tomlkit_if_the_text_cut_misreads(monkeypatch):
    import tomlkit
    monkeypatch.setattr(config, "_cut_entries", lambda text, *a: text)
    cfg = config.Config(tomlkit.parse(LAYOUT), [], [])
    cfg.close_phase("demo", "next", [True, False], carry=True)
    assert [c["name"] for c in cfg.doc["projects"]["demo"]["checks"]] == ["b"]
    assert cfg.doc["projects"]["demo"]["history"][0]["met"] == ["a"]


# ── mc ignore: "not a project" without editing the config ────────────────
def _ignore_env(tmp_path, monkeypatch, toml='[meta]\nignore = [\n  "/elsewhere",   # kept\n]\n'):
    from mission_control import sessions
    store = tmp_path / "store"
    store.mkdir()
    monkeypatch.setattr(sessions, "STORE", store)
    monkeypatch.setattr(sessions, "CACHE", tmp_path / "cache.json")
    cfg = tmp_path / "progress.toml"
    cfg.write_text(toml)
    monkeypatch.setattr(config, "PATH", cfg)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    (store / slug(scratch)).mkdir()
    (store / slug(scratch) / "s.jsonl").write_text(json.dumps({"cwd": str(scratch)}) + "\n")
    return sessions, cfg, scratch


def _bucket(sessions, cfg, kind):
    return [d.name for d, _ in sessions.Store().classify([], config.load(cfg).ignore)[kind]]


def test_ignore_moves_a_directory_from_untracked_to_ignored(tmp_path, monkeypatch, capsys):
    sessions, cfg, scratch = _ignore_env(tmp_path, monkeypatch)
    assert _bucket(sessions, cfg, "untracked") == [slug(scratch)]

    assert _run(["ignore", str(scratch)], monkeypatch) == 0
    assert "ignoring" in capsys.readouterr().out
    assert _bucket(sessions, cfg, "untracked") == []
    assert _bucket(sessions, cfg, "ignored") == [slug(scratch)]
    assert '"/elsewhere",   # kept' in cfg.read_text()

    before = cfg.read_text()
    assert _run(["ignore", str(scratch) + "/"], monkeypatch) == 0
    assert "already ignored" in capsys.readouterr().out
    assert cfg.read_text() == before, "the same directory twice is one entry"


def test_ignore_defaults_to_the_current_directory(tmp_path, monkeypatch):
    sessions, cfg, scratch = _ignore_env(tmp_path, monkeypatch)
    monkeypatch.chdir(scratch)
    assert _run(["ignore"], monkeypatch) == 0
    assert _bucket(sessions, cfg, "ignored") == [slug(scratch)]


def test_ignore_accepts_a_deleted_directory_whose_sessions_remain(tmp_path, monkeypatch):
    sessions, cfg, scratch = _ignore_env(tmp_path, monkeypatch)
    scratch.rmdir()
    assert _bucket(sessions, cfg, "stranded") == [slug(scratch)]
    assert _run(["ignore", str(scratch)], monkeypatch) == 0
    assert _bucket(sessions, cfg, "stranded") == []


def test_ignore_refuses_a_tracked_project_and_a_typo(tmp_path, monkeypatch, capsys):
    proj = tmp_path / "proj"
    proj.mkdir()
    _, cfg, _ = _ignore_env(tmp_path, monkeypatch,
                            f'[meta]\nignore = []\n\n[projects."proj"]\npath = "{proj}"\n')
    before = cfg.read_text()
    assert _run(["ignore", str(proj)], monkeypatch) == 2
    assert 'tracked as "proj"' in capsys.readouterr().err
    assert _run(["ignore", str(tmp_path / "scrach")], monkeypatch) == 2
    assert "no such directory" in capsys.readouterr().err
    assert cfg.read_text() == before


def test_ignore_creates_the_list_above_a_trailing_divider(tmp_path, monkeypatch):
    sessions, cfg, scratch = _ignore_env(
        tmp_path, monkeypatch, '[meta]\nproject_roots = []\n# ── active ──\n\n[projects."a"]\npath = "/a"\n')
    assert _run(["ignore", str(scratch)], monkeypatch) == 0
    text = cfg.read_text()
    assert text.index("ignore = [") < text.index("# ── active"), text
    assert _bucket(sessions, cfg, "ignored") == [slug(scratch)]


def test_ignore_works_without_a_meta_table(tmp_path, monkeypatch):
    sessions, cfg, scratch = _ignore_env(tmp_path, monkeypatch, '[projects."a"]\npath = "/a"\n')
    assert _run(["ignore", str(scratch)], monkeypatch) == 0
    assert _bucket(sessions, cfg, "ignored") == [slug(scratch)]


def test_doctor_names_both_ways_out_of_untracked(tmp_path, monkeypatch, capsys):
    proj = tmp_path / "proj"
    proj.mkdir()
    for toml in ("[meta]\n",                                    # first run
                 f'[projects."proj"]\npath = "{proj}"\n'):      # the usual report
        (root := tmp_path / str(len(toml))).mkdir()
        _ignore_env(root, monkeypatch, toml)
        _run(["doctor"], monkeypatch)
        out = capsys.readouterr().out
        assert "mc add <path>" in out and "mc ignore <path>" in out, out


def test_tildify_needs_a_whole_path_component():
    from mission_control import __main__ as cli
    home = Path.home()
    assert cli._tildify(home / "x") == "~/x"
    assert cli._tildify(home) == "~"
    assert cli._tildify(Path(str(home) + "ley/x")) == str(home) + "ley/x"
