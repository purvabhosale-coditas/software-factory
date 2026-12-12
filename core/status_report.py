"""The factory's own status report: written by the Orchestrator every `status.interval_seconds` (a minute), never by an agent.

Same shape on every run, so reports can be compared:

    # status · team <name> · 14:45
    task:      3 of 7 · cleaning costs
    station:   test
    tests:     14 of 16 passing
    commits:   23 so far
    cost:      $0.84 so far
    stuck on:  nothing

Every number is read from the run itself: tests from the test runner's output (`testcounts`), commits from git,
cost from the recorded token usage (`usage`), station and "stuck on" from board.json and the job locks. When a
number cannot be known (a runner that prints no counts, a model with no price) the report says so; it never guesses.
If the factory stops reporting, status.json's `generated_at` goes stale and the dashboard flags it.

Every report is also appended, as one line, to factory/status-history.jsonl (tokens, cost, tests, commits, station), so the
trend over the run can be read back (`factory history`, the dashboard's trend) and not only the latest snapshot. The file keeps
the newest `status.history_rows` lines.
"""
import json
import os
import re
import time

from . import gitops, testcounts, usage
from .filelock import FileLock

STATION = {"queued": "discovery", "discovery": "discovery", "spec": "spec", "amending": "amending", "implement": "build",
           "rework": "build", "test_execution": "test", "browser_check": "browser", "review": "review", "approval": "approval",
           "merging": "deliver", "opening-pr": "deliver", "merged": "done", "pr-opened": "done",
           "needs-human": "needs human", "needs-answer": "needs answer", "failed": "failed", "cancelled": "cancelled"}
DEFAULTS = {"enabled": True, "interval_seconds": 60, "stall_minutes": 15, "team": "", "history_rows": 1440}


def settings(runtime):
    cfg = dict(DEFAULTS)
    cfg.update(runtime.get("status") or {})
    cfg["enabled"] = str(cfg["enabled"]).strip().lower() not in ("false", "0", "no")
    cfg["interval_seconds"] = max(5, int(cfg["interval_seconds"]))
    cfg["history_rows"] = max(10, int(cfg["history_rows"]))
    cfg["stall_minutes"] = max(1, int(cfg["stall_minutes"]))
    cfg["team"] = str(cfg["team"] or os.environ.get("FACTORY_TEAM") or "factory")
    return cfg


def _parse_time(text):
    try:
        return time.mktime(time.strptime((text or "")[:19], "%Y-%m-%dT%H:%M:%S"))
    except ValueError:
        return None


def _backlog(path):
    """[(done?, text, job id or None)] in file order."""
    items = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError:
        return items
    for line in lines:
        m = re.match(r"^- \[([ xX])\] (.+?)\s*$", line)
        if not m:
            continue
        text = m.group(2)
        j = re.search(r"<!-- job:(\S+) -->|\(job (\S+?)\)", text)
        text = re.sub(r"\s*(<!-- job:\S+ -->|\(job \S+?\))", "", text).strip()
        items.append((m.group(1) != " ", text, (j.group(1) or j.group(2)) if j else None))
    return items


def _latest_test_counts(f, jid):
    """-> (state, counts). state: 'none' (not run yet) | 'counts' | 'exit-codes'."""
    best, best_key = None, -1
    try:
        names = os.listdir(f.jdir(jid))
    except OSError:
        return "none", None
    for name in names:
        m = re.match(r"^round-(\d+)$", name)
        path = os.path.join(f.jdir(jid), name, "test-execution.json")
        if m and os.path.exists(path) and int(m.group(1)) > best_key:
            best, best_key = path, int(m.group(1))
    if not best:
        return "none", None
    try:
        with open(best, "r", encoding="utf-8") as fh:
            result = json.load(fh)
    except (OSError, ValueError):
        return "none", None
    rows = result.get("commands") or []
    counts = testcounts.combine([r.get("counts") for r in rows])
    if counts:
        return "counts", counts
    return "exit-codes", {"overall": result.get("overall"), "commands": len(rows)}


def _job_commits(f, meta):
    repo, total = meta["repository_path"], 0
    excl = [meta.get("base_commit"), meta.get("synced_base_commit")]
    for ref in ("factory/%s" % meta["id"], "factory/%s-tests" % meta["id"]):
        if gitops.branch_exists(repo, ref):
            total += gitops.commits_made(repo, ref, *excl)
    return total


