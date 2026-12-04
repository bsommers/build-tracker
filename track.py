#!/usr/bin/env python3
"""Agent-agnostic build tracker (stdlib only).

  track.py init [--tasks FILE] [--force]       create status.json from a task list
  track.py set <id> <state> [note...]          update one task
  track.py show                                print current status
  track.py add <id> "<title>" [--model M] [--wave N]   add a task (or update an
                                               existing one's title/model/wave)
  track.py retitle <id> "<title>"              rename a task
  track.py gantt-export [--gantt-dir DIR] [--watch S]  mirror status.json into
                                               gantt-swarm-tracker files
  track.py tokens <id> --in N --out N [--cache-read N] [--cache-write N]
                  [--turns N] [--model M]      record token totals for a task

States: pending running done failed
Options (before or after the command): --dir DIR (default: this script's folder,
or $BUILD_TRACKER_DIR), --tasks FILE (default: DIR/tasks.json, or $BUILD_TRACKER_TASKS).

tasks.json: a list, or {"tasks": [...]}, of {"id","title","model"?}; "model" is
an optional free-text label for whichever agent/model owns the task; "wave"
is an optional integer used to group tasks into gantt phases.
status.json is rewritten atomically under a lock, so concurrent agents are safe;
add/retitle never touch a task's state, note, start or end.
"""
import argparse, contextlib, datetime, json, os, pathlib, re, sys, tempfile, time

STATES = ("pending", "running", "done", "failed")
LOCK_STALE = 30.0


def load_tasks(path):
    data = json.loads(pathlib.Path(path).read_text())
    items = data["tasks"] if isinstance(data, dict) else data
    out, seen = [], set()
    for it in items:
        if isinstance(it, (list, tuple)):
            it = dict(zip(("id", "title", "model"), it))
        tid = str(it["id"])
        if tid in seen:
            raise ValueError("duplicate task id: " + tid)
        seen.add(tid)
        t = {"id": tid, "title": str(it.get("title", tid)), "model": str(it.get("model", "")),
             "state": "pending", "note": "", "start": None, "end": None}
        if it.get("wave") is not None:
            t["wave"] = to_wave(it["wave"])
        out.append(t)
    if not out:
        raise ValueError("task list is empty")
    return out


def to_wave(v):
    if isinstance(v, bool) or not isinstance(v, (int, float, str)):
        raise ValueError("wave must be an integer: %r" % (v,))
    try:
        return int(v)
    except ValueError:
        raise ValueError("wave must be an integer: %r" % (v,)) from None


@contextlib.contextmanager
def lock(d):
    """Cross-platform advisory lock via O_EXCL lock file; breaks stale locks."""
    lp = d / ".status.lock"
    deadline = time.time() + 15
    while True:
        try:
            fd = os.open(lp, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.close(fd)
            break
        except FileExistsError:
            try:
                if time.time() - lp.stat().st_mtime > LOCK_STALE:
                    lp.unlink()
                    continue
            except FileNotFoundError:
                continue
            if time.time() > deadline:
                raise TimeoutError("could not acquire " + str(lp))
            time.sleep(0.01)
    try:
        yield
    finally:
        with contextlib.suppress(FileNotFoundError):
            lp.unlink()


def atomic_write(path, obj, indent=None):
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".status.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(obj, f, indent=indent)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise


def tasks_path(a, d):
    return pathlib.Path(a.tasks or os.environ.get("BUILD_TRACKER_TASKS") or d / "tasks.json")


def fresh(a, d):
    return {"tasks": load_tasks(tasks_path(a, d)), "log": [], "updated": time.time()}


# ---------------------------------------------------------------- add / retitle

def add_task(a, d, st):
    """Add a pending task, or update title/model/wave of an existing one (state untouched)."""
    for t in st["tasks"]:
        if t["id"] == a.id:
            t["title"] = a.title
            if a.model is not None:
                t["model"] = a.model
            if a.wave is not None:
                t["wave"] = a.wave
            break
    else:
        t = {"id": a.id, "title": a.title, "model": a.model or "",
             "state": "pending", "note": "", "start": None, "end": None}
        if a.wave is not None:
            t["wave"] = a.wave
        st["tasks"].append(t)
    sync_tasks_file(a, d, t)


def sync_tasks_file(a, d, task):
    """Mirror an add/retitle into the tasks file (if it exists) so a later init keeps it."""
    tf = tasks_path(a, d)
    if not tf.exists():
        return
    data = json.loads(tf.read_text())
    items = data["tasks"] if isinstance(data, dict) else data
    for i, it in enumerate(items):
        if isinstance(it, (list, tuple)):
            it = items[i] = dict(zip(("id", "title", "model"), it))
        if str(it.get("id")) == task["id"]:
            it["title"] = task["title"]
            if task.get("model"):
                it["model"] = task["model"]
            if "wave" in task:
                it["wave"] = task["wave"]
            break
    else:
        it = {"id": task["id"], "title": task["title"]}
        if task.get("model"):
            it["model"] = task["model"]
        if "wave" in task:
            it["wave"] = task["wave"]
        items.append(it)
    atomic_write(tf, data, indent=1)


# ---------------------------------------------------------------- gantt export

SAFE = re.compile(r"[^A-Za-z0-9._-]")
EVENT_STATE = {"running": "progress", "done": "done", "failed": "failed", "pending": "note"}


def safe_name(tid):
    """Task id -> file stem that cannot escape its directory."""
    n = SAFE.sub("_", str(tid)) or "_"
    return "_" + n if n.startswith(".") else n


def iso(ts):
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).isoformat(
        timespec="milliseconds").replace("+00:00", "Z")


