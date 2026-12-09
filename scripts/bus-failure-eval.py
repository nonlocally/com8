#!/usr/bin/env python3
"""Evaluate redacted COM8 failure events and recommend changes; optionally keep one rolling GitHub issue.

Input is the redacted JSONL written by lib/bus_failures.py: local `failures.jsonl` files, a
`com8 bus failures export` dump, or the hub's admin export fetched directly (--hub, token in the
environment). Every event is redacted again on load, so a hand-edited file cannot smuggle a field
into the report.

Metrics over the window (--days): failure counts and daily rates by source/component/reason;
episodes (a failure and its recovery) with MTTR and p50/p90 time-to-recover; the transient vs
persistent split (recovered within --transient-minutes, or not); alerts (episodes that lasted
--alert-minutes or more, or reached --alert-streak) and the false-alarm rate (alerts that
recovered with no intervention, i.e. no connect/register/rehome/use command from the same device
during the episode); flapping (--flap-count or more episodes of one reason on one device within
an hour).

Posting (--post) finds the single open issue labelled `failure-eval`, creating it once if there
is none, and adds one comment per UTC date, editing that date's comment when re-run. Without
--post nothing is sent (dry run): the report goes to stdout (and --summary-file).
"""
import argparse
import datetime as dt
import json
import math
import os
import re
from pathlib import Path
import statistics
import sys
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
from bus_failures import redact  # noqa: E402

LABEL = "failure-eval"
TITLE = "COM8 failure eval (rolling report)"
MARKER = "<!-- com8-failure-eval:%s -->"
INTERVENTION_OPS = frozenset({"connect", "register", "register_service", "rehome", "use"})


# ---------------------------------------------------------------- loading

def load_events(paths=(), hub_events=None):
    events = []
    for path in paths:
        for line in Path(path).read_text().splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                event = redact(json.loads(line))
            except ValueError:
                continue
            if event:
                events.append(event)
    for raw in hub_events or []:
        event = redact(raw)
        if event:
            events.append(event)
    # Drop exact duplicates (the same file given twice, or a client event also uploaded).
    seen, unique = set(), []
    for event in sorted(events, key=lambda e: e["ts"]):
        key = json.dumps(event, sort_keys=True)
        if key not in seen:
            seen.add(key)
            unique.append(event)
    return unique


def fetch_hub(url, token, since, opener=urllib.request.urlopen):
    body = json.dumps({"op": "failure_export", "since": since}).encode()
    req = urllib.request.Request(url.rstrip("/") + "/v1", data=body, method="POST", headers={
        "Content-Type": "application/json", "Authorization": "Bearer " + token, "User-Agent": "com8-failure-eval"})
    with opener(req, timeout=60) as response:
        data = json.loads(response.read())
    if not data.get("ok"):
        raise SystemExit("hub export refused: %s" % data.get("code"))
    return data.get("events", [])


# ---------------------------------------------------------------- metrics

def _pct(values, q):
    if not values:
        return None
    ordered = sorted(values)  # nearest-rank percentile
    return ordered[max(0, min(len(ordered) - 1, math.ceil(q * len(ordered)) - 1))]


def episodes(events, now):
    """Pair failures with recoveries by (source, device, component, reason, since).

    Only episode-tracked events (with a `streak`) and recoveries form episodes. A standalone event, such as one
    refused request at the hub, is counted as a failure but has no duration to recover from.
    """
    opened, closed = {}, []
    for e in events:
        if e["event"] == "failure" and "streak" not in e:
            continue
        key = (e["source"], e.get("device"), e["component"], e["reason"], e.get("since", e["ts"]))
        if e["event"] == "failure":
            ep = opened.setdefault(key, {"source": e["source"], "device": e.get("device"), "component": e["component"],
                                         "reason": e["reason"], "start": e.get("since", e["ts"]), "streak": 0})
            ep["streak"] = max(ep["streak"], e.get("streak", 1))
        else:
            ep = opened.pop(key, None) or {"source": e["source"], "device": e.get("device"),
                                           "component": e["component"], "reason": e["reason"],
                                           "start": e.get("since", e["ts"]), "streak": 0}
            ep["streak"] = max(ep["streak"], e.get("streak", 1))
            ep["end"] = e.get("recovered_at", e["ts"])
            ep["duration"] = e.get("duration_s", ep["end"] - ep["start"])
            closed.append(ep)
    for ep in opened.values():
        ep["end"], ep["duration"] = None, now - ep["start"]
    return closed + list(opened.values())


