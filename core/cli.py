"""Command line interface.

  factory <repo> init
  factory <repo> run "<feature>" [--verify "<cmd>" ...]
  factory next [--repo <repo>] [--verify "<cmd>" ...]
  factory status
  factory resume [<job-id>]
  factory approve <job-id>
  factory rework <job-id> "<note>"
  factory doctor
"""
import json
import os
import sys

from .gitops import GitError
from .model_adapter import ConfigError, ModelError
from .orchestrator import ROLES, Factory, FactoryError

COMMANDS = {"next", "status", "resume", "approve", "rework", "doctor", "help"}
REPO_COMMANDS = {"init", "run"}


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
            return 0

        interrupted = f.recover()
        if interrupted and cmd in ("run", "next"):
            print("note: interrupted jobs exist (%s); continue them with 'factory resume'" % ", ".join(interrupted))
        if cmd == "run":
            if not rest:
                raise FactoryError('usage: factory <repo> run "<feature>"')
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
        _print_job(job)
        return 0 if job["status"] in ("completed", "needs-human") else 1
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