def build(f, now=None):
    cfg = settings(f.runtime)
    now = now or time.time()
    jobs = f.board.read()["jobs"]
    running = [j for j in jobs if j["status"] == "in_progress"]
    waiting = [j for j in jobs if j["status"] in ("needs-human", "interrupted", "failed")]
    primary = (max(running, key=lambda j: j.get("updated_at", "")) if running else
               max(waiting, key=lambda j: j.get("updated_at", "")) if waiting else (jobs[-1] if jobs else None))

    # task x of y
    task = {"index": 0, "total": 0, "title": "nothing yet"}
    items = _backlog(f.backlog_path)
    if primary:
        pos = next((i for i, (_, _, jid) in enumerate(items) if jid == primary["id"]), None)
        if pos is not None:
            task = {"index": pos + 1, "total": len(items), "title": items[pos][1]}
        else:
            task = {"index": jobs.index(primary) + 1, "total": len(jobs), "title": primary["feature"]}

    # station
    station = "idle"
    if primary:
        station = STATION.get(primary["stage"], primary["stage"])
        if primary["status"] == "interrupted":
            station = "interrupted"

    # tests
    tests = {"state": "none", "text": "not run yet"}
    if primary:
        state, c = _latest_test_counts(f, primary["id"])
        if state == "counts":
            tests = {"state": "counts", "passing": c["passed"], "total": c["total"], "failed": c["failed"], "skipped": c["skipped"],
                     "text": "%d of %d passing" % (c["passed"], c["total"])}
        elif state == "exit-codes":
            tests = {"state": "exit-codes", "overall": c["overall"],
                     "text": "%s (the test runner prints no counts)" % {"passed": "all commands passed", "failed": "failing",
                                                                         "no_commands": "no test command found"}.get(c["overall"], str(c["overall"]))}

    # commits and cost over every job this factory has run
    commits, cost = 0, usage.summarize([], {})
    prices = f.registry.prices()
    for j in jobs:  # cost covers every job since the start, so the total never drops as jobs pile up
        cost = usage.merge(cost, usage.summarize(usage.read(f.jf(j["id"], "usage.jsonl")), prices))
    for j in jobs[-50:]:  # commits need git per job: the newest 50 is plenty for "so far"
        try:
            commits += _job_commits(f, f.meta(j["id"]))
        except Exception:  # a job folder removed by hand must not stop the report
            pass

    # stuck on
    stuck = []
    for j in waiting:
        stuck.append("%s: %s" % (j["id"], (j.get("reason") or j["status"]).replace("\n", " ")[:110]))
    for j in running:
        age = now - (_parse_time(j.get("updated_at")) or now)
        if f.job_running(j["id"]) and age > cfg["stall_minutes"] * 60:
            stuck.append("%s: no progress for %d min in %s" % (j["id"], age // 60, STATION.get(j["stage"], j["stage"])))
        elif not f.job_running(j["id"]):
            stuck.append("%s: no process is running it (factory resume %s)" % (j["id"], j["id"]))

    q = f.queue.counts()
    return {
        "team": cfg["team"], "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(now)),
        "generated_epoch": int(now), "interval_seconds": cfg["interval_seconds"], "pid": os.getpid(),
        "task": task, "station": station, "tests": tests, "commits": commits,
        "cost": {"usd": cost["cost_usd"], "complete": cost["cost_complete"], "calls": cost["calls"],
                 "prompt_tokens": cost["prompt_tokens"], "completion_tokens": cost["completion_tokens"],
                 "estimated_calls": cost["estimated_calls"], "text": usage.money(cost)},
        "stuck_on": stuck,
        "queue": {k: q[k] for k in ("queued", "running", "interrupted", "active_jobs")},
        "jobs": [{"id": j["id"], "feature": j["feature"], "station": STATION.get(j["stage"], j["stage"]), "status": j["status"],
                  "pr_url": j.get("pr_url")} for j in jobs[-20:]],
    }


def render_text(rep):
    t = rep["task"]
    task = "%d of %d · %s" % (t["index"], t["total"], t["title"]) if t["total"] else "nothing yet"
    when = time.strftime("%H:%M", time.localtime(rep["generated_epoch"]))
    stuck = "; ".join(rep["stuck_on"][:2]) + ("; +%d more" % (len(rep["stuck_on"]) - 2) if len(rep["stuck_on"]) > 2 else "") if rep["stuck_on"] else "nothing"
    rows = [("task:", task), ("station:", rep["station"]), ("tests:", rep["tests"]["text"]),
            ("commits:", "%d so far" % rep["commits"]), ("cost:", rep["cost"]["text"]),
            ("stuck on:", stuck)]
    return "# status · team %s · %s\n%s\n" % (rep["team"], when, "\n".join("%-10s %s" % r for r in rows))


def _atomic(path, text):
    tmp = "%s.%d.tmp" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    for _ in range(50):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:  # the dashboard may be reading it (Windows)
            time.sleep(0.05)
    os.replace(tmp, path)


def history_row(rep):
    """One line of status-history.jsonl: the numbers of a report, flat, so a trend can be drawn without parsing text."""
    c, t, task = rep["cost"], rep["tests"], rep["task"]
    return {"t": rep["generated_epoch"], "at": rep["generated_at"], "station": rep["station"],
            "task": "%d of %d" % (task["index"], task["total"]) if task["total"] else None,
            "tests": t["text"], "tests_passing": t.get("passing"), "tests_total": t.get("total"), "commits": rep["commits"],
            "calls": c["calls"], "prompt_tokens": c["prompt_tokens"], "completion_tokens": c["completion_tokens"],
            "tokens": c["prompt_tokens"] + c["completion_tokens"], "estimated_calls": c["estimated_calls"],
            "cost_usd": c["usd"], "cost_complete": c["complete"],
            "stuck": len(rep["stuck_on"]), "running": rep["queue"]["active_jobs"], "queued": rep["queue"]["queued"]}


def history_path(f):
    return os.path.join(f.fdir, "status-history.jsonl")


def read_history(path, last=None):
    """The rows of the history file (oldest first); damaged lines are skipped."""
    rows = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict) and "t" in row:
                    rows.append(row)
    except OSError:
        return []
    return rows[-last:] if last else rows


def append_history(f, rep, keep):
    """Append this report's row, keeping the newest `keep` rows. Safe across processes. A row older than the last one
    (the clock went backwards) is dropped so the file stays in time order."""
    path = history_path(f)
    row = history_row(rep)
    with FileLock(path + ".lock"):
        rows = read_history(path)
        if rows and rows[-1]["t"] > row["t"]:
            return None
        rows.append(row)
        if len(rows) > keep * 1.2:  # trim in one go now and then, instead of rewriting the file every minute
            rows = rows[-keep:]
            _atomic(path, "".join(json.dumps(r) + "\n" for r in rows))
        else:
            with open(path, "a", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(row) + "\n")
    return row


def render_history(rows):
    """A plain-text table, oldest first."""
    if not rows:
        return "no history yet (the factory writes a row every status.interval_seconds while a job runs)\n"
    head = "%-8s %-12s %-22s %7s %10s  %s" % ("time", "station", "tests", "commits", "tokens", "cost")
    out = [head]
    for r in rows:
        cost = ("$%.2f" % r["cost_usd"] + ("" if r.get("cost_complete") else "+")) if r.get("cost_usd") is not None else "unpriced"
        out.append("%-8s %-12s %-22s %7d %10s  %s" % (time.strftime("%H:%M:%S", time.localtime(r["t"])), str(r["station"])[:12],
                                                      str(r["tests"])[:22], r["commits"], "{:,}".format(r["tokens"]), cost))
    return "\n".join(out) + "\n"


def write(f, now=None):
    """Build the report and write factory/status.json and factory/status.md, and append its row to the history. -> the report."""
    rep = build(f, now)
    _atomic(os.path.join(f.fdir, "status.json"), json.dumps(rep, indent=2) + "\n")
    _atomic(os.path.join(f.fdir, "status.md"), render_text(rep))
    try:
        append_history(f, rep, settings(f.runtime)["history_rows"])
    except Exception as e:  # noqa: BLE001  the history is a record; failing to extend it must not hide the report
        f.log("status history not updated: %s" % e)
    return rep
