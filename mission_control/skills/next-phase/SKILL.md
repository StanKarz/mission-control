---
name: next-phase
description: Close a project's current phase in mission-control and define the next one. Records which checks the finished phase met, clears them so the percentage measures the new phase alone, then writes measurable checks for what comes next.
---

# next-phase

This skill ships with mission control (`mc`) and is installed by
`mc install-skill`, next to /init-project. Use it when the work on a project
has moved on: the phase is finished, or abandoned in favour of something else.
/init-project is for a project's first checks, or for adding checks to the
phase that is already running.

The config is `$MC_CONFIG` if that is set, otherwise
`${XDG_CONFIG_HOME:-~/.config}/mission-control/progress.toml`. Resolve the real
path with the shell before editing (it is often a symlink into a dotfiles repo;
edit the target, not a copy).

Why phases close rather than accumulate: the percentage is `passing ÷ total`
for the checks in the file. If every phase's checks stayed, a project in its
fourth phase would read 80% while the current phase had barely started, and the
number would mostly report how well the past went.

## 1. Read the phase as it stands

- If invoked with an argument, treat it as the project name. Otherwise run
  `mc brief`, which matches the current directory against `path` in the config.
- If the project is not tracked, or has no phase and no checks, there is
  nothing to close. Say so and use /init-project instead.
- If any checks are `cmd` or `gh_pr`, run `mc check <name>` first. The roster
  only shows their cached results, and this review should use fresh ones.
- Show the person the current `phase` and each check with whether it passes.

## 2. Settle the unmet checks

For each check that does not pass, ask whether it belongs to the next phase or
should be dropped. Dropping is not hiding: `mc phase` records every unmet check
by name in the project's history either way.

- All of them carry: pass `--carry` in step 3.
- None carry: no flag.
- Some carry: pass `--carry`, then delete the dropped ones from the config by
  hand after step 3.

If every check passes, skip this step.

## 3. Name the next phase and close the current one

If `CLAUDE.md` or the README has a roadmap with phase names, propose the next
one from it. Otherwise ask. A phase name is a few words ("SmolVLA fine-tune",
"writeup", "ship v0.1"), and a deadline in it is fine if the person uses one.

Then run:

```sh
mc phase <project> "<new phase name>" [--carry]
```

It runs the slow checks once more, appends a `[[projects."<name>".history]]`
entry (old phase name, date closed, `met` and `unmet` check names), removes the
old checks apart from carried ones, and sets `phase`. Read its output back to
the person. Do not write history entries by hand.

Define checks for this one phase only. Phases after it are not designed yet,
and checks written for them now are guesses. The roadmap belongs in
`CLAUDE.md` as prose; `progress.toml` holds the measurable contract for the
phase that is running.

## 4. Define done for the new phase

Invoke the /init-project skill for this project and follow it from its step 2
(read what exists, scope, draw out predicates, write them). The phase is set
already, and any carried checks are in place and count towards its target of
3–6 checks.

## 5. Confirm

Run `mc brief` in the project. It should show the new phase, a
`previous phase:` line for the one just closed, and the new checks' count. If
there are `cmd` checks, run `mc check <name>` so the first reading of the new
phase is a real one.