def build_plan(st, old=None):
    """gantt-swarm-tracker plan.json from status.json; keeps user-set top-level fields of old."""
    tasks = st.get("tasks", [])
    waves = sorted({t["wave"] for t in tasks if isinstance(t.get("wave"), int)})
    phases = []
    keys = [("w%d" % w, "Wave %d" % w, w) for w in waves]
    if any(not isinstance(t.get("wave"), int) for t in tasks):
        keys.append(("build", "Build", None))
    for pid, name, w in keys:
        mine = [t for t in tasks if (t.get("wave") if isinstance(t.get("wave"), int) else None) == w]
        sts = [t["state"] for t in mine]
        starts = [t["start"] for t in mine if t.get("start")]
        ends = [t["end"] for t in mine if t.get("end")]
        status = ("done" if sts and all(x == "done" for x in sts)
                  else "active" if any(x in ("running", "done", "failed") for x in sts) else "pending")
        ph = {"id": pid, "name": name, "status": status}
        if starts or ends:
            ph["startedAt"] = iso(min(starts or ends))
        if status == "done" and ends:
            ph["endedAt"] = iso(max(ends))
        phases.append(ph)
    plan = dict(old or {})
    plan.setdefault("project", "Build")
    stamps = [x for t in tasks for x in (t.get("start"), t.get("end")) if x]
    stamps += [e[0] for e in st.get("log", [])[:1]]
    if stamps:
        plan["startedAt"] = iso(min(stamps))
    plan["phases"] = phases
    agents = []
    for t in tasks:
        w = t.get("wave") if isinstance(t.get("wave"), int) else None
        ag = {"id": t["id"], "name": "%s · %s" % (t["id"], t["title"]), "role": t.get("role") or "core",
              "phase": "build" if w is None else "w%d" % w, "desc": t["title"], "owns": t.get("owns") or []}
        if t.get("model"):
            ag["model"] = t["model"]
        if w is not None:
            ag["wave"] = w
        agents.append(ag)
    plan["agents"] = agents
    return plan


def _event(path, obj):
    with open(path, "a") as f:
        f.write(json.dumps(obj) + "\n")