def evaluate(events, now, days=7.0, transient_minutes=10.0, alert_minutes=5.0, alert_streak=3, flap_count=4):
    start = now - days * 86400
    events = [e for e in events if e["ts"] >= start]
    failures = [e for e in events if e["event"] == "failure"]
    by_reason = {}
    for e in failures:
        key = "%s/%s/%s" % (e["source"], e["component"], e["reason"])
        by_reason[key] = by_reason.get(key, 0) + 1
    eps = episodes(events, now)
    interventions = [e for e in events if e["component"] == "cli" and e.get("op") in INTERVENTION_OPS]

    per_reason = {}
    for ep in eps:
        r = per_reason.setdefault(ep["reason"], {"episodes": 0, "recovered": 0, "open": 0, "transient": 0,
                                                 "persistent": 0, "alerts": 0, "false_alarms": 0, "durations": []})
        r["episodes"] += 1
        recovered = ep["end"] is not None
        r["recovered" if recovered else "open"] += 1
        if recovered:
            r["durations"].append(ep["duration"])
        if recovered and ep["duration"] <= transient_minutes * 60:
            r["transient"] += 1
        else:
            r["persistent"] += 1
        if ep["duration"] >= alert_minutes * 60 or ep["streak"] >= alert_streak:
            r["alerts"] += 1
            touched = any(i.get("device") == ep["device"] and ep["start"] <= i["ts"] <= (ep["end"] or now)
                          for i in interventions)
            if recovered and not touched:
                r["false_alarms"] += 1

    flapping = []
    groups = {}
    for ep in eps:
        groups.setdefault((ep["device"], ep["component"], ep["reason"]), []).append(ep["start"])
    for (device, component, reason), starts in groups.items():
        starts.sort()
        worst = max(sum(1 for t in starts if s <= t < s + 3600) for s in starts)
        if worst >= flap_count:
            flapping.append({"device": device, "component": component, "reason": reason, "episodes_per_hour": worst})

    reasons = {}
    for reason, r in sorted(per_reason.items()):
        d = r.pop("durations")
        r.update(mttr_s=round(statistics.mean(d), 1) if d else None, p50_s=_pct(d, 0.5), p90_s=_pct(d, 0.9),
                 transient_share=round(r["transient"] / r["episodes"], 3),
                 false_alarm_rate=round(r["false_alarms"] / r["alerts"], 3) if r["alerts"] else None)
        reasons[reason] = r
    all_d = [ep["duration"] for ep in eps if ep["end"] is not None]
    alerts = sum(r["alerts"] for r in reasons.values())
    return {
        "window_days": days, "now": now, "events": len(events), "failures": len(failures),
        "failures_by_reason": dict(sorted(by_reason.items(), key=lambda kv: -kv[1])),
        "failure_rate_per_day": {k: round(v / days, 2) for k, v in by_reason.items()},
        "episodes": len(eps), "recovered": len(all_d), "open": len(eps) - len(all_d),
        "mttr_s": round(statistics.mean(all_d), 1) if all_d else None,
        "p50_recover_s": _pct(all_d, 0.5), "p90_recover_s": _pct(all_d, 0.9),
        "transient": sum(r["transient"] for r in reasons.values()),
        "persistent": sum(r["persistent"] for r in reasons.values()),
        "alerts": alerts, "false_alarms": sum(r["false_alarms"] for r in reasons.values()),
        "false_alarm_rate": round(sum(r["false_alarms"] for r in reasons.values()) / alerts, 3) if alerts else None,
        "flapping": flapping, "reasons": reasons,
        "thresholds": {"transient_minutes": transient_minutes, "alert_minutes": alert_minutes,
                       "alert_streak": alert_streak, "flap_count": flap_count},
    }


# ---------------------------------------------------------------- recommendations

