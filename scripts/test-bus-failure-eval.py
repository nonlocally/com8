#!/usr/bin/env python3
"""scripts/bus-failure-eval.py: metrics, recommendations, redaction on load, and one rolling issue.

Synthetic fixture events (scripts/fixtures/failure-eval/events.jsonl) and an in-memory GitHub; no network.
"""
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("bus_failure_eval", ROOT / "scripts/bus-failure-eval.py")
ev = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ev)

FIXTURE = ROOT / "scripts/fixtures/failure-eval/events.jsonl"
NOW = 1796774400.0  # 2026-12-09T00:00:00Z, the fixture's end


class Metrics(unittest.TestCase):
    def setUp(self):
        self.m = ev.evaluate(ev.load_events([FIXTURE]), NOW)

    def test_counts_and_rates(self):
        self.assertEqual(self.m["failures_by_reason"]["client/worker_poll/hub_unreachable"], 6)
        self.assertEqual(self.m["failures_by_reason"]["hub/hub_auth/auth_rejected"], 4)
        self.assertAlmostEqual(self.m["failure_rate_per_day"]["client/worker_poll/hub_unreachable"], 0.86)

    def test_episodes_mttr_and_percentiles(self):
        hu = self.m["reasons"]["hub_unreachable"]
        self.assertEqual((hu["episodes"], hu["recovered"], hu["open"]), (6, 6, 0))
        self.assertEqual(hu["mttr_s"], round((30 + 45 + 60 + 90 + 120 + 480) / 6, 1))
        self.assertEqual((hu["p50_s"], hu["p90_s"]), (60, 480))
        self.assertEqual(self.m["reasons"]["credential_missing"]["open"], 1)
        self.assertNotIn("auth_rejected", self.m["reasons"])  # standalone hub events are not episodes

    def test_transient_vs_persistent(self):
        self.assertEqual(self.m["reasons"]["hub_unreachable"]["transient_share"], 1.0)
        cm = self.m["reasons"]["credential_missing"]
        self.assertEqual((cm["transient"], cm["persistent"]), (0, 3))  # 16 min > 10 min, and one never recovered

    def test_false_alarms_exclude_interventions_and_open_episodes(self):
        self.assertEqual(self.m["reasons"]["hub_rejected"]["false_alarms"], 0)   # a connect happened during it
        self.assertEqual(self.m["reasons"]["hub_rejected"]["alerts"], 1)
        cm = self.m["reasons"]["credential_missing"]
        self.assertEqual((cm["alerts"], cm["false_alarms"]), (3, 2))             # the open one is not false
        self.assertEqual(self.m["reasons"]["hub_unreachable"]["false_alarms"], 6)

    def test_flapping(self):
        self.assertEqual([(f["reason"], f["episodes_per_hour"]) for f in self.m["flapping"]], [("worker_stale", 5)])

    def test_window(self):
        short = ev.evaluate(ev.load_events([FIXTURE]), NOW, days=1)
        self.assertLess(short["events"], self.m["events"])

    def test_empty_input(self):
        m = ev.evaluate([], NOW)
        self.assertEqual((m["events"], m["mttr_s"], m["false_alarm_rate"]), (0, None, None))
        self.assertTrue(any("No failure events" in r for r in ev.recommend(m)))


class Recommendations(unittest.TestCase):
    def test_rules_fire_on_the_fixture(self):
        recs = "\n".join(ev.recommend(ev.evaluate(ev.load_events([FIXTURE]), NOW)))
        for expected in ("raise `--failure-threshold` for it", "add credential backup/restore",
                         "re-enrol them", "do not retry", "`heartbeat_gap` p90 is 25 min",
                         "Flapping on `worker_stale`", "alerts resolved without intervention"):
            self.assertIn(expected, recs)

    def test_auth_spike_rule(self):
        events = [{"schema": 1, "event": "failure", "ts": NOW - i, "source": "hub", "component": "hub_auth",
                   "reason": "auth_rejected"} for i in range(400)]
        self.assertTrue(any("auth_rejected" in r for r in ev.recommend(ev.evaluate(ev.load_events(hub_events=events), NOW))))


