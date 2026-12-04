# Integrating agents with the tracker

`track.py` is agent-agnostic: any agent that can run a shell command can report progress.

## Setup (once per build)

```sh
cp tasks.example.json my-build/tasks.json     # edit ids/titles
python3 track.py --dir my-build init --tasks my-build/tasks.json
python3 serve.py --dir my-build               # dashboard
```

`export BUILD_TRACKER_DIR=/path/to/my-build` (or pass `--dir`) so agents need no path flags.
Task file format: a list or `{"tasks": [...]}` of `{"id","title","model"}`; `model` is a free-text label.
Writes are atomic and lock-protected, so several agents may call `set` concurrently.

## The one command every agent runs

```sh
python3 track.py set <id> <pending|running|done|failed> "<note>"
```

Shared instruction text (used in every snippet below):

> Report progress with `python3 track.py set <task-id> running "<what you start>"` when you begin a task,
> and `done` or `failed` with a one-line note when you finish. Use the task ids from tasks.json.
> Never edit status.json by hand.

## Claude Code (verified: CLAUDE.md and hooks are standard Claude Code features)

Add to the project `CLAUDE.md`:

```markdown
## Build tracker
Report progress with `python3 track.py set <task-id> running "<note>"` when you start a task and
`done`/`failed` with a one-line note when finished. Task ids are in tasks.json. Never edit status.json.
```

Optional hook (`.claude/settings.json`). A hook cannot know the task id, so this only logs on a fixed task; prefer the CLAUDE.md instruction.

```json
{"hooks": {"SubagentStop": [{"hooks": [{"type": "command",
  "command": "python3 track.py set BUILD running \"subagent finished\""}]}]}}
```

(Hook schema not re-verified on this machine; check the Claude Code hooks docs before relying on it.)

## Cursor (UNVERIFIED: Cursor / cursor-agent is not installed on the machine this was written on)

Per Cursor's documented project rules, create `.cursor/rules/build-tracker.mdc`:

```markdown
---
description: Report build progress to the tracker
alwaysApply: true
---
Report progress with `python3 track.py set <task-id> running "<note>"` when you start a task and
`done`/`failed` with a one-line note when finished. Task ids are in tasks.json. Never edit status.json.
```

Cursor's agent must be allowed to run terminal commands (approve or allowlist `python3 track.py`).

## Antigravity (agy)

Verified locally: `agy` CLI exists (flags include `--print`, `--agent`, `--settings`,
`--dangerously-skip-permissions`); a global instruction file `~/.gemini/GEMINI.md` exists and
is loaded as global rules; existing projects here keep workspace rules as markdown files with
YAML front matter (`name`, `description`) under `.agents/rules/`.
Not verified: whether `agy` itself loads `.agents/rules/` (observed only as a convention in
existing repos, not from agy documentation); confirm in a test session.

Create `.agents/rules/build-tracker.md`:

```markdown
---
name: build-tracker
description: Report build progress to the tracker
---
Report progress with `python3 track.py set <task-id> running "<note>"` when you start a task and
`done`/`failed` with a one-line note when finished. Task ids are in tasks.json. Never edit status.json.
```

Fallback that works regardless: put the same text in the prompt, e.g.
`agy --print "Task T2: ... Report progress with python3 track.py set T2 running|done|failed '<note>'"`.
The agy permission allowlist (`command(...)` entries in its settings) must permit `python3`.

## Adding or renaming tasks mid-build

```sh
python3 track.py add T7 "Fix flaky test" --model sonnet --wave 2   # new task, state pending
python3 track.py retitle T7 "Fix flaky network test"
```

Both take the same lock and atomic write as `set`, never touch a task's state, note, start or end,
and mirror the change into the tasks file (if it exists) so a later `init --force` keeps it.
`add` on an existing id only updates its title (and `--model` / `--wave` when given).
`wave` (an optional integer per task, also accepted in tasks.json) groups tasks into gantt phases.

## Mirroring into gantt-swarm-tracker

```sh
python3 track.py gantt-export                     # one pass
python3 track.py gantt-export --watch 2           # keep mirroring every 2 s
python3 track.py gantt-export --gantt-dir ../repo/.tracker
```

Writes, in the gantt dir (default: the tracker dir):

- `plan.json`: one phase per `wave` (`w<N>`, "Wave N"; tasks without a wave go to `build`), phase
  status from task states, one agent per task. Other top-level fields you set (`project`, `tagline`,
  `targets`, `appUrl`, ...) are preserved.
- `events/<id>.jsonl`: one event per `status.json` log entry. The first `running` becomes `start`,
  later ones `progress`; `done` (pct 100), `failed`, and `pending` → `note`. A task that went straight
  to `done`/`failed` gets a synthesized `start` 60 s earlier. Ids are sanitized for file names.
- `.gantt-cursor`: how much of the log was mirrored, so re-runs never duplicate events. The first
  run backfills the whole history; re-initialising `status.json` restarts from its new log.

## Token usage and cost

```sh
python3 track.py tokens T3 --in 120000 --out 18000 --cache-read 900000 --cache-write 40000 --model claude-sonnet-5-5
```

Writes `tokens/<id>.json` (in the gantt dir) in gantt-swarm-tracker's format:
`{agent, input, cacheWrite, cacheRead, output, turns, model}`, where `input` includes `cacheWrite`
(`--in` is the uncached input). Values are totals and replace the previous file. `--model` defaults to
the task's model label. Any other collector that writes this format works too (optional
`contextUsed`/`contextPeak` add a context-% badge).

`serve.py` exposes `/tokens.json` (from `--tokens-dir`, default `DIR/tokens`); the dashboard shows
per-task in/out/cache/cost badges and header TOKENS / COST KPIs. Cost is an estimate at Anthropic
API list prices (as of 2026-11-03, table in `track.py` `PRICES`), resolved from the full model id
(e.g. `claude-opus-4-6`, `us.anthropic.claude-sonnet-5-5-v1:0`); a bare label (`opus`, `sonnet`,
`haiku`, `fable`) means the current generation. Older generations (opus 3/4/4.1, sonnet 3.5-4.5,
haiku 3/3.5) have their own rows. A version not in the table is priced as its family's newest listed
version and flagged "unverified price" (`priceUnverified` in `/tokens.json`). Unknown models show `$?`. Cache writes cost input × 2.0 (1-hour TTL, Claude Code's default);
set `TRACKER_CACHE_TTL=5m` for the 5-minute TTL (× 1.25).