def recommend(m):
    out = []
    R = m["reasons"]

    def rr(name):
        return R.get(name, {})
    hu = rr("hub_unreachable")
    if hu.get("episodes", 0) >= 3 and hu.get("transient_share", 0) >= 0.8:
        wait = int(max(60, (hu.get("p90_s") or 60) * 1.5))
        out.append("`hub_unreachable` is mostly transient (%d%% of %d episodes recovered within %g min, p90 %s): "
                   "raise `--failure-threshold` for it and give callers `bus status --no-start --wait %d`."
                   % (round(100 * hu["transient_share"]), hu["episodes"], m["thresholds"]["transient_minutes"],
                      _fmt_s(hu.get("p90_s")), wait))
    cm = rr("credential_missing")
    sd = rr("state_dir_new")
    if cm.get("recovered", 0) >= 2 or sd.get("episodes", 0) >= 2:
        out.append("`credential_missing` after restore is recurring (%d recovered episodes, %d fresh state "
                   "directories): add credential backup/restore and run status with `--wait` after a restore."
                   % (cm.get("recovered", 0), sd.get("episodes", 0)))
    if cm.get("open", 0):
        out.append("%d device(s) still report `credential_missing` with no recovery: re-enrol them "
                   "(a new invitation), since waiting will not help." % cm["open"])
    auth = sum(v for k, v in m["failures_by_reason"].items() if k.endswith("/auth_rejected"))
    if auth / m["window_days"] >= 50:
        out.append("`auth_rejected` at the hub averages %.0f/day: look for stale or revoked clients retrying, "
                   "or scanning; consider rate limits." % (auth / m["window_days"]))
    if rr("hub_rejected").get("episodes", 0):
        out.append("`hub_rejected` seen in %d episode(s): a refused credential is not transient; do not retry, "
                   "re-enrol the device." % rr("hub_rejected")["episodes"])
    hg = rr("heartbeat_gap")
    if hg.get("episodes", 0) and (hg.get("p90_s") or 0) > 600:
        out.append("`heartbeat_gap` p90 is %d min: run the worker supervised (`bus worker install`, systemd "
                   "`Restart=on-failure`) or shorten the watchdog interval." % ((hg["p90_s"] or 0) // 60))
    wn = rr("worker_not_running")
    if wn.get("open", 0) or wn.get("persistent", 0) >= 2:
        out.append("`worker_not_running` persists: install the supervised worker (`bus worker install`).")
    if m["flapping"]:
        names = sorted({f["reason"] for f in m["flapping"]})
        out.append("Flapping on %s: add hysteresis (`--success-threshold 2` or more with `--track`)."
                   % ", ".join("`%s`" % n for n in names))
    if m["false_alarm_rate"] is not None and m["false_alarm_rate"] >= 0.5 and m["alerts"] >= 3:
        out.append("%d%% of %d alerts resolved without intervention: alert later (raise `--failure-threshold`, "
                   "or `--alert-minutes` above the p90 recovery of %s)."
                   % (round(100 * m["false_alarm_rate"]), m["alerts"], _fmt_s(m["p90_recover_s"])))
    dr = rr("delivery_failed")
    if dr.get("episodes", 0) >= 3:
        out.append("`delivery_failed` recurs (%d episodes): check the recipient adapters' sessions." % dr["episodes"])
    if not m["events"]:
        out.append("No failure events in the window. If that is unexpected, check that devices run "
                   "`com8 bus failures upload` and that the export token is configured.")
    return out


def render(m, recs, date, source):
    lines = ["%s" % (MARKER % date), "## Failure eval %s" % date, "",
             "Source: %s. Window: %g days. Events: %d, failures: %d, episodes: %d (%d recovered, %d open)."
             % (source, m["window_days"], m["events"], m["failures"], m["episodes"], m["recovered"], m["open"]), "",
             "| metric | value |", "| --- | --- |",
             "| MTTR | %s |" % _fmt_s(m["mttr_s"]),
             "| time to recover p50 / p90 | %s / %s |" % (_fmt_s(m["p50_recover_s"]), _fmt_s(m["p90_recover_s"])),
             "| transient / persistent (≤ %g min) | %d / %d |" % (m["thresholds"]["transient_minutes"],
                                                                m["transient"], m["persistent"]),
             "| alerts / false alarms | %d / %d (%s) |" % (m["alerts"], m["false_alarms"],
                                                          _fmt_pct(m["false_alarm_rate"])),
             "| flapping series | %d |" % len(m["flapping"]), ""]
    if m["reasons"]:
        lines += ["| reason | episodes | open | transient | MTTR | p90 | alerts | false alarms |",
                  "| --- | --- | --- | --- | --- | --- | --- | --- |"]
        for reason, r in m["reasons"].items():
            lines.append("| `%s` | %d | %d | %s | %s | %s | %d | %s |" % (
                reason, r["episodes"], r["open"], _fmt_pct(r["transient_share"]), _fmt_s(r["mttr_s"]),
                _fmt_s(r["p90_s"]), r["alerts"], _fmt_pct(r["false_alarm_rate"])))
        lines.append("")
    if m["failures_by_reason"]:
        lines += ["Failures per day: " + ", ".join("`%s` %.2f" % (k, m["failure_rate_per_day"][k])
                                                     for k in list(m["failures_by_reason"])[:12]), ""]
    lines += ["### Recommendations", ""] + (["- " + r for r in recs] or ["- None: nothing crossed a rule."])
    return "\n".join(lines) + "\n"


def _fmt_s(v):
    if v is None:
        return "–"
    return "%ds" % v if v < 120 else "%.1f min" % (v / 60)


def _fmt_pct(v):
    return "–" if v is None else "%d%%" % round(100 * v)


# ---------------------------------------------------------------- GitHub (one rolling issue)

class GitHub:
    def __init__(self, repo, token, opener=urllib.request.urlopen, api="https://api.github.com"):
        self.repo, self.token, self.opener, self.api = repo, token, opener, api

    def call(self, method, path, body=None):
        req = urllib.request.Request(self.api + path, method=method,
                                     data=None if body is None else json.dumps(body).encode(),
                                     headers={"Authorization": "Bearer " + self.token,
                                              "Accept": "application/vnd.github+json",
                                              "User-Agent": "com8-failure-eval"})
        with self.opener(req, timeout=60) as response:
            raw = response.read()
        return json.loads(raw) if raw else None


_PRIVATE = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b|\.ts\.net\b|commbus1\.|event1\.|\bBearer\b|\b100\.\d+\.\d+")


def post(gh, report, date):
    """Create the rolling issue once; add one comment per date, editing it on a re-run. Returns what it did."""
    if _PRIVATE.search(report):
        raise SystemExit("refusing to post: the report contains something that looks like an address or credential")
    r = gh.repo
    issues = gh.call("GET", "/repos/%s/issues?state=open&labels=%s&per_page=100" % (r, LABEL)) or []
    issues = [i for i in issues if "pull_request" not in i]
    actions = []
    if issues:
        issue = min(issues, key=lambda i: i["number"])
    else:
        try:
            gh.call("POST", "/repos/%s/labels" % r, {"name": LABEL, "color": "c5def5",
                                                    "description": "Automated COM8 failure eval"})
        except Exception:
            pass  # the label exists already
        issue = gh.call("POST", "/repos/%s/issues" % r, {
            "title": TITLE, "labels": [LABEL],
            "body": "Rolling report from `.github/workflows/failure-eval.yml` (`scripts/bus-failure-eval.py`). "
                    "One comment per day; inputs are redacted failure events (see #87). Close this issue to "
                    "start a new one."})
        actions.append("created issue #%d" % issue["number"])
    marker = MARKER % date
    comments = gh.call("GET", "/repos/%s/issues/%d/comments?per_page=100&sort=created&direction=desc"
                       % (r, issue["number"])) or []
    mine = [c for c in comments if marker in (c.get("body") or "")]
    if mine:
        gh.call("PATCH", "/repos/%s/issues/comments/%d" % (r, mine[0]["id"]), {"body": report})
        actions.append("updated today's comment on #%d" % issue["number"])
    else:
        gh.call("POST", "/repos/%s/issues/%d/comments" % (r, issue["number"]), {"body": report})
        actions.append("commented on #%d" % issue["number"])
    return actions


# ---------------------------------------------------------------- main

def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("events", nargs="*", help="redacted JSONL files (failures.jsonl, bus failures export output)")
    p.add_argument("--hub", help="hub origin to export from; token in $COM8_FAILURE_EXPORT_TOKEN")
    p.add_argument("--days", type=float, default=7.0)
    p.add_argument("--transient-minutes", type=float, default=10.0)
    p.add_argument("--alert-minutes", type=float, default=5.0)
    p.add_argument("--alert-streak", type=int, default=3)
    p.add_argument("--flap-count", type=int, default=4)
    p.add_argument("--now", type=float, help="evaluation time (Unix); default now")
    p.add_argument("--json", action="store_true", help="print metrics and recommendations as JSON")
    p.add_argument("--summary-file", help="also write the Markdown report here (e.g. $GITHUB_STEP_SUMMARY)")
    p.add_argument("--post", action="store_true", help="update the rolling issue (needs GITHUB_TOKEN, GITHUB_REPOSITORY)")
    p.add_argument("--source-label", default=None, help="how the report names its input")
    args = p.parse_args(argv)
    now = args.now if args.now is not None else dt.datetime.now(dt.timezone.utc).timestamp()
    hub_events = None
    if args.hub:
        token = os.environ.get("COM8_FAILURE_EXPORT_TOKEN")
        if not token:
            raise SystemExit("--hub needs COM8_FAILURE_EXPORT_TOKEN in the environment")
        hub_events = fetch_hub(args.hub, token, now - args.days * 86400)
    events = load_events(args.events, hub_events)
    m = evaluate(events, now, args.days, args.transient_minutes, args.alert_minutes, args.alert_streak,
                 args.flap_count)
    recs = recommend(m)
    date = dt.datetime.fromtimestamp(now, dt.timezone.utc).strftime("%Y-%m-%d")
    source = args.source_label or ("hub export" if args.hub else "%d file(s)" % len(args.events))
    report = render(m, recs, date, source)
    if args.summary_file:
        with open(args.summary_file, "a") as stream:
            stream.write(report)
    print(json.dumps({"metrics": m, "recommendations": recs}, indent=2) if args.json else report)
    if args.post:
        repo, token = os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GITHUB_TOKEN")
        if not repo or not token:
            raise SystemExit("--post needs GITHUB_REPOSITORY and GITHUB_TOKEN")
        for action in post(GitHub(repo, token), report, date):
            print("posted: " + action, file=sys.stderr)
    else:
        print("dry run: nothing posted", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