class Loading(unittest.TestCase):
    def test_redacted_again_on_load_and_deduplicated(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "x.jsonl"
            path.write_text("\n".join([
                json.dumps({"event": "failure", "ts": NOW - 5, "source": "client", "component": "status",
                            "reason": "hub_unreachable", "streak": 1, "hub": "laptop-7.tail1234.ts.net",
                            "error": "connect 198.51.100.23 failed", "device": "p_raw_device"}),
                json.dumps({"event": "failure", "ts": NOW - 5, "source": "client", "component": "status",
                            "reason": "laptop-7.tail1234.ts.net"}),
                "not json", ""]))
            events = ev.load_events([path, path])
            self.assertEqual(len(events), 1)
            report = ev.render(ev.evaluate(events, NOW), [], "2026-12-09", "test")
            for bad in ("tail1234", "198.51.100", "p_raw_device", "laptop"):
                self.assertNotIn(bad, json.dumps(events) + report)

    def test_fetch_hub_uses_the_export_operation(self):
        seen = {}

        class Response(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def opener(req, timeout):
            seen["url"], seen["body"], seen["auth"] = req.full_url, json.loads(req.data), req.headers["Authorization"]
            return Response(json.dumps({"ok": True, "events": [{"x": 1}]}).encode())
        self.assertEqual(ev.fetch_hub("https://hub.example/", "t" * 40, 5.0, opener=opener), [{"x": 1}])
        self.assertEqual((seen["url"], seen["body"]), ("https://hub.example/v1", {"op": "failure_export", "since": 5.0}))


class FakeGitHub:
    """Enough of the issues API for post(): issues, labels, comments."""

    def __init__(self, issues=None):
        self.repo, self.issues, self.comments, self.calls, self.next = "o/r", list(issues or []), {}, [], 100

    def call(self, method, path, body=None):
        self.calls.append((method, path.split("?")[0]))
        base = "/repos/o/r"
        if method == "GET" and path.startswith(base + "/issues?"):
            return [i for i in self.issues if i["state"] == "open" and ev.LABEL in i["labels"]]
        if method == "POST" and path == base + "/labels":
            return {}
        if method == "POST" and path == base + "/issues":
            self.next += 1
            issue = {"number": self.next, "state": "open", "labels": body["labels"], "title": body["title"]}
            self.issues.append(issue)
            return issue
        parts = path.split("?")[0].split("/")
        if method == "GET" and parts[-1] == "comments":
            return list(reversed(self.comments.get(int(parts[-2]), [])))
        if method == "POST" and parts[-1] == "comments":
            self.next += 1
            self.comments.setdefault(int(parts[-2]), []).append({"id": self.next, "body": body["body"]})
            return {}
        if method == "PATCH" and parts[-2] == "comments":
            for rows in self.comments.values():
                for c in rows:
                    if c["id"] == int(parts[-1]):
                        c["body"] = body["body"]
            return {}
        raise AssertionError((method, path))


class Rolling(unittest.TestCase):
    def report(self, date, text="r"):
        return (ev.MARKER % date) + "\n" + text

    def test_one_issue_one_comment_per_day(self):
        gh = FakeGitHub()
        self.assertEqual(ev.post(gh, self.report("2026-12-08"), "2026-12-08")[0], "created issue #101")
        ev.post(gh, self.report("2026-12-08", "second run"), "2026-12-08")
        ev.post(gh, self.report("2026-12-09"), "2026-12-09")
        self.assertEqual(len(gh.issues), 1)
        (number,) = gh.comments
        bodies = [c["body"] for c in gh.comments[number]]
        self.assertEqual(len(bodies), 2)
        self.assertTrue(bodies[0].endswith("second run"))
        self.assertEqual(sum(1 for m, p in gh.calls if m == "POST" and p.endswith("/issues")), 1)

    def test_reuses_the_oldest_open_labelled_issue_and_ignores_pull_requests(self):
        gh = FakeGitHub([{"number": 7, "state": "open", "labels": [ev.LABEL]},
                         {"number": 9, "state": "open", "labels": [ev.LABEL]},
                         {"number": 3, "state": "open", "labels": [ev.LABEL], "pull_request": {}}])
        self.assertEqual(ev.post(gh, self.report("2026-12-09"), "2026-12-09"), ["commented on #7"])

    def test_refuses_to_post_anything_that_looks_private(self):
        for bad in ("10.1.2.3", "laptop.tail1234.ts.net", "commbus1.abc", "Bearer abc"):
            with self.assertRaises(SystemExit):
                ev.post(FakeGitHub(), self.report("2026-12-09", bad), "2026-12-09")

    def test_closed_issue_starts_a_new_one(self):
        gh = FakeGitHub([{"number": 7, "state": "closed", "labels": [ev.LABEL]}])
        self.assertTrue(ev.post(gh, self.report("2026-12-09"), "2026-12-09")[0].startswith("created issue"))


class Main(unittest.TestCase):
    def test_dry_run_writes_summary_and_posts_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            summary = Path(tmp) / "summary.md"
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err), \
                    mock.patch.object(ev.urllib.request, "urlopen", side_effect=AssertionError("network")):
                self.assertEqual(ev.main([str(FIXTURE), "--now", str(NOW), "--summary-file", str(summary)]), 0)
            self.assertIn("dry run: nothing posted", err.getvalue())
            self.assertIn("## Failure eval 2026-12-09", summary.read_text())
            self.assertIn("### Recommendations", out.getvalue())

    def test_json_output(self):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            ev.main([str(FIXTURE), "--now", str(NOW), "--json"])
        data = json.loads(out.getvalue())
        self.assertIn("metrics", data)
        self.assertTrue(data["recommendations"])

    def test_post_and_hub_need_their_environment(self):
        with mock.patch.dict(os.environ, {}, clear=True), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                ev.main([str(FIXTURE), "--now", str(NOW), "--post"])
            with self.assertRaises(SystemExit):
                ev.main(["--hub", "https://hub.example", "--now", str(NOW)])


if __name__ == "__main__":
    unittest.main()
