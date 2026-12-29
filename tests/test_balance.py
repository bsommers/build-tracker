import json, pathlib, subprocess, sys, tempfile, unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
BALANCE = ROOT / "balance.py"
PREFS = ROOT / "balance.prefs.example.json"

HOSTS = {
    "hosts": [
        {"id": "small", "role": "workstation", "reachable": True, "cores": 12, "threads": 12, "cpuPct": 20, "memPct": 77, "jobs": {"total": 14}},
        {"id": "large", "role": "builder", "reachable": True, "cores": 16, "threads": 32, "cpuPct": 5, "memPct": 40, "jobs": {"total": 80}},
        {"id": "mid", "role": "lab", "reachable": True, "cores": 24, "threads": 24, "cpuPct": 6, "memPct": 13, "jobs": {"total": 4}},
    ]
}


def run(*args, check=False):
    result = subprocess.run([sys.executable, str(BALANCE), *args], capture_output=True, text=True)
    if check and result.returncode != 0:
        raise AssertionError(result.stderr)
    return result


class BalanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = pathlib.Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.hosts = self.dir / "hosts.json"
        self.hosts.write_text(json.dumps(HOSTS))

    def recommend(self, *extra):
        result = run("recommend", "--hosts", str(self.hosts), "--prefs", str(PREFS), *extra, check=True)
        return json.loads(result.stdout)

    def test_help_exits_zero(self):
        result = run("--help")
        self.assertEqual(result.returncode, 0)
        self.assertIn("recommend", result.stdout)

    def test_larger_open_hosts_get_more_slots_and_workstation_memory_holds(self):
        data = self.recommend("--assign", "10")
        by_id = {row["id"]: row for row in data["hosts"]}
        self.assertTrue(by_id["small"]["hold"])
        self.assertIn("workstation-memory", by_id["small"]["holdReasons"])
        self.assertEqual(by_id["small"]["recommendSlots"], 0)
        self.assertGreater(by_id["large"]["recommendSlots"], by_id["mid"]["recommendSlots"])
        self.assertEqual(data["nextHost"], "large")
        assigned = [row["hostId"] for row in data["assignments"]]
        self.assertEqual(len(assigned), 10)
        self.assertNotIn("small", assigned)
        self.assertGreater(assigned.count("large"), assigned.count("mid"))
        self.assertEqual(data["unassigned"], 0)

    def test_high_job_count_with_low_cpu_stays_open(self):
        data = self.recommend()
        large = next(row for row in data["hosts"] if row["id"] == "large")
        self.assertFalse(large["hold"])
        self.assertGreater(large["spare"], 0)
        self.assertGreater(large["jobPenalty"], 0)

    def test_cpu_and_memory_holds(self):
        hosts = {"hosts": [
            {"id": "hot", "threads": 8, "cpuPct": 90, "memPct": 20, "jobs": 1},
            {"id": "full", "threads": 8, "cpuPct": 10, "memPct": 95, "jobs": 1},
            {"id": "down", "threads": 8, "cpuPct": 10, "memPct": 20, "jobs": 1, "reachable": False},
        ]}
        path = self.dir / "holds.json"
        path.write_text(json.dumps(hosts))
        data = json.loads(run("recommend", "--hosts", str(path), check=True).stdout)
        reasons = {row["id"]: row["holdReasons"] for row in data["hosts"]}
        self.assertIn("cpu-high", reasons["hot"])
        self.assertIn("mem-high", reasons["full"])
        self.assertIn("unreachable", reasons["down"])
        self.assertEqual(data["openSlots"], 0)
        self.assertIsNone(data["nextHost"])

    def test_missing_cpu_fails_closed(self):
        path = self.dir / "unknown.json"
        path.write_text(json.dumps({"hosts": [{"id": "mystery", "threads": 4, "memPct": 10}]}))
        data = json.loads(run("recommend", "--hosts", str(path), check=True).stdout)
        self.assertEqual(data["hosts"][0]["holdReasons"], ["cpu-unknown"])
        self.assertEqual(data["hosts"][0]["recommendSlots"], 0)

    def test_invalid_hosts_and_prefs_exit_one(self):
        missing = run("recommend", "--hosts", str(self.dir / "nope.json"))
        self.assertEqual(missing.returncode, 1)
        self.assertIn("error:", missing.stderr)
        self.assertNotIn("Traceback", missing.stderr)
        bad = self.dir / "bad.json"
        bad.write_text("{")
        self.assertEqual(run("recommend", "--hosts", str(bad)).returncode, 1)
        prefs = self.dir / "prefs.json"
        prefs.write_text(json.dumps({"memSoftPct": 95, "memHoldPct": 90}))
        result = run("check", "--prefs", str(prefs))
        self.assertEqual(result.returncode, 1)
        self.assertIn("memSoftPct", result.stderr)

    def test_write_and_check(self):
        out = self.dir / "balance.json"
        result = run("recommend", "--hosts", str(self.hosts), "--prefs", str(PREFS), "--write", str(out), check=True)
        self.assertEqual(json.loads(out.read_text())["schema"], "fleet-balance/v1")
        self.assertEqual(json.loads(result.stdout)["nextHost"], "large")
        checked = run("check", "--prefs", str(PREFS), check=True)
        self.assertTrue(json.loads(checked.stdout)["ok"])

    def test_usage_error(self):
        result = run()
        self.assertEqual(result.returncode, 2)


if __name__ == "__main__":
    unittest.main()