def gantt_sync(d, g):
    """Mirror new status.json log entries into g/events/<id>.jsonl and refresh g/plan.json.
    Idempotent: g/.gantt-cursor remembers how much of the log was mirrored (reset if the log was re-inited).
    Returns the number of log entries mirrored."""
    F = d / "status.json"
    if not F.exists():
        return 0
    st = json.loads(F.read_text())
    log = st.get("log", [])
    ev = g / "events"
    ev.mkdir(parents=True, exist_ok=True)
    cf = g / ".gantt-cursor"
    try:
        cur = json.loads(cf.read_text())
        n, first = int(cur["n"]), cur.get("first")
    except (OSError, ValueError, KeyError, TypeError):
        n, first = 0, None
    head = log[0][0] if log else None
    if n > len(log) or (n and first != head):  # status.json was re-initialised: start over
        n = 0
    seen = set()
    for p in ev.glob("*.jsonl"):
        for line in p.read_text(errors="replace").splitlines():
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if isinstance(e, dict) and e.get("state") == "start":
                seen.add(str(e.get("agent", p.stem)))
    new = log[n:]
    for ts, tid, state, note in new:
        f = ev / (safe_name(tid) + ".jsonl")
        s = EVENT_STATE.get(state, "note")
        if state == "running" and tid not in seen:
            s = "start"
        elif state in ("done", "failed") and tid not in seen:  # finished with no recorded start
            _event(f, {"t": iso(ts - 60), "agent": tid, "state": "start", "pct": 0, "msg": "start"})
        if s == "start" or state in ("done", "failed"):
            seen.add(tid)
        e = {"t": iso(ts), "agent": tid, "state": s, "msg": note or state}
        if s == "start":
            e["pct"] = 0
        elif s == "done":
            e["pct"] = 100
        _event(f, e)
    pf = g / "plan.json"
    try:
        old = json.loads(pf.read_text())
        old = old if isinstance(old, dict) else None
    except (OSError, ValueError):
        old = None
    plan = build_plan(st, old)
    if plan != old:
        atomic_write(pf, plan, indent=1)
    if (n + len(new), first) != (len(log), head) or new:
        atomic_write(cf, {"n": len(log), "first": head})
    return len(new)


# ---------------------------------------------------------------- tokens & pricing

# USD per 1M tokens (input, cache read, output); Anthropic list prices as of 2026-11-03.
PRICES = {
    ("sonnet", 5, 5): (2, 0.10, 10), ("sonnet", 5, 0): (2, 0.10, 10),
    ("opus", 5, 5): (4, 0.20, 20),
    ("opus", 5, 0): (5, 0.50, 25), ("opus", 4, 8): (5, 0.50, 25),
    ("opus", 4, 7): (5, 0.50, 25), ("opus", 4, 6): (5, 0.50, 25), ("opus", 4, 5): (5, 0.50, 25),
    ("fable", 5, 2): (8, 0.20, 40), ("mythos", 5, 2): (8, 0.20, 40),
    ("fable", 5, 1): (10, 1.00, 50), ("fable", 5, 0): (10, 1.00, 50),
    ("sonnet", 4, 6): (3, 0.30, 15),
    ("haiku", 5, 5): (0.10, 0.01, 0.50),
    ("haiku", 4, 5): (1, 0.10, 5),
    # legacy generations
    ("opus", 4, 1): (15, 1.50, 75), ("opus", 4, 0): (15, 1.50, 75), ("opus", 3, 0): (15, 1.50, 75),
    ("sonnet", 4, 5): (3, 0.30, 15), ("sonnet", 4, 0): (3, 0.30, 15),
    ("sonnet", 3, 7): (3, 0.30, 15), ("sonnet", 3, 5): (3, 0.30, 15),
    ("haiku", 3, 5): (0.80, 0.08, 4), ("haiku", 3, 0): (0.25, 0.03, 1.25),
}
CURRENT = {"sonnet": (5, 5), "opus": (5, 5), "haiku": (5, 5), "fable": (5, 2), "mythos": (5, 2)}
FAMILIES = "|".join(CURRENT)
_NEW = re.compile(r"^(%s)(?:-(\d+)(?:-(\d{1,2}))?)?(?:-|$)" % FAMILIES)
_OLD = re.compile(r"^(\d+)(?:-(\d{1,2}))?-(%s)(?:-|$)" % FAMILIES)


def parse_model(model):
    """Model id or label -> (family, (major, minor) or None for a bare label), or None if not Claude."""
    m = str(model or "").strip().lower().split("[")[0].split("@")[0]
    m = re.sub(r"-v\d+(:\d+)?$", "", m)       # bedrock "-v1:0"
    m = re.split(r"[./]", m)[-1]                # "us.anthropic." / "anthropic/" prefixes
    m = re.sub(r"-\d{8}$", "", re.sub(r"^claude-", "", m))
    x = _NEW.match(m)
    if x:
        fam, major, minor = x.groups()
    else:
        x = _OLD.match(m)
        if not x:
            return None
        major, minor, fam = x.groups()
    return fam, (None if major is None else (int(major), int(minor or 0)))


