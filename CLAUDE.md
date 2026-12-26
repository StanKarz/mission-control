# mission-control

`mc`, a Textual TUI that tracks several Claude Code projects at once. `README.md` covers what it
does and its non-goals, `GUIDE.md` has every command.

## Commands

```sh
uv run pytest                            # proof it works: 144 tests, ~11s
uv run python -m mission_control doctor  # read-only look at the real projects
uv run python shots.py                   # re-render the README screenshots after a UI change
```

## Rules the code depends on

- Progress and activity are derived on open, never stored. `progress.toml` holds intent only.
- `cmd` and `gh_pr` checks never run in a render path.
- Anything that moves sessions is a dry run without `--go`, archives to `~/.claude/archive/` first
  and compares line counts after. Nothing is deleted.
- A path encodes to a slug one way only. Never decode a slug; read the real path from the session's
  `cwd` field.
- No writes to `~/.claude.json`, and no model calls.

## Watch out for

- With an editable install, edits here are live straight away in `mc`, in the SessionStart hook
  (`mc brief --hook`) and in the linked `/init-project` and `/next-phase` skills. Run the tests
  before leaving a change in place.
- Don't use `--go` on the real session store to try something out. Tests build their own in `tmp_path`.
- The tests leave out the real `~/.claude` store and a live tmux server. Check those by hand and
  say what you checked.
- `SPEC.md`, `NOTES.md`, `mockup.py` and `shots/live-*` are private and gitignored. This repo is
  public, so don't quote them in commits or docs.
