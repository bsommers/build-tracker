#!/usr/bin/env python3
"""Recommend the next build-job slots from measured host capacity.

Stdlib only. Reads a hosts snapshot and optional preferences, then prints a
deterministic recommendation. Larger thread counts receive more work. CPU
percent and memory percent decide spare capacity. Job counts apply a mild
penalty so idle sessions do not look like a full machine. A workstation whose
memory is already high is held so heavy work stays off that machine.

  balance.py recommend --hosts FILE [--prefs FILE] [--assign N] [--write FILE]
  balance.py check [--prefs FILE]
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Any

SCHEMA = "fleet-balance-prefs/v1"
DEFAULT_PREFS = {
    "schema": SCHEMA,
    "cpuHoldPct": 85.0,
    "memHoldPct": 90.0,
    "memSoftPct": 70.0,
    "workstationMemGuardPct": 75.0,
    "jobPenaltyPerOversubscribe": 0.1,
    "jobPenaltyCap": 0.35,
    "steadyFeed": True,
    "preferLargerHosts": True,
}
PREF_KEYS = tuple(DEFAULT_PREFS)


class BalanceError(ValueError):
    """Invalid hosts snapshot or preferences."""


def _num(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise BalanceError(f"{name} must be a number")
    if not math.isfinite(value):
        raise BalanceError(f"{name} must be finite")
    return float(value)


def _pct(value: Any, name: str) -> float | None:
    if value is None:
        return None
    number = _num(value, name)
    if number < 0 or number > 100:
        raise BalanceError(f"{name} must be between 0 and 100")
    return number


def load_prefs(path: Path | None) -> dict[str, Any]:
    prefs = dict(DEFAULT_PREFS)
    if path is None:
        return prefs
    try:
        raw = json.loads(path.read_text())
    except FileNotFoundError as exc:
        raise BalanceError(f"preferences file not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise BalanceError(f"preferences file is not JSON: {path}") from exc
    if not isinstance(raw, dict):
        raise BalanceError("preferences must be a JSON object")
    unknown = sorted(set(raw) - set(PREF_KEYS))
    if unknown:
        raise BalanceError("unknown preference: " + unknown[0])
    prefs.update(raw)
    prefs["schema"] = SCHEMA
    for key in (
        "cpuHoldPct",
        "memHoldPct",
        "memSoftPct",
        "workstationMemGuardPct",
        "jobPenaltyPerOversubscribe",
        "jobPenaltyCap",
    ):
        prefs[key] = _num(prefs[key], key)
    for key in ("cpuHoldPct", "memHoldPct", "memSoftPct", "workstationMemGuardPct"):
        if prefs[key] < 0 or prefs[key] > 100:
            raise BalanceError(f"{key} must be between 0 and 100")
    if prefs["memSoftPct"] >= prefs["memHoldPct"]:
        raise BalanceError("memSoftPct must be < memHoldPct")
    if prefs["workstationMemGuardPct"] > prefs["memHoldPct"]:
        raise BalanceError("workstationMemGuardPct must be <= memHoldPct")
    if prefs["jobPenaltyPerOversubscribe"] < 0 or prefs["jobPenaltyCap"] < 0:
        raise BalanceError("job penalty values must be >= 0")
    if prefs["jobPenaltyCap"] > 1:
        raise BalanceError("jobPenaltyCap must be <= 1")
    for key in ("steadyFeed", "preferLargerHosts"):
        if not isinstance(prefs[key], bool):
            raise BalanceError(f"{key} must be true or false")
    return prefs


def load_hosts(path: Path) -> list[dict[str, Any]]:
    try:
        raw = json.loads(path.read_text())
    except FileNotFoundError as exc:
        raise BalanceError(f"hosts file not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise BalanceError(f"hosts file is not JSON: {path}") from exc
    items = raw["hosts"] if isinstance(raw, dict) and "hosts" in raw else raw
    if not isinstance(items, list) or not items:
        raise BalanceError("hosts must be a non-empty list")
    seen: set[str] = set()
    hosts = []
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise BalanceError(f"host {index} must be an object")
        host_id = item.get("id")
        if not isinstance(host_id, str) or not host_id.strip():
            raise BalanceError(f"host {index} needs a non-empty id")
        host_id = host_id.strip()
        if host_id in seen:
            raise BalanceError(f"duplicate host id: {host_id}")
        seen.add(host_id)
        hosts.append(item | {"id": host_id})
    return hosts


def _threads(host: dict[str, Any]) -> int | None:
    for key in ("threads", "cpuCount"):
        if key in host and host[key] is not None:
            value = host[key]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or int(value) != value:
                raise BalanceError(f"{host['id']}.{key} must be a positive integer")
            count = int(value)
            if count < 1:
                raise BalanceError(f"{host['id']}.{key} must be a positive integer")
            return count
    return None


def _cores(host: dict[str, Any], threads: int | None) -> int | None:
    if "cores" not in host or host["cores"] is None:
        return threads
    value = host["cores"]
    if isinstance(value, bool) or not isinstance(value, (int, float)) or int(value) != value or int(value) < 1:
        raise BalanceError(f"{host['id']}.cores must be a positive integer")
    return int(value)


def _jobs(host: dict[str, Any]) -> int:
    jobs = host.get("jobs", 0)
    if isinstance(jobs, dict):
        jobs = jobs.get("total", 0)
    if jobs is None:
        return 0
    if isinstance(jobs, bool) or not isinstance(jobs, (int, float)) or int(jobs) != jobs or jobs < 0:
        raise BalanceError(f"{host['id']}.jobs must be a non-negative integer")
    return int(jobs)


def _mem_factor(mem_pct: float | None, prefs: dict[str, Any]) -> float:
    if mem_pct is None:
        return 1.0
    if mem_pct <= prefs["memSoftPct"]:
        return 1.0
    if mem_pct >= prefs["memHoldPct"]:
        return 0.0
    span = prefs["memHoldPct"] - prefs["memSoftPct"]
    return (prefs["memHoldPct"] - mem_pct) / span


def score_host(host: dict[str, Any], prefs: dict[str, Any]) -> dict[str, Any]:
    threads = _threads(host)
    cores = _cores(host, threads)
    cpu_pct = _pct(host.get("cpuPct"), f"{host['id']}.cpuPct")
    mem_pct = _pct(host.get("memPct"), f"{host['id']}.memPct")
    jobs = _jobs(host)
    reachable = host.get("reachable", True)
    if not isinstance(reachable, bool):
        raise BalanceError(f"{host['id']}.reachable must be true or false")
    role = host.get("role") or ""
    if role is not None and not isinstance(role, str):
        raise BalanceError(f"{host['id']}.role must be a string")

    reasons: list[str] = []
    if not reachable:
        reasons.append("unreachable")
    if threads is None:
        reasons.append("capacity-unknown")
    if cpu_pct is None:
        reasons.append("cpu-unknown")
    if cpu_pct is not None and cpu_pct >= prefs["cpuHoldPct"]:
        reasons.append("cpu-high")
    if mem_pct is not None and mem_pct >= prefs["memHoldPct"]:
        reasons.append("mem-high")
    if (
        role == "workstation"
        and mem_pct is not None
        and mem_pct >= prefs["workstationMemGuardPct"]
    ):
        reasons.append("workstation-memory")

    headroom = 0.0
    spare = 0.0
    job_penalty = 0.0
    if threads is not None and cpu_pct is not None:
        headroom = threads * max(0.0, 1.0 - cpu_pct / 100.0)
        pressure = jobs / threads
        job_penalty = min(
            prefs["jobPenaltyCap"],
            max(0.0, pressure - 1.0) * prefs["jobPenaltyPerOversubscribe"],
        )
        spare = headroom * _mem_factor(mem_pct, prefs) * (1.0 - job_penalty)

    held = bool(reasons)
    if held:
        recommend = 0
    elif prefs["steadyFeed"]:
        recommend = max(1, math.floor(spare))
    else:
        recommend = math.floor(spare)

    return {
        "id": host["id"],
        "role": role,
        "reachable": reachable,
        "cores": cores,
        "threads": threads,
        "cpuPct": cpu_pct,
        "memPct": mem_pct,
        "jobs": jobs,
        "headroom": round(headroom, 2),
        "jobPenalty": round(job_penalty, 4),
        "spare": round(spare, 2),
        "recommendSlots": recommend,
        "hold": held,
        "holdReasons": reasons,
    }


def recommend(hosts: list[dict[str, Any]], prefs: dict[str, Any], assign: int | None = None) -> dict[str, Any]:
    scored = [score_host(host, prefs) for host in hosts]
    ranked = sorted(
        scored,
        key=lambda row: (
            -row["recommendSlots"],
            -row["spare"],
            -(row["threads"] or 0) if prefs["preferLargerHosts"] else 0,
            row["id"],
        ),
    )
    assignments: list[dict[str, str]] = []
    remaining = {row["id"]: row["recommendSlots"] for row in scored}
    if assign is not None:
        if assign < 0:
            raise BalanceError("--assign must be >= 0")
        for index in range(assign):
            open_hosts = [row for row in ranked if remaining[row["id"]] > 0]
            if not open_hosts:
                break
            chosen = max(
                open_hosts,
                key=lambda row: (
                    remaining[row["id"]],
                    row["spare"],
                    (row["threads"] or 0) if prefs["preferLargerHosts"] else 0,
                    tuple(-ord(ch) for ch in row["id"]),
                ),
            )
            remaining[chosen["id"]] -= 1
            assignments.append({"job": f"j{index + 1}", "hostId": chosen["id"]})
    open_slots = sum(row["recommendSlots"] for row in scored)
    return {
        "schema": "fleet-balance/v1",
        "prefs": prefs,
        "hosts": ranked,
        "openSlots": open_slots,
        "heldHosts": [row["id"] for row in ranked if row["hold"]],
        "nextHost": next((row["id"] for row in ranked if row["recommendSlots"] > 0), None),
        "assignments": assignments,
        "unassigned": 0 if assign is None else assign - len(assignments),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command")
    rec = sub.add_parser("recommend", help="score hosts and recommend the next slots")
    rec.add_argument("--hosts", required=True, help="hosts JSON file, or an object with a hosts list")
    rec.add_argument("--prefs", help="preferences JSON file; defaults are used when omitted")
    rec.add_argument("--assign", type=int, help="also assign this many new jobs")
    rec.add_argument("--write", help="write the recommendation JSON to this file")
    chk = sub.add_parser("check", help="validate preferences and exit")
    chk.add_argument("--prefs", help="preferences JSON file; defaults are used when omitted")
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help(sys.stderr)
        return 2
    try:
        prefs = load_prefs(Path(args.prefs) if args.prefs else None)
        if args.command == "check":
            print(json.dumps({"ok": True, "prefs": prefs}, indent=2, sort_keys=True))
            return 0
        result = recommend(load_hosts(Path(args.hosts)), prefs, args.assign)
        text = json.dumps(result, indent=2, sort_keys=True)
        if args.write:
            Path(args.write).write_text(text + "\n")
        print(text)
        return 0
    except BalanceError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