def resolve_tier(model):
    """Model id or bare label -> (family, major, minor) key of PRICES, or None if unknown.
    A bare family label means the current generation; an unlisted version is priced as the
    family's newest listed version (see price_unverified)."""
    pm = parse_model(model)
    if pm is None:
        return None
    fam, ver = pm
    if ver is None or (fam,) + ver not in PRICES:
        ver = max(k[1:] for k in PRICES if k[0] == fam)
    return (fam,) + ver


def price_unverified(model):
    """True when the model names a version with no listed price (priced as its family's newest)."""
    pm = parse_model(model)
    return bool(pm and pm[1] is not None and (pm[0],) + pm[1] not in PRICES)


def context_window(model):
    """1M for Claude 5-family and opus/sonnet 4.6+, else 200K (haiku 4.5 and older, unknown)."""
    pm = parse_model(model)
    if pm is None:
        return 200_000
    fam, ver = pm
    ver = ver or CURRENT[fam]
    if fam in ("fable", "mythos") or ver[0] >= 5 or (fam in ("opus", "sonnet") and ver >= (4, 6)):
        return 1_000_000
    return 200_000


def cache_write_multiplier():
    return 1.25 if os.environ.get("TRACKER_CACHE_TTL", "").strip().lower() == "5m" else 2.0


def _num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0 else 0


def cost_usd(doc, model=None):
    """Cost of one tokens/<id>.json doc at list price; None if the model is unknown."""
    tier = resolve_tier(model if model is not None else doc.get("model"))
    if tier is None:
        return None
    pin, pcr, pout = PRICES[tier]
    inp, cw, cr, out = (_num(doc.get(k)) for k in ("input", "cacheWrite", "cacheRead", "output"))
    return (max(0, inp - cw) * pin + cw * pin * cache_write_multiplier() + cr * pcr + out * pout) / 1e6


def collect_tokens(tokdir, models=None):
    """Read tokdir/*.json (gantt token format) -> {"tasks": {id: {...}}, "total": {...}}.
    Malformed files are skipped. models maps task id -> fallback model label."""
    models = models or {}
    tasks, total = {}, {"input": 0, "cacheWrite": 0, "cacheRead": 0, "output": 0, "cost": 0.0, "unpriced": 0, "unverified": 0}
    for p in sorted(pathlib.Path(tokdir).glob("*.json")):
        try:
            doc = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(doc, dict):
            continue
        tid = str(doc.get("agent") or p.stem)
        model = doc.get("model") if isinstance(doc.get("model"), str) and doc.get("model") else models.get(tid, "")
        r = {k: _num(doc.get(k)) for k in ("input", "cacheWrite", "cacheRead", "output", "turns")}
        r["model"] = model
        tier = resolve_tier(model)
        r["tier"] = "-".join(map(str, tier)) if tier else None
        r["cost"] = cost_usd(r, model)
        r["priceUnverified"] = price_unverified(model)
        total["unverified"] += r["priceUnverified"]
        used = _num(doc.get("contextUsed")) or _num(doc.get("contextPeak"))
        r["contextPct"] = round(100 * used / context_window(model), 1) if used else None
        tasks[tid] = r
        for k in ("input", "cacheWrite", "cacheRead", "output"):
            total[k] += r[k]
        if r["cost"] is None:
            total["unpriced"] += 1
        else:
            total["cost"] += r["cost"]
    return {"tasks": tasks, "total": total}


def write_tokens(a, g, st):
    for t in st["tasks"]:
        if t["id"] == a.id:
            break
    else:
        raise ValueError("unknown task id: " + a.id)
    tok = g / "tokens"
    tok.mkdir(parents=True, exist_ok=True)
    doc = {"agent": a.id, "input": a.inp + a.cache_write, "cacheWrite": a.cache_write,
           "cacheRead": a.cache_read, "output": a.out, "turns": a.turns,
           "model": a.model if a.model is not None else t.get("model", "")}
    atomic_write(tok / (safe_name(a.id) + ".json"), doc)


