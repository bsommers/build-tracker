"""Tests for add/retitle, gantt-export, tokens and pricing."""
import json, os, pathlib, subprocess, sys, tempfile, threading, time, unittest, urllib.request
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import track  # noqa: E402
import importlib.util  # noqa: E402

TRACK = ROOT / "track.py"


def run(d, *args, check=True):
    r = subprocess.run([sys.executable, str(TRACK), "--dir", str(d), *args], capture_output=True, text=True)
    if check:
        assert r.returncode == 0, r.stderr
    return r


class Base(unittest.TestCase):
    def setUp(self):
        self._t = tempfile.TemporaryDirectory()
        self.addCleanup(self._t.cleanup)
        self.d = pathlib.Path(self._t.name)
        (self.d / "tasks.json").write_text(json.dumps([{"id": "A", "title": "a", "model": "opus"},
                                                       {"id": "B", "title": "b"}]))
        run(self.d, "init")

    def status(self):
        return json.loads((self.d / "status.json").read_text())

    def task(self, tid):
        return next(t for t in self.status()["tasks"] if t["id"] == tid)


class AddRetitleTests(Base):
    def test_add_appends_pending_task_and_updates_tasks_file(self):
        run(self.d, "add", "C", "see", "--model", "haiku", "--wave", "2")
        t = self.task("C")
        self.assertEqual((t["title"], t["model"], t["wave"], t["state"], t["start"]), ("see", "haiku", 2, "pending", None))
        tf = json.loads((self.d / "tasks.json").read_text())
        self.assertEqual(tf[-1], {"id": "C", "title": "see", "model": "haiku", "wave": 2})
        # a later init --force keeps the added task
        run(self.d, "init", "--force")
        self.assertEqual(self.task("C")["wave"], 2)

    def test_add_existing_and_retitle_keep_progress(self):
        run(self.d, "set", "A", "running", "busy")
        before = self.task("A")
        run(self.d, "add", "A", "renamed", "--wave", "1")
        run(self.d, "retitle", "A", "renamed again")
        after = self.task("A")
        self.assertEqual(after["title"], "renamed again")
        self.assertEqual(after["wave"], 1)
        self.assertEqual(after["model"], "opus")  # untouched without --model
        for k in ("state", "note", "start", "end"):
            self.assertEqual(after[k], before[k])
        self.assertEqual(len(self.status()["log"]), 1)
        self.assertEqual(json.loads((self.d / "tasks.json").read_text())[0]["title"], "renamed again")

    def test_retitle_unknown_fails(self):
        self.assertNotEqual(run(self.d, "retitle", "NOPE", "x", check=False).returncode, 0)

    def test_add_keeps_dict_tasks_file_format(self):
        tf = self.d / "t2.json"
        tf.write_text(json.dumps({"tasks": [["X", "ex", "m"]]}))
        run(self.d, "init", "--force", "--tasks", str(tf))
        run(self.d, "--tasks", str(tf), "add", "Y", "why")
        data = json.loads(tf.read_text())
        self.assertEqual([t["id"] for t in data["tasks"]], ["X", "Y"])

    def test_add_without_any_tasks_file(self):
        with tempfile.TemporaryDirectory() as e:
            run(e, "add", "Z", "zed")
            st = json.loads((pathlib.Path(e) / "status.json").read_text())
            self.assertEqual([t["id"] for t in st["tasks"]], ["Z"])
            self.assertFalse((pathlib.Path(e) / "tasks.json").exists())

    def test_bad_wave_in_tasks_file(self):
        (self.d / "tasks.json").write_text(json.dumps([{"id": "A", "wave": [1]}]))
        self.assertNotEqual(run(self.d, "init", "--force", check=False).returncode, 0)

    def test_concurrent_add_and_set(self):
        ids = ["T%d" % i for i in range(10)]
        procs = [subprocess.Popen([sys.executable, str(TRACK), "--dir", str(self.d), "add", i, "t" + i],
                                  stderr=subprocess.DEVNULL) for i in ids]
        procs += [subprocess.Popen([sys.executable, str(TRACK), "--dir", str(self.d), "set", x, "done", "n" + x],
                                   stderr=subprocess.DEVNULL) for x in ("A", "B") for _ in range(5)]
        procs += [subprocess.Popen([sys.executable, str(TRACK), "--dir", str(self.d), "retitle", "A", "ra"],
                                   stderr=subprocess.DEVNULL) for _ in range(3)]
        self.assertTrue(all(p.wait() == 0 for p in procs))
        st = self.status()
        got = {t["id"]: t for t in st["tasks"]}
        self.assertEqual(set(got), {"A", "B", *ids})
        self.assertEqual((got["A"]["state"], got["A"]["title"], got["B"]["state"]), ("done", "ra", "done"))
        self.assertEqual(len(st["log"]), 10)
        self.assertEqual(len(json.loads((self.d / "tasks.json").read_text())), 12)
        self.assertFalse([p for p in self.d.iterdir() if p.name.endswith(".tmp") or p.name == ".status.lock"])


