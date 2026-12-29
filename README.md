# build-tracker
Tiny live dashboard for parallel-agent builds, driven by Claude Code, Antigravity (agy), Cursor or any agent that can run a shell command.

- `track.py init --tasks tasks.json` creates `status.json` (see `tasks.example.json`).
- `track.py set <id> <pending|running|done|failed> "<note>"` updates a task (atomic, safe for concurrent agents).
- `track.py add <id> "<title>" [--model M] [--wave N]` / `track.py retitle <id> "<title>"` add or rename tasks mid-build without resetting progress (same lock + atomic write; also mirrored into the tasks file).
- `track.py gantt-export [--gantt-dir DIR] [--watch S]` mirrors `status.json` into gantt-swarm-tracker files (`plan.json`, `events/<id>.jsonl`); phases come from the optional per-task `wave`.
- `track.py tokens <id> --in N --out N [--cache-read N] [--cache-write N] [--model M]` records token totals; the dashboard then shows per-task token/cost badges and a header total (est., API list price).
- `balance.py recommend --hosts hosts.json` recommends the next job slots from measured CPU, memory, and thread counts. Missing samples stay unknown and the host is held. See `docs/LOAD_BALANCE.md`.
- `serve.py` serves `index.html` + `status.json` + `/tokens.json` (default 0.0.0.0:8791, no auth - LAN only).
- Use `--dir` (or `BUILD_TRACKER_DIR`) to point at the build's tracker folder.
- Agent setup snippets: `docs/INTEGRATION.md`. Tests: `python3 -m unittest discover -s tests`.
