"""Host-side read-only liveness/readiness observer; never restarts containers."""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path


def fetch(base, path):
    try:
        with urllib.request.urlopen(base + path, timeout=4) as response:
            return json.load(response)
    except urllib.error.HTTPError as response:
        return json.load(response)


def observe(state, live, ready, now):
    events = []
    incidents = state.get("incidents", {})
    health = []
    if not live.get("ok"):
        health.append(("process", "liveness", True))
    for account in ready.get("accounts", []):
        if not account.get("enabled", True) or account.get("ready"):
            continue
        status = account.get("status", "unavailable")
        phase = account.get("recovery_phase", status)
        terminal = status in ("auth_required", "manual_intervention")
        stranded = (
            not terminal
            and phase not in ("starting",)
            and (not account.get("runtime_monitor_recent", False)
                 or (status == "recovering" and account.get("phase_age_seconds", 0) > 60
                     and account.get("retry_in_seconds") is None
                     and account.get("attempt_remaining_seconds") is None))
        )
        health.append((account["account_id"], phase, terminal or stranded))
    if not ready.get("ok") and not health:
        health.append(("service", "readiness", False))
    current = {}
    for key, reason, urgent in health:
        incident = incidents.get(key, {"since": now, "level": 0})
        age = now - incident["since"]
        level = 2 if age >= 600 else 1 if age >= 180 or urgent else 0
        if level > incident["level"]:
            events.append({"account": key, "event": "escalated" if level == 2 else "unavailable",
                           "phase": reason, "duration_seconds": round(age)})
            incident["level"] = level
        incident["phase"] = reason
        current[key] = incident
    for key, previous in incidents.items():
        if key not in current and previous["level"]:
            events.append({"account": key, "event": "recovered",
                           "duration_seconds": round(now - previous["since"])})
    return {"sample_at": now, "incidents": current, "liveness": bool(live.get("ok")),
            "readiness": bool(ready.get("ok")), "accounts": ready.get("accounts", [])}, events


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--url", default="http://127.0.0.1:5000")
    parser.add_argument("--history", type=Path)
    parser.add_argument("--report", action="store_true")
    parser.add_argument("--max-age", type=int, default=75)
    parser.add_argument("--check-heartbeat", action="store_true")
    args = parser.parse_args()
    try:
        previous = json.loads(args.state.read_text())
    except (FileNotFoundError, ValueError):
        previous = {}
    now = time.time()
    if args.report:
        if not args.history or not args.history.exists():
            print(json.dumps({"observation_complete": False, "reason": "no_samples"}))
            return 1
        samples = [json.loads(line) for line in args.history.read_text().splitlines() if line]
        if not samples:
            return 1
        interval = samples[-1]["sample_at"] - samples[0]["sample_at"]
        gaps = [b["sample_at"] - a["sample_at"] for a, b in zip(samples, samples[1:])]
        report = {"observation_complete": interval >= 86400 and max(gaps, default=0) <= 75,
                  "sample_count": len(samples), "observed_seconds": round(interval),
                  "max_sample_gap_seconds": round(max(gaps, default=0), 2),
                  "unready_samples": sum(not s["readiness"] for s in samples),
                  "unlive_samples": sum(not s["liveness"] for s in samples),
                  "last_ready": samples[-1]["readiness"],
                  "events": [e for s in samples for e in s["events"]]}
        print(json.dumps(report, ensure_ascii=False))
        return 0
    if args.check_heartbeat:
        age = now - previous.get("sample_at", 0)
        if age > args.max_age:
            print(json.dumps({"event": "watchdog_heartbeat_missing", "age_seconds": round(age)}))
            return 1
        return 0
    try:
        live = fetch(args.url, "/livez")
    except (OSError, ValueError):
        live = {}
    try:
        ready = fetch(args.url, "/readyz")
    except (OSError, ValueError):
        ready = {}
    state, events = observe(previous, live, ready, now)
    tmp = args.state.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False))
    os.chmod(tmp, 0o600)
    tmp.replace(args.state)
    if args.history:
        # Keep only diagnostic fields, never phone numbers, secrets or chat names.
        history = {"sample_at": state["sample_at"], "readiness": state["readiness"],
                   "liveness": state["liveness"], "events": events,
                   "accounts": [{k: a.get(k) for k in
                                 ("account_id", "status", "recovery_phase", "ready",
                                  "last_successful_rpc_at", "download_workers_alive",
                                  "upload_workers_alive")} for a in state["accounts"]]}
        with args.history.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(history, ensure_ascii=False) + "\n")
    for event in events:
        print(json.dumps(event, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
