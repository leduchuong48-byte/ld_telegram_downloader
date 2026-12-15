import unittest
from scripts.runtime_watchdog import observe


class WatchdogTest(unittest.TestCase):
    def test_sample_alert_escalation_and_recovery(self):
        live = {"ok": True}
        failing = {"ok": False, "accounts": [
            {"account_id": "A", "status": "recovering", "recovery_phase": "backoff",
             "runtime_monitor_recent": True},
            {"account_id": "B", "ready": True},
        ]}
        state, events = observe({}, live, failing, 1000)
        self.assertEqual(events, [])
        state, events = observe(state, live, failing, 1180)
        self.assertEqual(events[0]["event"], "unavailable")
        state, events = observe(state, live, failing, 1600)
        self.assertEqual(events[0]["event"], "escalated")
        state, events = observe(state, live, {"ok": True}, 1630)
        self.assertEqual(events[0]["event"], "recovered")
        self.assertEqual(state["incidents"], {})

    def test_missing_supervisor_and_authorization_alert_immediately(self):
        ready = {"ok": False, "accounts": [
            {"account_id": "A", "status": "recovering", "runtime_monitor_recent": False},
            {"account_id": "B", "status": "auth_required"},
            {"account_id": "C", "enabled": False, "status": "disabled"},
        ]}
        _, events = observe({}, {"ok": True}, ready, 1000)
        self.assertEqual({e["account"] for e in events}, {"A", "B"})
