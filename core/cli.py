"""Command line interface.

  factory <repo> init
  factory <repo> run "<feature>" [--verify "<cmd>" ...] [--now]
        (if the factory is already running its limit of jobs, the request is queued instead; --now runs it anyway)
  factory <repo> submit "<feature>" [--verify "<cmd>" ...]     add a request to the queue
  factory worker [--watch]                                      run queued requests (several workers may run at once)
  factory next [--repo <repo>] [--verify "<cmd>" ...]
  factory status
  factory report                                                write and print the status report (status.json / status.md)
  factory history [<rows>]                                      tokens, cost, tests and station over time (status-history.jsonl)
  factory dashboard [--port 8080] [--no-worker] [--repo <repo>] serve the dashboard; its "New ticket" form queues requests,
        and (unless --no-worker) the same process runs them. Listens on 127.0.0.1 only.
  factory resume [<job-id>]
  factory approve <job-id>
  factory rework <job-id> "<note>"
  factory amend <job-id|request-id> "<change>"                  change the requirement of a job that is not delivered yet
        (a running job applies it at its next stage boundary; the spec is revised and only the delta is rebuilt and re-reviewed)
  factory cancel <job-id|request-id> ["<reason>"]               stop a job that is not delivered; its branch and evidence stay
  factory doctor
"""
import json
import os
import sys

from .gitops import GitError
from .model_adapter import ConfigError, ModelError
from . import status_report
from .orchestrator import ROLES, Factory, FactoryError

COMMANDS = {"next", "status", "resume", "approve", "rework", "doctor", "help", "worker", "report", "history", "amend", "cancel", "dashboard"}
REPO_COMMANDS = {"init", "run", "submit"}


def _pop_switch(args, flag):
    found = flag in args
    while flag in args:
        args.remove(flag)
    return found


def _pop_flag(args, flag):
    values = []
    while flag in args:
        i = args.index(flag)
        if i + 1 >= len(args):
            raise FactoryError("%s needs a value" % flag)
        values.append(args[i + 1])
        del args[i:i + 2]
    return values


def _print_job(job):
    rev = " ".join("%s:%s" % (k, v) for k, v in job["reviews"].items() if v != "not_required")
    print("%-28s %-13s %-12s r%s/%s  tests:%-9s decision:%-8s" % (
        job["id"], job["stage"], job["status"], job["round"], job["round_limit"], job["test_execution"], job["decision"]))
    print("    reviews: %s" % rev)
    if job.get("pr_url"):
        print("    pull request: %s" % job["pr_url"])
    am = job.get("amendments") or {}
    if am.get("applied") or am.get("pending") or am.get("not_applied"):
        print("    amendments: %d applied, %d pending%s" % (am.get("applied", 0), am.get("pending", 0),
                                                           (", %d NOT applied (job was delivered first)" % am["not_applied"]) if am.get("not_applied") else ""))
    u = job.get("usage") or {}
    if u.get("calls"):
        from .usage import money
        print("    model calls: %d, cost: %s" % (u["calls"], money(u)))
    if job.get("reason"):
        print("    reason:  %s" % job["reason"])


