"""The factory's own status report: written by the Orchestrator every few minutes, never by an agent.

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
"""
import json
import os
import re
import time

from . import gitops, testcounts, usage

STATION = {"queued": "discovery", "discovery": "discovery", "spec": "spec", "implement": "build", "rework": "build",
           "test_execution": "test", "browser_check": "browser", "review": "review", "approval": "approval",
           "merging": "deliver", "opening-pr": "deliver", "merged": "done", "pr-opened": "done",
           "needs-human": "needs human", "failed": "failed"}
DEFAULTS = {"enabled": True, "interval_seconds": 120, "stall_minutes": 15, "team": ""}


def settings(runtime):
    cfg = dict(DEFAULTS)
    cfg.update(runtime.get("status") or {})
    cfg["enabled"] = str(cfg["enabled"]).strip().lower() not in ("false", "0", "no")
    cfg["interval_seconds"] = max(5, int(cfg["interval_seconds"]))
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
    for j in jobs[-50:]:
        try:
            commits += _job_commits(f, f.meta(j["id"]))
        except Exception:  # a job folder removed by hand must not stop the report
            pass
        cost = usage.merge(cost, usage.summarize(usage.read(f.jf(j["id"], "usage.jsonl")), prices))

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


def write(f, now=None):
    """Build the report and write factory/status.json and factory/status.md. -> the report."""
    rep = build(f, now)
    _atomic(os.path.join(f.fdir, "status.json"), json.dumps(rep, indent=2) + "\n")
    _atomic(os.path.join(f.fdir, "status.md"), render_text(rep))
    return rep