class GanttExportTests(Base):
    def events(self, tid, g=None):
        f = (g or self.d) / "events" / (tid + ".jsonl")
        return [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []

    def test_plan_phases_agents_and_events(self):
        run(self.d, "add", "A", "a", "--wave", "1")
        run(self.d, "add", "C", "c", "--wave", "2")
        run(self.d, "set", "A", "running", "go")
        run(self.d, "set", "A", "done", "ok")
        run(self.d, "set", "C", "running")
        run(self.d, "gantt-export")
        plan = json.loads((self.d / "plan.json").read_text())
        self.assertEqual([(p["id"], p["status"]) for p in plan["phases"]],
                         [("w1", "done"), ("w2", "active"), ("build", "pending")])
        self.assertIn("endedAt", plan["phases"][0])
        self.assertIn("startedAt", plan)
        ag = {a["id"]: a for a in plan["agents"]}
        self.assertEqual((ag["A"]["phase"], ag["A"]["wave"], ag["A"]["model"]), ("w1", 1, "opus"))
        self.assertEqual(ag["B"]["phase"], "build")
        self.assertNotIn("model", ag["B"])
        self.assertEqual([(e["state"], e.get("pct")) for e in self.events("A")], [("start", 0), ("done", 100)])
        self.assertEqual(self.events("A")[1]["msg"], "ok")
        self.assertEqual([e["state"] for e in self.events("C")], ["start"])

    def test_idempotent_and_incremental(self):
        run(self.d, "set", "A", "running")
        run(self.d, "gantt-export")
        run(self.d, "gantt-export")
        self.assertEqual(len(self.events("A")), 1)
        run(self.d, "set", "A", "running", "again")
        run(self.d, "set", "A", "failed", "boom")
        run(self.d, "gantt-export")
        self.assertEqual([e["state"] for e in self.events("A")], ["start", "progress", "failed"])

    def test_synthesizes_start_for_straight_to_done(self):
        run(self.d, "set", "B", "done", "quick")
        run(self.d, "gantt-export")
        ev = self.events("B")
        self.assertEqual([e["state"] for e in ev], ["start", "done"])
        self.assertLess(ev[0]["t"], ev[1]["t"])

    def test_keeps_user_plan_fields_and_separate_dir(self):
        g = self.d / "gantt"
        g.mkdir()
        (g / "plan.json").write_text(json.dumps({"project": "Mine", "targets": [["core", "Core"]]}))
        run(self.d, "set", "A", "running")
        run(self.d, "gantt-export", "--gantt-dir", str(g))
        plan = json.loads((g / "plan.json").read_text())
        self.assertEqual((plan["project"], plan["targets"]), ("Mine", [["core", "Core"]]))
        self.assertEqual(len(self.events("A", g)), 1)
        self.assertFalse((self.d / "events").exists())

    def test_reinit_resets_cursor(self):
        run(self.d, "set", "A", "running")
        run(self.d, "set", "A", "done")
        run(self.d, "gantt-export")
        time.sleep(0.01)
        run(self.d, "init", "--force")
        run(self.d, "set", "B", "running")
        run(self.d, "gantt-export")
        self.assertEqual([e["state"] for e in self.events("B")], ["start"])
        self.assertEqual(len(self.events("A")), 2)

    def test_unsafe_id_stays_in_events_dir(self):
        run(self.d, "add", "../evil", "x")
        run(self.d, "set", "../evil", "running")
        run(self.d, "gantt-export")
        self.assertFalse((self.d / "evil.jsonl").exists())
        files = [p.name for p in (self.d / "events").iterdir()]
        self.assertEqual(files, ["_.._evil.jsonl"])
        self.assertEqual(json.loads((self.d / "events" / files[0]).read_text())["agent"], "../evil")

    def test_missing_status_is_noop(self):
        with tempfile.TemporaryDirectory() as e:
            run(e, "gantt-export")
            self.assertFalse((pathlib.Path(e) / "plan.json").exists())

    def test_watch_mode_picks_up_new_entries(self):
        p = subprocess.Popen([sys.executable, str(TRACK), "--dir", str(self.d), "gantt-export", "--watch", "0.1"])
        try:
            run(self.d, "set", "A", "running")
            deadline = time.time() + 10
            while not self.events("A") and time.time() < deadline:
                time.sleep(0.05)
            self.assertEqual([e["state"] for e in self.events("A")], ["start"])
        finally:
            p.terminate()
            p.wait()


class TokensCliTests(Base):
    def test_writes_gantt_token_format(self):
        run(self.d, "tokens", "A", "--in", "100", "--out", "50", "--cache-read", "1000", "--cache-write", "20", "--turns", "3")
        doc = json.loads((self.d / "tokens" / "A.json").read_text())
        self.assertEqual(doc, {"agent": "A", "input": 120, "cacheWrite": 20, "cacheRead": 1000,
                               "output": 50, "turns": 3, "model": "opus"})
        run(self.d, "tokens", "A", "--in", "1", "--out", "2", "--model", "haiku-4-5")
        doc = json.loads((self.d / "tokens" / "A.json").read_text())
        self.assertEqual((doc["input"], doc["model"]), (1, "haiku-4-5"))
        self.assertEqual(self.task("A")["state"], "pending")

    def test_rejects_bad_input(self):
        self.assertNotEqual(run(self.d, "tokens", "NOPE", "--in", "1", "--out", "1", check=False).returncode, 0)
        self.assertNotEqual(run(self.d, "tokens", "A", "--in", "-1", "--out", "1", check=False).returncode, 0)
        self.assertNotEqual(run(self.d, "tokens", "A", "--in", "1", check=False).returncode, 0)


class PricingTests(unittest.TestCase):
    def test_tiers(self):
        cases = {
            "claude-sonnet-5-5": ("sonnet", 5, 5), "sonnet": ("sonnet", 5, 5), "claude-sonnet-5": ("sonnet", 5, 0),
            "opus": ("opus", 5, 5), "claude-opus-5": ("opus", 5, 0), "claude-opus-4-6[1m]": ("opus", 4, 6),
            "us.anthropic.claude-opus-4-7-v1:0": ("opus", 4, 7), "claude-opus-4-8@20260101": ("opus", 4, 8),
            "fable": ("fable", 5, 2), "claude-fable-5-1": ("fable", 5, 1), "fable-5": ("fable", 5, 0),
            "mythos-5-2": ("mythos", 5, 2), "haiku": ("haiku", 5, 5), "claude-haiku-4-5-20251001": ("haiku", 4, 5),
            "claude-3-5-sonnet-20241022": ("sonnet", 3, 5), "sonnet-6": ("sonnet", 5, 5), "fable-5-3": ("fable", 5, 2),
            "claude-opus-4-1-20250805": ("opus", 4, 1), "claude-opus-4": ("opus", 4, 0), "claude-3-opus": ("opus", 3, 0),
            "claude-sonnet-4-5": ("sonnet", 4, 5), "claude-3-7-sonnet": ("sonnet", 3, 7),
            "claude-3-5-haiku": ("haiku", 3, 5), "claude-3-haiku-20240307": ("haiku", 3, 0),
            "claude-opus-9": ("opus", 5, 5), "claude-opus-4-9": ("opus", 5, 5), "claude-opus-4-5": ("opus", 4, 5),
            "Claude-Sonnet-4-6": ("sonnet", 4, 6),
        }
        for m, want in cases.items():
            self.assertEqual(track.resolve_tier(m), want, m)
        for m in ("", None, "gpt-5", "orchestrator", "any", 42):
            self.assertIsNone(track.resolve_tier(m), m)

    def test_legacy_prices_and_unverified_fallback(self):
        doc = {"input": 1_000_000, "output": 1_000_000}
        self.assertEqual(track.PRICES[track.resolve_tier("claude-opus-4-1")], (15, 1.50, 75))
        self.assertAlmostEqual(track.cost_usd(doc, "claude-opus-4-1"), 90)
        self.assertAlmostEqual(track.cost_usd(doc, "claude-3-haiku"), 1.5)
        self.assertAlmostEqual(track.cost_usd(doc, "claude-opus-9"), track.cost_usd(doc, "opus-5-5"))
        self.assertTrue(track.price_unverified("claude-opus-9"))
        for m in ("claude-opus-4-1", "opus", "claude-sonnet-5-5", "gpt-5", ""):
            self.assertFalse(track.price_unverified(m), m)
        with tempfile.TemporaryDirectory() as t:
            (pathlib.Path(t) / "A.json").write_text(json.dumps({"input": 1_000_000, "model": "claude-opus-9"}))
            (pathlib.Path(t) / "B.json").write_text(json.dumps({"input": 1_000_000, "model": "claude-opus-4-1"}))
            r = track.collect_tokens(t)
        self.assertEqual((r["tasks"]["A"]["tier"], r["tasks"]["A"]["priceUnverified"]), ("opus-5-5", True))
        self.assertFalse(r["tasks"]["B"]["priceUnverified"])
        self.assertEqual(r["total"]["unverified"], 1)

    def test_context_window(self):
        for m in ("sonnet", "claude-sonnet-5-5", "claude-opus-4-6", "sonnet-4-6", "fable-5", "haiku-5-5", "mythos"):
            self.assertEqual(track.context_window(m), 1_000_000, m)
        for m in ("claude-haiku-4-5", "claude-sonnet-4-5", "claude-opus-4-1", "claude-3-5-sonnet", "unknown"):
            self.assertEqual(track.context_window(m), 200_000, m)

    def test_cost(self):
        doc = {"input": 1_500_000, "cacheWrite": 500_000, "cacheRead": 1_000_000, "output": 100_000}
        with mock.patch.dict(os.environ, {"TRACKER_CACHE_TTL": ""}):
            self.assertAlmostEqual(track.cost_usd(doc, "sonnet"), 2 + 500_000 * 2 * 2 / 1e6 + 0.1 + 1.0)
            self.assertAlmostEqual(track.cost_usd(doc, "claude-opus-4-6"), 5 + 5 + 0.5 + 2.5)
        with mock.patch.dict(os.environ, {"TRACKER_CACHE_TTL": "5m"}):
            self.assertAlmostEqual(track.cost_usd(doc, "sonnet"), 2 + 1.25 + 0.1 + 1.0)
        self.assertAlmostEqual(track.cost_usd({"output": 1_000_000}, "haiku-5-5"), 0.5)
        self.assertAlmostEqual(track.cost_usd({"input": 1_000_000}, "fable-5-2"), 8)
        self.assertIsNone(track.cost_usd(doc, "mystery"))
        # cacheWrite larger than input never goes negative
        self.assertAlmostEqual(track.cost_usd({"input": 0, "cacheWrite": 1_000_000}, "sonnet"), 4)

    def test_collect_tokens_skips_malformed(self):
        with tempfile.TemporaryDirectory() as t:
            t = pathlib.Path(t)
            (t / "A.json").write_text(json.dumps({"agent": "A", "input": 1_000_000, "cacheWrite": 0, "cacheRead": 0,
                                                  "output": 0, "turns": 2, "model": "sonnet", "contextUsed": 250_000}))
            (t / "B.json").write_text(json.dumps({"input": "lots", "output": -5, "cacheRead": True}))
            (t / "C.json").write_text("{not json")
            (t / "D.json").write_text("[1, 2]")
            (t / "E.json").write_text(json.dumps({"agent": "E", "input": 10, "model": "gpt"}))
            (t / "notes.txt").write_text("x")
            r = track.collect_tokens(t, {"B": "haiku-4-5"})
        self.assertEqual(set(r["tasks"]), {"A", "B", "E"})
        self.assertEqual(r["tasks"]["A"]["contextPct"], 25.0)
        self.assertAlmostEqual(r["tasks"]["A"]["cost"], 2.0)
        self.assertEqual((r["tasks"]["B"]["input"], r["tasks"]["B"]["output"], r["tasks"]["B"]["cost"]), (0, 0, 0.0))
        self.assertEqual(r["tasks"]["B"]["tier"], "haiku-4-5")
        self.assertIsNone(r["tasks"]["E"]["cost"])
        self.assertEqual((r["total"]["input"], r["total"]["unpriced"]), (1_000_010, 1))
        self.assertAlmostEqual(r["total"]["cost"], 2.0)
        self.assertEqual(track.collect_tokens(pathlib.Path("/nonexistent/dir"))["tasks"], {})


class ServeTests(Base):
    def test_tokens_endpoint(self):
        spec = importlib.util.spec_from_file_location("serve_mod", ROOT / "serve.py")
        serve = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(serve)
        serve.Handler.log_message = lambda *a: None
        import http.server
        run(self.d, "tokens", "A", "--in", "1000000", "--out", "0")
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), serve.make_handler(self.d, self.d / "tokens"))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        with urllib.request.urlopen("http://127.0.0.1:%d/tokens.json?1" % srv.server_port) as r:
            data = json.loads(r.read())
        self.assertAlmostEqual(data["tasks"]["A"]["cost"], 4.0)  # task model "opus" = current gen (opus-5-5)
        with urllib.request.urlopen("http://127.0.0.1:%d/status.json" % srv.server_port) as r:
            self.assertEqual(json.loads(r.read())["tasks"][0]["id"], "A")


if __name__ == "__main__":
    unittest.main()