def nonneg(v):
    n = int(v)
    if n < 0:
        raise argparse.ArgumentTypeError("must be >= 0")
    return n


# ---------------------------------------------------------------- CLI

def main(argv=None):
    p = argparse.ArgumentParser(prog="track.py", description=__doc__.split("\n")[0])
    p.add_argument("--dir"); p.add_argument("--tasks")
    sub = p.add_subparsers(dest="cmd", required=True)
    pi = sub.add_parser("init"); pi.add_argument("--force", action="store_true")
    pi.add_argument("--tasks", dest="tasks2")
    ps = sub.add_parser("set"); ps.add_argument("id"); ps.add_argument("state", choices=STATES)
    ps.add_argument("note", nargs="*")
    sub.add_parser("show")
    pa = sub.add_parser("add"); pa.add_argument("id"); pa.add_argument("title")
    pa.add_argument("--model"); pa.add_argument("--wave", type=int)
    pr = sub.add_parser("retitle"); pr.add_argument("id"); pr.add_argument("title")
    pg = sub.add_parser("gantt-export"); pg.add_argument("--gantt-dir")
    pg.add_argument("--watch", type=float, metavar="S")
    pt = sub.add_parser("tokens"); pt.add_argument("id")
    pt.add_argument("--in", dest="inp", type=nonneg, required=True)
    pt.add_argument("--out", type=nonneg, required=True)
    pt.add_argument("--cache-read", type=nonneg, default=0)
    pt.add_argument("--cache-write", type=nonneg, default=0)
    pt.add_argument("--turns", type=nonneg, default=0)
    pt.add_argument("--model"); pt.add_argument("--gantt-dir")
    a = p.parse_args(argv)
    if getattr(a, "tasks2", None):
        a.tasks = a.tasks2
    d = pathlib.Path(a.dir or os.environ.get("BUILD_TRACKER_DIR") or pathlib.Path(__file__).resolve().parent)
    d.mkdir(parents=True, exist_ok=True)
    F = d / "status.json"
    try:
        if a.cmd == "gantt-export":
            g = pathlib.Path(a.gantt_dir) if a.gantt_dir else d
            g.mkdir(parents=True, exist_ok=True)
            while True:
                try:
                    gantt_sync(d, g)
                except (OSError, ValueError, KeyError, TypeError) as e:
                    if a.watch is None:
                        raise
                    print("track.py gantt-export: %s" % e, file=sys.stderr)
                if a.watch is None:
                    return 0
                try:
                    time.sleep(max(0.1, a.watch))
                except KeyboardInterrupt:
                    return 0
        with lock(d):
            if a.cmd == "init":
                if F.exists() and not a.force:
                    print("status.json exists; use --force to overwrite", file=sys.stderr)
                    return 1
                atomic_write(F, fresh(a, d))
                return 0
            if F.exists():
                st = json.loads(F.read_text())
            elif a.cmd == "add" and not tasks_path(a, d).exists():
                st = {"tasks": [], "log": [], "updated": time.time()}
            else:
                st = fresh(a, d)
            if a.cmd == "show":
                for t in st["tasks"]:
                    print(t["id"], t["state"], t["title"], t["note"])
                return 0
            if a.cmd == "tokens":
                write_tokens(a, pathlib.Path(a.gantt_dir) if a.gantt_dir else d, st)
                return 0
            if a.cmd == "add":
                add_task(a, d, st)
                st["updated"] = time.time()
                atomic_write(F, st)
                return 0
            for t in st["tasks"]:
                if t["id"] == a.id:
                    break
            else:
                print("unknown task id: " + a.id, file=sys.stderr)
                return 1
            if a.cmd == "retitle":
                t["title"] = a.title
                sync_tasks_file(a, d, t)
                st["updated"] = time.time()
                atomic_write(F, st)
                return 0
            now = time.time()
            t["state"], t["note"] = a.state, " ".join(a.note)
            if a.state == "running":
                t["start"], t["end"] = now, None
            elif a.state in ("done", "failed"):
                t["end"] = now
            st["log"].append([now, a.id, a.state, t["note"]])
            st["updated"] = now
            atomic_write(F, st)
    except (OSError, ValueError, KeyError, TimeoutError) as e:
        print("track.py: %s" % e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