def _repo_for_next(f, explicit):
    if explicit:
        return explicit
    jobs = f.board.read()["jobs"]
    if jobs:
        return f.meta(jobs[-1]["id"])["repository_path"]
    raise FactoryError("no previous job to take the repository from; pass --repo <path>")


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help", "help"):
        print(__doc__)
        return 0
    try:
        f = Factory()
        verify = _pop_flag(args, "--verify")
        repo_flag = _pop_flag(args, "--repo")
        now_switch, watch_switch = _pop_switch(args, "--now"), _pop_switch(args, "--watch")
        no_worker, port_flag = _pop_switch(args, "--no-worker"), _pop_flag(args, "--port")
        if args[0] in COMMANDS:
            cmd, repo = args[0], (repo_flag[0] if repo_flag else None)
            rest = args[1:]
        elif len(args) >= 2 and args[1] in REPO_COMMANDS:
            repo, cmd, rest = args[0], args[1], args[2:]
        else:
            raise FactoryError("unknown command. Run 'factory help'")

        if cmd == "init":
            facts = f.init_repo(repo)
            print(json.dumps({k: facts[k] for k in ("repository", "git", "languages", "frameworks", "manifests", "commands", "tests", "ci", "standards")}, indent=2))
            return 0
        if cmd == "doctor":
            return _doctor(f)
        if cmd == "status":
            interrupted = f.recover()
            jobs = f.board.read()["jobs"]
            if not jobs:
                print("no jobs yet")
            for j in jobs:
                _print_job(j)
            if interrupted:
                print("\ninterrupted jobs found: %s (run 'factory resume')" % ", ".join(interrupted))
            reqs, active = f.queue.snapshot()
            open_reqs = [e for e in reqs if e["status"] in ("queued", "running", "interrupted")]
            if open_reqs:
                print("\nqueue (%d running now, limit %d):" % (active, f.queue_limits()[0]))
                for e in open_reqs:
                    print("  %-7s %-11s %s%s" % (e["id"], e["status"], e["feature"][:70], ("  -> " + e["job"]) if e.get("job") else ""))
            return 0
        if cmd == "report":
            rep = f.report_now()
            if rep is None:
                raise FactoryError("could not build the status report (see the message above)")
            print(status_report.render_text(rep), end="")
            print("(written to %s and %s)" % (os.path.join(f.fdir, "status.md"), os.path.join(f.fdir, "status.json")))
            return 0
        if cmd == "dashboard":
            from .dashboard_server import DashboardServer
            try:
                port = int(port_flag[0]) if port_flag else 8080
            except ValueError:
                raise FactoryError("--port needs a number")
            try:
                server = DashboardServer(f, port=port, with_worker=not no_worker, extra_repos=repo_flag)
            except OSError as e:
                raise FactoryError("cannot listen on 127.0.0.1:%d (%s); try --port" % (port, e))
            print("dashboard: http://127.0.0.1:%d/   (Ctrl+C to stop)\n%s" % (
                server.port, "new tickets are queued and run by this process (max %d at once)" % f.queue_limits()[0] if not no_worker
                else "worker off: queue tickets here, run them with: python factory.py worker"))
            server.serve_forever()
            return 0
        if cmd == "history":
            rows = int(rest[0]) if rest and rest[0].isdigit() else 20
            print(status_report.render_history(status_report.read_history(status_report.history_path(f), last=rows)), end="")
            return 0
        if cmd == "cancel":
            if not rest:
                raise FactoryError('usage: factory cancel <job-id|request-id> ["<reason>"]')
            res = f.cancel_job(rest[0], rest[1] if len(rest) > 1 else "")
            jid = res["job"]["id"] if res.get("job") else rest[0]
            print("%s: %s" % (rest[0], res["note"] or "cancelled; branch factory/%s and its evidence are kept" % jid))
            return 0
        if cmd == "worker":
            f.recover()
            print("worker started (max %d job(s) at once across all workers)%s" % (f.queue_limits()[0], "; watching for new requests" if watch_switch else ""))
            ran = f.work_queue(watch=watch_switch, on_job=_print_job)
            print("queue empty: %d request(s) processed" % len(ran))
            return 0 if all(j["status"] in ("completed", "needs-human", "cancelled") for j in ran) else 1

        interrupted = f.recover()
        if interrupted and cmd in ("run", "next"):
            print("note: interrupted jobs exist (%s); continue them with 'factory resume'" % ", ".join(interrupted))
        if cmd == "submit":
            if not rest:
                raise FactoryError('usage: factory <repo> submit "<feature>"')
            entry, position = f.submit_request(repo, rest[0], verify or None)
            print("queued %s (position %d). Start a worker to process it: factory worker" % (entry["id"], position))
            return 0
        if cmd == "run":
            if not rest:
                raise FactoryError('usage: factory <repo> run "<feature>"')
            if not now_switch and not f.has_capacity():
                entry, position = f.submit_request(repo, rest[0], verify or None)
                print("The factory is already running %d job(s) (limit %d), so this request was queued as %s (position %d).\n"
                      "A worker will run it: factory worker   (or run it right now anyway: add --now)"
                      % (f.queue.active_count(), f.queue_limits()[0], entry["id"], position))
                return 0
            job = f.run_feature(repo, rest[0], verify or None)
        elif cmd == "next":
            job = f.run_next(_repo_for_next(f, repo), verify or None)
        elif cmd == "resume":
            jobs = f.resume(rest[0] if rest else None)
            for j in jobs:
                _print_job(j)
            return 0
        elif cmd == "approve":
            job = f.approve_job(rest[0])
        elif cmd == "rework":
            if len(rest) < 2:
                raise FactoryError('usage: factory rework <job-id> "<note>"')
            job = f.rework_job(rest[0], rest[1])
        elif cmd == "amend":
            if len(rest) < 2:
                raise FactoryError('usage: factory amend <job-id|request-id> "<change>"')
            res = f.amend_job(rest[0], rest[1])
            print("amendment %d recorded for %s%s" % (res["item"]["n"], rest[0], (": " + res["note"]) if res["note"] else ""))
            if res["job"] is None or not res["applied_now"]:
                return 0
            job = res["job"]
        _print_job(job)
        return 0 if job["status"] in ("completed", "needs-human", "cancelled") else 1
    except (FactoryError, ConfigError, GitError) as e:
        print("error: %s" % e, file=sys.stderr)
        return 2


def _doctor(f):
    print("Checking model configuration (no secrets are printed)...")
    bad = 0
    seen = {}
    for role in ROLES:
        try:
            adapter = f.registry.adapter(role)
        except ConfigError as e:
            print("  %-22s CONFIG ERROR: %s" % (role, e))
            bad += 1
            continue
        if adapter.alias not in seen:
            try:
                reply = adapter.chat([{"role": "user", "content": "Reply with the single word: OK"}])
                seen[adapter.alias] = "reachable (reply: %r)" % reply[:30]
            except ModelError as e:
                seen[adapter.alias] = "UNREACHABLE: %s" % e
                bad += 1
        print("  %-22s -> %-10s %s" % (role, adapter.alias, seen[adapter.alias]))
    return 1 if bad else 0
