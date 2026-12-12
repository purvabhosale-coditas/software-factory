"""Orchestrator: the only component that writes factory/board.json and the only one that merges or opens pull requests.

It is plain Python with no dependency on any AI vendor. Durable state is: board.json
(for the dashboard), jobs/<id>/ markdown + json files, and git branches. Every step
checks real files / git state before running and before being marked done, so an
interrupted job resumes from its last valid stage.
"""
import json
import os
import re
import shutil
import subprocess
import threading
import time

from . import amendments, browser_check, delivery, floor_report, gitops, miniyaml, questions, status_report, testcounts, usage, validators
from .agent_runner import run_agent
from .filelock import FileLock, pid_alive
from .jobqueue import JobQueue, QueueFull
from .execution import Sandbox, append_evidence, cap, clean_env, is_test_path, run_command
from .model_adapter import ConfigError, ModelRegistry
from .repository_discovery import discover_facts
from .validators import testagent_semantic_errors, user_facing_of, validate_file, verdict_of

ROLES = ["repository_discovery", "spec_writer", "builder", "test_agent", "security", "qa", "ux", "ui_design", "code", "approver"]
REVIEW_ROLE = {"security": "security", "qa": "qa", "code": "code", "ux": "ux", "ui": "ui_design"}
REVIEW_KEYS = ["security", "qa", "ux", "ui", "code"]
ROLE_RUN = {"repository_discovery": True, "spec_writer": False, "builder": True, "test_agent": True, "security": True,
            "qa": True, "ux": False, "ui_design": False, "code": True, "approver": True}
UI_SUFFIX = (".tsx", ".jsx", ".vue", ".svelte", ".html", ".htm", ".css", ".scss", ".less", ".ejs", ".hbs", ".erb", ".xaml")
DEFAULTS = {"max_review_rounds": 2, "max_human_reworks": 2, "command_timeout_seconds": 600, "verify_timeout_seconds": 900,
            "max_observation_chars": 6000, "allow_dependency_install": False, "agent_attempts": 2,
            "max_steps": {"default": 40, "builder": 80, "test_agent": 60}, "verify_kinds": ["test", "typecheck", "lint", "build"],
            "baseline_validation": True, "link_dependencies": True,
            "queue": {"max_concurrent": 1, "max_queued": 20}, "amend": {"max_per_job": 2}, "questions": {"mode": "assume"}}


class FactoryError(Exception):
    pass


class Cancelled(Exception):
    """A human cancelled the job (factory cancel)."""


class _Amended(Exception):
    """Internal: amendments were applied at a stage boundary; the pipeline restarts from its (idempotent) first step."""


class Escalate(Exception):
    """Job needs a human."""


class NeedAnswer(Escalate):
    """Job is waiting for answers to its open questions (questions.mode: ask)."""


class AgentFailed(Exception):
    pass


def now():
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def _read_json(path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    for _ in range(10):  # a reader (the dashboard) may briefly hold the file on Windows
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            time.sleep(0.1)
    os.replace(tmp, path)


def _write_text(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


def _read_text(path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


class Board:
    """board.json writer. Only the Orchestrator holds one of these."""

    def __init__(self, path):
        self.path, self.lock = path, threading.RLock()
        self.flock = FileLock(path + ".lock")  # several factory processes may update the board
        if not os.path.exists(path):
            with self.flock:
                if not os.path.exists(path):
                    _write_json(path, {"jobs": []})

    def read(self):
        with self.lock:
            data = _read_json(self.path, {"jobs": []})
            return data if isinstance(data, dict) and "jobs" in data else {"jobs": []}

    def get(self, jid):
        return next((j for j in self.read()["jobs"] if j["id"] == jid), None)

    def add(self, job):
        with self.lock, self.flock:
            data = self.read()
            data["jobs"].append(job)
            _write_json(self.path, data)

    def patch(self, jid, fn):
        with self.lock, self.flock:
            data = self.read()
            job = next((j for j in data["jobs"] if j["id"] == jid), None)
            if job is None:
                raise FactoryError("job %s is not on the board" % jid)
            fn(job)
            job["updated_at"] = now()
            _write_json(self.path, data)


_pid_alive = pid_alive


class Factory:
    def __init__(self, root=None, config_dir=None, factory_dir=None, work_dir=None, log=None):
        self.root = root or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        self.config_dir = config_dir or os.path.join(self.root, "config")
        self.fdir = factory_dir or os.path.join(self.root, "factory")
        self.jobs_dir = os.path.join(self.fdir, "jobs")
        self.work_dir = work_dir or os.path.join(self.root, "workspaces")
        self.agents_dir = os.path.join(self.root, "agents")
        self._log = log or (lambda m: print("[%s] %s" % (time.strftime("%H:%M:%S"), m), flush=True))
        os.makedirs(self.jobs_dir, exist_ok=True)
        self.runtime = dict(DEFAULTS)
        self.runtime.update(self._cfg("runtime.yaml"))
        self.registry = ModelRegistry(self._cfg("models.yaml"))
        self.standards = self._cfg("standards.yaml")
        self.board = Board(os.path.join(self.fdir, "board.json"))
        self.backlog_path = os.path.join(self.fdir, "backlog.md")
        self.queue = JobQueue(os.path.join(self.fdir, "queue.json"), self.board, self.job_running)
        self._create_lock = FileLock(os.path.join(self.jobs_dir, ".create.lock"))   # job ids are handed out one at a time, across processes
        self._backlog_lock = FileLock(self.backlog_path + ".lock")
        self._hb = {"depth": 0, "stop": None, "thread": None, "guard": threading.Lock()}
        self.floor = floor_report.FloorReporter(self)   # reports to Factory Floor when configured; otherwise does nothing

    def _cfg(self, name):
        path = os.path.join(self.config_dir, name)
        return miniyaml.load(path) if os.path.exists(path) else {}

    def log(self, msg):
        self._log(msg)

    # -- paths / meta ------------------------------------------------------
    def jdir(self, jid):
        return os.path.join(self.jobs_dir, jid)

    def jf(self, jid, *parts):
        return os.path.join(self.jdir(jid), *parts)

    def ws(self, jid, name):
        return os.path.join(self.work_dir, jid, name)

    def meta(self, jid):
        m = _read_json(self.jf(jid, "job.json"))
        if m is None:
            raise FactoryError("unknown job '%s'" % jid)
        return m

    def save_meta(self, jid, meta):
        _write_json(self.jf(jid, "job.json"), meta)

    def _set(self, jid, **kw):
        self.board.patch(jid, lambda j: j.update(kw))
        if "stage" in kw or "status" in kw:
            self.floor.changed()  # Factory Floor hears about a stage or status change at once (non-blocking)

    def job_running(self, jid):
        """True while a live process holds this job (its .lock file names a running pid)."""
        pid = _read_text(self.jf(jid, ".lock")).strip()
        return pid.isdigit() and pid_alive(int(pid))

    def amendments(self, jid):
        return amendments.Amendments(self.jf(jid, "amendments.json"))

    def cancel_requested(self, jid):
        return amendments.cancel_requested(self.jf(jid, "cancel.json"))

    def _agent_status(self, jid, role, status):
        self.board.patch(jid, lambda j: j["agents"].__setitem__(role, status))

    # -- job creation --------------------------------------------------------
    def init_repo(self, repo):
        """Inspect a target repository without creating a job or calling any model."""
        if not gitops.is_repo(repo):
            raise FactoryError("'%s' is not a git repository" % repo)
        facts = discover_facts(gitops.toplevel(repo), self.standards)
        facts["tools_used_by_factory"] = {"git": bool(shutil.which("git"))}
        return facts

    def _next_id(self, feature):
        nums = [int(m.group(1)) for n in os.listdir(self.jobs_dir) for m in [re.match(r"^(\d+)-", n)] if m]
        nums += [int(m.group(1)) for j in self.board.read()["jobs"] for m in [re.match(r"^(\d+)-", j["id"])] if m]
        slug = "-".join(re.findall(r"[a-z0-9]+", feature.lower())[:4])[:30].strip("-") or "job"
        return "%03d-%s" % (max(nums or [0]) + 1, slug)

    def create_job(self, repo, feature, verify=None, backlog_item=None):
        if not gitops.is_repo(repo):
            raise FactoryError("'%s' is not a git repository" % repo)
        repo = gitops.toplevel(repo)
        branch = gitops.current_branch(repo)
        if not branch:
            raise FactoryError("target repository is on a detached HEAD; check out a branch first")
        if branch.startswith("factory/"):
            raise FactoryError("target repository is on factory branch '%s'; check out the base branch" % branch)
        self.registry.check(ROLES)  # fail fast on missing model configuration
        try:
            delivery.settings(self.runtime)  # fail fast on a bad delivery.mode, not after the whole job has run
        except delivery.DeliveryError as e:
            raise FactoryError(str(e))
        self.question_mode()  # likewise for questions.mode
        with self._create_lock:  # another process may be creating a job at the same moment: ids must stay unique
            jid = self._next_id(feature)
            os.makedirs(self.jdir(jid))
            meta = {"id": jid, "repository_path": repo, "feature": feature, "base_branch": branch,
                    "base_commit": gitops.head(repo), "verify": verify or None, "round_limit": int(self.runtime["max_review_rounds"]),
                    "human_reworks": 0, "human_approved": None, "created_at": now(),
                    "uncommitted_changes_at_start": gitops.dirty_files(repo)}
            self.save_meta(jid, meta)
            self.board.add({
                "id": jid, "repository": os.path.basename(repo), "feature": feature, "branch": "factory/" + jid,
                "base_branch": branch, "stage": "queued", "status": "in_progress", "round": 0,
                "round_limit": meta["round_limit"], "agents": {r: "pending" for r in ROLES},
                "reviews": {k: "pending" for k in REVIEW_KEYS}, "history": [], "test_execution": "pending", "browser_check": "pending",
                "models": {r: self.registry.describe(r) for r in ROLES}, "decision": "pending", "reason": "",
                "usage": usage.summarize([], {}), "amendments": {"applied": 0, "pending": 0, "not_applied": 0},
                "questions": {"open": 0, "answered": 0},
                "warnings": [], "created_at": meta["created_at"], "updated_at": meta["created_at"]})
        if backlog_item:
            self._backlog_tag(backlog_item, jid)
        self.log("created job %s on branch factory/%s (base %s)" % (jid, jid, branch))
        return jid

    # -- backlog ----------------------------------------------------------------
    def backlog_next(self):
        for line in _read_text(self.backlog_path).splitlines():
            m = re.match(r"^- \[ \] (.+?)\s*$", line)
            if m and "<!-- job:" not in line:
                return m.group(1)
        return None

    def _backlog_tag(self, item, jid):
        with self._backlog_lock:
            text = _read_text(self.backlog_path)
            _write_text(self.backlog_path, text.replace("- [ ] %s" % item, "- [ ] %s <!-- job:%s -->" % (item, jid), 1))

    def _backlog_done(self, jid):
        with self._backlog_lock:
            lines = _read_text(self.backlog_path).splitlines()
            for i, line in enumerate(lines):
                if "<!-- job:%s -->" % jid in line:
                    lines[i] = line.replace("- [ ]", "- [x]", 1).replace("<!-- job:%s -->" % jid, "(job %s)" % jid)
            _write_text(self.backlog_path, "\n".join(lines) + "\n")

    # -- worktrees ----------------------------------------------------------------
    def _ensure_ws(self, jid, name):
        meta = self.meta(jid)
        repo, path = meta["repository_path"], self.ws(jid, name)
        if os.path.isdir(path):
            return path
        if name == "base":
            gitops.add_worktree(repo, path, start=meta["base_commit"], detach=True)
        elif name == "build":
            gitops.add_worktree(repo, path, branch="factory/" + jid, start=meta["base_commit"])
        else:
            gitops.add_worktree(repo, path, branch="factory/%s-tests" % jid, start=meta["base_commit"])
        if self.runtime.get("link_dependencies"):
            gitops.link_dependency_dirs(repo, path)
        return path

    def _base_test_files(self, jid):
        return {f for f in gitops.tracked_files(self._ensure_ws(jid, "base")) if is_test_path(f)}

    def _integrity_violations(self, jid):
        """Pre-existing test files that were modified or deleted on the feature branch."""
        meta, build = self.meta(jid), self._ensure_ws(jid, "build")
        return ["%s %s" % ("deleted" if s == "D" else "modified", p)
                for s, p in gitops.changed_files(build, meta["base_commit"]) if s != "A" and is_test_path(p)]

    # -- agent glue -------------------------------------------------------------------
    def _system_prompt(self, role):
        parts = []
        for name in ("_common.md", role.replace("_", "-") + ".md"):
            parts.append(_read_text(os.path.join(self.agents_dir, name)))
        return "\n\n".join(p for p in parts if p)

    def _run_agent(self, jid, role, task, workspace, job_write, outputs, ws_write="none", protected=(),
                   post_check=None, label=None):
        adapter = self.registry.adapter(role)
        policy = {"job_write": job_write, "ws_write": ws_write, "protected": set(protected), "can_run": ROLE_RUN[role]}
        evidence = self.jf(jid, "evidence.jsonl")
        sandbox = Sandbox(role, workspace, self.jdir(jid), policy, evidence, self.runtime)
        steps = self.runtime["max_steps"]
        max_steps = int(steps.get(role) or steps["default"]) if isinstance(steps, dict) else int(steps)
        self._agent_status(jid, role, "running")
        error = ""
        for attempt in range(1, int(self.runtime["agent_attempts"]) + 1):
            t = task if not error else task + "\n\nA previous attempt failed: %s\nFiles may already be partly written; check and continue." % error
            self.log("%s: %s attempt %d" % (jid, label or role, attempt))
            def on_usage(u, _label=label or role):
                usage.record(self.jf(jid, "usage.jsonl"), ts=now(), role=role, label=_label, alias=adapter.alias,
                             prompt_tokens=u["prompt_tokens"], completion_tokens=u["completion_tokens"], estimated=u["estimated"],
                             cache_read_tokens=u.get("cache_read_tokens", 0))
            try:
                res = run_agent(role, adapter, sandbox, self._system_prompt(role), t, outputs, max_steps, post_check,
                                log_path=self.jf(jid, "logs", "%s.log" % (label or role)), on_usage=on_usage,
                                should_stop=lambda: self.cancel_requested(jid) is not None)
            finally:
                self._set(jid, usage=usage.summarize(usage.read(self.jf(jid, "usage.jsonl")), self.registry.prices()))
            if res.cancelled:
                self._agent_status(jid, role, "pending")
                why = (self.cancel_requested(jid) or {}).get("reason") or "by a human"
                raise Cancelled("%s (stopped while %s was working)" % (why, label or role))
            if res.ok:
                self._agent_status(jid, role, "completed")
                return res
            error = res.error
            self.log("%s: %s failed: %s" % (jid, label or role, error))
        self._agent_status(jid, role, "failed")
        raise AgentFailed("%s failed: %s" % (label or role, error))

    def _header(self, jid, extra=""):
        m = self.meta(jid)
        return ("Job: %s\nFeature request: %s\n%sBase branch: %s (commit %s)\nFeature branch: factory/%s\n"
                "Your workspace is a checkout of the target repository; use relative paths for it and `@job/` for job files.\n%s"
                % (jid, m["feature"], amendments.render_for_agents(self.amendments(jid).in_force()), m["base_branch"],
                   m["base_commit"][:10], jid, extra))

    def _evidence_count(self, jid, agent=None):
        n = 0
        for line in _read_text(self.jf(jid, "evidence.jsonl")).splitlines():
            e = _read_json_line(line)
            if e and e.get("exit_code") is not None and (agent is None or e.get("agent") == agent):
                n += 1
        return n

    # -- pipeline steps ---------------------------------------------------------------------
    def _do_discovery(self, jid):
        if not validate_file(self.jf(jid, "repository-profile.md"), "profile") and os.path.exists(self.jf(jid, "facts.json")):
            self._agent_status(jid, "repository_discovery", "completed")
            return
        self._set(jid, stage="discovery")
        meta, base = self.meta(jid), self._ensure_ws(jid, "base")
        if not os.path.exists(self.jf(jid, "baseline.json")):  # written last: marks the deterministic part as done
            facts = discover_facts(base, self.standards, meta["feature"])
            facts["git"] = {"is_git_repo": True, "branch": meta["base_branch"], "head": meta["base_commit"],
                            "uncommitted_changes_in_user_checkout": meta.get("uncommitted_changes_at_start", []),
                            "note": "Agents work on committed state only; uncommitted user changes are preserved and not visible."}
            _write_json(self.jf(jid, "facts.json"), facts)
            _write_text(self.jf(jid, "standards.md"), self._render_standards(facts))
            verify, skipped = self._select_verify(meta, facts)
            _write_json(self.jf(jid, "verify-commands.json"), {"commands": verify, "skipped_tool_unavailable": skipped})
            baseline = []
            if self.runtime.get("baseline_validation"):
                for c in verify:
                    r = self._run_verify(jid, c, base)
                    baseline.append({"command": c["command"], "cwd": c["cwd"], "exit_code": r["exit_code"], "timed_out": r["timed_out"]})
            _write_json(self.jf(jid, "baseline.json"), baseline)
        self._run_agent(
            jid, "repository_discovery",
            self._header(jid, "Task: write @job/repository-profile.md.\nEvidence gathered by the factory: @job/facts.json, "
                              "@job/verify-commands.json, @job/baseline.json (exit codes of the verification commands on the "
                              "untouched base), @job/standards.md. Verify and extend them by reading the repository."),
            base, ["repository-profile.md"], [("repository-profile.md", "profile")])

    def _render_standards(self, facts):
        out = ["# Organisation standards for this job\n",
               "ENFORCE = the repository already uses the standard: follow it and review against it.",
               "ADVISORY = the feature touches the area but the repository does not use the standard: do NOT introduce it "
               "silently; raise it under 'Open questions' in the spec for a human to decide.\n"]
        any_listed = False
        for sid, std in ((self.standards or {}).get("standards") or {}).items():
            f = (facts.get("standards") or {}).get(sid) or {}
            if not f.get("adopted_by_repo") and not f.get("feature_matches"):
                continue
            any_listed = True
            mode = "ENFORCE" if f.get("adopted_by_repo") else "ADVISORY"
            out += ["## %s: %s" % (mode, std.get("name", sid)), "Docs: %s" % std.get("docs", "n/a"),
                    "Checked by: %s" % ", ".join(std.get("checked_by") or []), "Rules:"]
            out += ["- %s" % r for r in (std.get("rules") or [])]
            if f.get("evidence"):
                out += ["Evidence in repository:"] + ["- %s" % e for e in f["evidence"]]
            if f.get("feature_matches"):
                out.append("Feature request mentions: %s" % ", ".join(f["feature_matches"]))
            out.append("")
        if not any_listed:
            out.append("No configured standard applies to this repository or feature.")
        return "\n".join(out) + "\n"

    def _select_verify(self, meta, facts):
        if meta.get("verify"):
            return [{"kind": "custom", "command": c, "cwd": ".", "source": "--verify", "confidence": "declared"} for c in meta["verify"]], []
        kinds = self.runtime["verify_kinds"]
        chosen = [c for c in facts["commands"] if c["kind"] in kinds and c.get("tool_available")]
        skipped = [c for c in facts["commands"] if c["kind"] in kinds and not c.get("tool_available")]
        return chosen, skipped

    def _run_verify(self, jid, cmd, workspace):
        cwd = os.path.normpath(os.path.join(workspace, cmd["cwd"]))
        res = run_command(cmd["command"], cwd, int(self.runtime["verify_timeout_seconds"]), clean_env())
        append_evidence(self.jf(jid, "evidence.jsonl"), {"agent": "orchestrator", "cwd": cwd, "command": cmd["command"],
                        "exit_code": res["exit_code"], "timed_out": res["timed_out"], "duration": res["duration"],
                        "output_tail": res["output"][-1500:]})
        return res

    def _do_spec(self, jid):
        if not validate_file(self.jf(jid, "spec.md"), "spec"):
            self._agent_status(jid, "spec_writer", "completed")
            return
        self._set(jid, stage="spec")
        self._run_agent(jid, "spec_writer",
                        self._header(jid, "Task: write @job/spec.md. Read @job/repository-profile.md and @job/standards.md first, "
                                          "then inspect the code the feature touches."),
                        self._ensure_ws(jid, "base"), ["spec.md"], [("spec.md", "spec")])

    def _git_clean_check(self, ws):
        dirty = gitops.dirty_files(ws)
        return ["uncommitted changes remain (commit your work): %s" % ", ".join(dirty[:5])] if dirty else []

    def _builder_done(self, jid):
        meta = self.meta(jid)
        return (not validate_file(self.jf(jid, "build.md"), "build")
                and gitops.commits_ahead(self._ensure_ws(jid, "build"), meta["base_commit"]) > 0)

    def _testagent_errors(self, jid, user_facing):
        """Checks beyond the report's headings: every AC mapped to a test, the scenario checklist, and (for a
        user-facing feature) a valid browser plan that covers the spec's screens and journeys."""
        spec = _read_text(self.jf(jid, "spec.md"))
        errs = testagent_semantic_errors(_read_text(self.jf(jid, "test-agent.md")), spec)
        if user_facing:
            errs += browser_check.plan_file_errors(self.jf(jid, "browser-plan.json"), spec)
        return errs

    def _tests_done(self, jid):
        meta = self.meta(jid)
        return (not validate_file(self.jf(jid, "test-agent.md"), "testagent")
                and not self._testagent_errors(jid, user_facing_of(_read_text(self.jf(jid, "spec.md"))))
                and gitops.commits_ahead(self._ensure_ws(jid, "tests"), meta["base_commit"]) > 0)

    def _do_implement(self, jid, delta=None):
        """Build and write tests in parallel, then merge the tests into the feature branch.
        delta: None for the first implementation; for an amendment, {"n", "build_head", "tests_head", "build_md", "report"}, the
        state before the amendment, so the agents redo only what changed and "nothing changed" is judged against that state."""
        meta = self.meta(jid)
        build, tests = self._ensure_ws(jid, "build"), self._ensure_ws(jid, "tests")
        base_tests = self._base_test_files(jid)
        errors = {}

        def builder():
            def check():
                errs = self._git_clean_check(build)
                if delta is None:
                    return errs + ([] if gitops.commits_ahead(build, meta["base_commit"]) > 0 else ["no commits on the feature branch yet"])
                if gitops.head(build) == delta["build_head"] and _read_text(self.jf(jid, "build.md")) == delta["build_md"]:
                    errs.append("nothing changed: commit the change the amendment requires, or explain in build.md why none is needed")
                return errs
            task = ("Task: implement @job/spec.md on this branch, test against its acceptance criteria, commit, and write @job/build.md.\n"
                    "Read @job/repository-profile.md, @job/standards.md and @job/verify-commands.json first. A separate Test Agent writes "
                    "independent tests in parallel; do not edit existing tests. If you add tests, put them in NEW files with 'builder' in "
                    "the name (e.g. test_<feature>_builder.py) so they never collide.") if delta is None else (
                    "Task (AMENDMENT %d): the specification changed after you built. Read the revised @job/spec.md, the previous version "
                    "@job/spec-before-amendment-%d.md and your @job/build.md. Change ONLY what the amendment requires on this branch; do not "
                    "rewrite what is unaffected. Re-run the validations, commit, and add an 'Amendment %d' section to @job/build.md listing "
                    "what you changed per acceptance criterion. A separate Test Agent updates the tests in parallel; do not edit existing tests."
                    % (delta["n"], delta["n"], delta["n"]))
            try:
                self._run_agent(jid, "builder", self._header(jid, task), build, ["build.md"], [("build.md", "build")],
                                ws_write="any", protected=base_tests, post_check=check,
                                label=None if delta is None else "builder-amend%d" % delta["n"])
            except Exception as e:  # collected and re-raised after both finish
                errors["builder"] = e

        def tester():
            def check():
                errs = self._git_clean_check(tests)
                changed = gitops.changed_files(tests, meta["base_commit"])
                if not changed:
                    errs.append("no test files committed yet")
                errs += ["'%s' is not a test file" % p for s, p in changed if not is_test_path(p)]
                errs += ["existing test '%s' was %s" % (p, s) for s, p in changed if s != "A"]
                errs += self._testagent_errors(jid, user_facing_of(_read_text(self.jf(jid, "spec.md"))))
                if delta is not None and gitops.head(tests) == delta["tests_head"] and _read_text(self.jf(jid, "test-agent.md")) == delta["report"]:
                    errs.append("nothing changed: update the tests (and the coverage lines in test-agent.md) for the criteria the amendment changed")
                return errs
            task = ("Task (WRITE mode): create independent, executable tests from @job/spec.md, following the repository's test layout, "
                    "commit them, and write @job/test-agent.md (under 'Execution results' write 'not yet executed against the "
                    "implementation'). The implementation does not exist yet in your workspace; derive expectations from the spec only. "
                    "Map every AC id to a named test under '## Coverage' and fill '## Scenario coverage' (one line per scenario class). "
                    "If the spec says 'User-facing: yes', also write @job/browser-plan.json as described in your instructions. "
                    "Read @job/repository-profile.md and @job/standards.md first.") if delta is None else (
                    "Task (WRITE mode, AMENDMENT %d): the specification changed after you wrote the tests. Read the revised @job/spec.md and "
                    "the previous version @job/spec-before-amendment-%d.md. Update your own tests in this workspace: change or remove tests of "
                    "criteria that changed, add tests for new criteria and scenarios, keep the rest. Commit, then rewrite @job/test-agent.md "
                    "so '## Coverage' maps EVERY current AC id to a named test and '## Scenario coverage' is complete (under 'Execution results' "
                    "write 'not yet executed against the implementation'). If the spec says 'User-facing: yes', update @job/browser-plan.json too. "
                    "Never edit pre-existing tests." % (delta["n"], delta["n"]))
            try:
                self._run_agent(jid, "test_agent", self._header(jid, task), tests, ["test-agent.md", "browser-plan.json"],
                                [("test-agent.md", "testagent")], ws_write="tests", protected=base_tests, post_check=check,
                                label=None if delta is None else "test_agent-amend%d" % delta["n"])
            except Exception as e:
                errors["test_agent"] = e

        self._set(jid, stage="implement")
        threads = []
        if delta is not None or not self._builder_done(jid):
            threads.append(threading.Thread(target=builder))
        else:
            self._agent_status(jid, "builder", "completed")
        if delta is not None or not self._tests_done(jid):
            threads.append(threading.Thread(target=tester))
        else:
            self._agent_status(jid, "test_agent", "completed")
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        if any(isinstance(e, Cancelled) for e in errors.values()):
            raise next(e for e in errors.values() if isinstance(e, Cancelled))
        if errors:
            raise AgentFailed("; ".join("%s: %s" % (k, v) for k, v in errors.items()))
        meta = self.meta(jid)  # fresh: the amendment code path may have updated it while the agents worked
        meta["test_files"] = [p for _, p in gitops.changed_files(tests, meta["base_commit"])]
        self.save_meta(jid, meta)
        if not gitops.is_ancestor(build, "factory/%s-tests" % jid, "HEAD"):
            ok, msg = gitops.merge(build, "factory/%s-tests" % jid, "factory: add Test Agent tests (%s)" % jid)
            if not ok:
                raise Escalate("Builder and Test Agent changes conflict: %s" % msg)

    # -- review round -----------------------------------------------------------------------------
    def _required_reviews(self, jid, n):
        path = self.jf(jid, "round-%d" % n, "required.json")
        data = _read_json(path)
        if data:
            return data["required"]
        meta, build = self.meta(jid), self._ensure_ws(jid, "build")
        spec_ui = bool(re.search(r"^User-facing:\s*yes\s*$", _read_text(self.jf(jid, "spec.md")), re.I | re.M))
        diff_ui = any(p.lower().endswith(UI_SUFFIX) for _, p in gitops.changed_files(build, meta["base_commit"]))
        required = ["security", "qa", "code"] + (["ux", "ui"] if (spec_ui or diff_ui) else [])
        _write_json(path, {"required": required, "user_facing": spec_ui or diff_ui, "reason": {"spec": spec_ui, "diff": diff_ui}})
        return required

    def _round_complete(self, jid, n):
        rd = self.jf(jid, "round-%d" % n)
        req = _read_json(os.path.join(rd, "required.json"))
        browser = _read_json(os.path.join(rd, "browser-check.json"), {})
        return bool(req) and all(not validate_file(os.path.join(rd, "review-%s.md" % k), "review") for k in req["required"]) \
            and os.path.exists(os.path.join(rd, "test-execution.json")) and os.path.exists(os.path.join(rd, "test-agent-run.json")) \
            and bool(browser) and browser.get("overall") != "unavailable"  # 'unavailable' is re-tried on resume

    def _test_agent_execute(self, jid, n):
        marker = self.jf(jid, "round-%d" % n, "test-agent-run.json")
        if os.path.exists(marker):
            return
        build, meta = self._ensure_ws(jid, "build"), self.meta(jid)
        before = self._evidence_count(jid, "test_agent")
        head_before = gitops.head(build)

        user_facing = bool((_read_json(self.jf(jid, "round-%d" % n, "required.json"), {}) or {}).get("user_facing"))

        def check():
            errs = self._git_clean_check(build)
            if self._evidence_count(jid, "test_agent") <= before:
                errs.append("no command was actually run: execute your tests with the run action and report real exit codes")
            changed = gitops.changed_files(build, head_before) if gitops.head(build) != head_before else []
            errs += ["you may only change test files; you changed '%s'" % p for _, p in changed if not is_test_path(p)]
            errs += self._testagent_errors(jid, user_facing)
            return errs
        self._set(jid, stage="test_execution")
        self._run_agent(jid, "test_agent", self._header(jid, (
            "Task (EXECUTE mode, round %d): your tests are now merged with the Builder's implementation in this workspace. Run them "
            "(and the repository's relevant suites) with the run action, record the real commands, exit codes and results under "
            "'Execution results' in @job/test-agent.md, and list gaps. If a test of yours is wrong, fix it (never weaken, skip or "
            "delete tests to make them pass; if the implementation is wrong, report it as a finding for the Builder instead). "
            "Keep '## Coverage' (every AC id mapped to a named test) and '## Scenario coverage' complete. %s"
            "If @job/round-%d/consolidated-findings.md or earlier round files exist, read them and address findings about tests "
            "and about the browser plan (e.g. a wrong selector in a journey).") % (
            n, "This change is user-facing: @job/browser-plan.json is required (create or correct it; the Orchestrator runs it "
                "after your report and writes @job/round-%d/browser-check.md). " % n if user_facing else "", n - 1)),
            build, ["test-agent.md", "browser-plan.json"], [("test-agent.md", "testagent")], ws_write="tests",
            protected=self._base_test_files(jid), post_check=check, label="test_agent-r%d" % n)
        _write_json(marker, {"completed_at": now(), "head": gitops.head(build)})

    def _browser_check(self, jid, n):
        """Run the browser plan against the app started from the merged branch (user-facing changes only)."""
        rd = self.jf(jid, "round-%d" % n)
        path = os.path.join(rd, "browser-check.json")
        existing = _read_json(path)
        if existing and existing.get("overall") != "unavailable":
            return existing
        required = _read_json(os.path.join(rd, "required.json"), {}) or {}
        cfg = browser_check.settings(self.runtime)
        if not required.get("user_facing"):
            result = {"overall": "not_required", "reason": "no user-facing change", "findings": []}
        elif not cfg.get("enabled"):
            result = {"overall": "unavailable", "findings": [],
                      "reason": "browser verification is switched off in runtime.yaml (browser.enabled: false)"}
        else:
            self._set(jid, stage="browser_check", browser_check="running")
            result = browser_check.run(self.jf(jid, "browser-plan.json"), _read_text(self.jf(jid, "spec.md")),
                                       self._ensure_ws(jid, "build"), os.path.join(rd, "browser"),
                                       _read_json(self.jf(jid, "facts.json"), {}) or {}, cfg, log=lambda m: self.log("%s: %s" % (jid, m)))
        result["finished_at"] = now()
        _write_json(path, result)
        _write_text(os.path.join(rd, "browser-check.md"), browser_check.render_markdown(result, n))
        self._set(jid, browser_check=result["overall"])
        return result

    def _test_execution(self, jid, n, label=None):
        name = label or "round-%d" % n
        path = self.jf(jid, name, "test-execution.json") if not label else self.jf(jid, "%s-test-execution.json" % label)
        if os.path.exists(path):
            return _read_json(path)
        self._set(jid, stage="test_execution", test_execution="running")
        build = self._ensure_ws(jid, "build")
        verify = (_read_json(self.jf(jid, "verify-commands.json"), {}) or {}).get("commands", [])
        baseline = {(b["command"], b["cwd"]): b for b in _read_json(self.jf(jid, "baseline.json"), [])}
        rows = []
        for c in verify:
            r = self._run_verify(jid, c, build)
            base_row = baseline.get((c["command"], c["cwd"]))
            base_exit = base_row["exit_code"] if base_row else None
            if r["exit_code"] == 0:
                status = "passed"
            elif r["timed_out"]:
                status = "timeout"
            elif base_exit not in (None, 0):
                status = "preexisting_failure"
            else:
                status = "failed"
            rows.append({"kind": c["kind"], "command": c["command"], "cwd": c["cwd"], "source": c.get("source"),
                         "exit_code": r["exit_code"], "baseline_exit_code": base_exit, "status": status,
                         "duration": r["duration"], "counts": testcounts.parse(r["output"]), "output_tail": r["output"][-2000:]})
        integrity = self._integrity_violations(jid)
        failing = [r for r in rows if r["status"] in ("failed", "timeout")]
        overall = "no_commands" if not rows else ("failed" if failing or integrity else "passed")
        result = {"round": label or n, "head": gitops.head(build), "overall": overall, "commands": rows,
                  "integrity_violations": integrity, "finished_at": now()}
        _write_json(path, result)
        self._set(jid, test_execution=overall)
        return result

    def _reviewer_task(self, jid, n, key):
        base = self.meta(jid)["base_commit"]
        prior = "" if n == 1 else "Earlier rounds exist (@job/round-%d/ ...): check whether their findings were really fixed.\n" % (n - 1)
        return self._header(jid, (
            "Task: review round %d as the %s reviewer; write @job/round-%d/review-%s.md (first line 'VERDICT: PASS' or "
            "'VERDICT: CHANGES').\nRead @job/repository-profile.md, @job/standards.md, @job/spec.md, @job/build.md, @job/test-agent.md and "
            "@job/round-%d/test-execution.json. For a user-facing change also read @job/round-%d/browser-check.md (real-browser results: "
            "phone and desktop screenshots in @job/round-%d/browser/, overflow, console, network, accessibility, keyboard, journeys). "
            "See the change with `git diff %s...HEAD` (HEAD is the feature branch with tests merged). "
            "Do not modify application code.\n%s") % (n, key, n, key, n, n, n, base[:10], prior))

    def _review_round(self, jid, n):
        rd = self.jf(jid, "round-%d" % n)
        os.makedirs(rd, exist_ok=True)
        required = self._required_reviews(jid, n)
        build = self._ensure_ws(jid, "build")
        status = {k: ("pending" if k in required else "not_required") for k in REVIEW_KEYS}
        self._set(jid, stage="review", round=n, reviews=dict(status))
        results, errors = {}, {}
        head_before, tracked_before = gitops.head(build), gitops.dirty_files(build, untracked=False)

        def work(key):
            path = os.path.join(rd, "review-%s.md" % key)
            try:
                if validate_file(path, "review"):
                    self._run_agent(jid, REVIEW_ROLE[key], self._reviewer_task(jid, n, key), build,
                                    ["round-%d/review-%s.md" % (n, key)], [("round-%d/review-%s.md" % (n, key), "review")],
                                    label="%s-r%d" % (REVIEW_ROLE[key], n))
                else:
                    self._agent_status(jid, REVIEW_ROLE[key], "completed")
                v = verdict_of(_read_text(path))
                results[key] = v
                self.board.patch(jid, lambda j: j["reviews"].__setitem__(key, v))
            except Exception as e:
                errors[key] = e

        threads = [threading.Thread(target=work, args=(k,)) for k in required]
        for t in threads:
            t.start()
        for t in threads:  # WAIT FOR ALL: never act on a partial round
            t.join()
        if any(isinstance(e, Cancelled) for e in errors.values()):
            raise next(e for e in errors.values() if isinstance(e, Cancelled))
        if gitops.head(build) != head_before or gitops.dirty_files(build, untracked=False) != tracked_before:
            gitops.git(build, "reset", "--hard", head_before)
            self.board.patch(jid, lambda j: j["warnings"].append("round %d: a reviewer modified tracked files; changes were reverted" % n))
        missing = [k for k in required if k in errors or results.get(k) not in ("PASS", "CHANGES")]
        if missing:
            raise Escalate("round %d incomplete (never treated as PASS): %s" % (n, "; ".join(
                "%s: %s" % (k, errors.get(k, "no valid report")) for k in missing)))

    def _round_result(self, jid, n):
        rd = self.jf(jid, "round-%d" % n)
        required = _read_json(os.path.join(rd, "required.json"))["required"]
        verdicts = {k: verdict_of(_read_text(os.path.join(rd, "review-%s.md" % k))) for k in required}
        te = dict(_read_json(os.path.join(rd, "test-execution.json"), {}) or {})
        te["browser"] = _read_json(os.path.join(rd, "browser-check.json"), {"overall": "not_required"}) or {"overall": "not_required"}
        return verdicts, te

    def _round_ok(self, verdicts, te):
        return (all(v == "PASS" for v in verdicts.values()) and te.get("overall") in ("passed", "no_commands")
                and (te.get("browser") or {}).get("overall") in ("passed", "not_required"))

    def _consolidate(self, jid, n, verdicts, te):
        rd = self.jf(jid, "round-%d" % n)
        parts = ["# Round %d consolidated findings (written by the Orchestrator)\n" % n]
        for key, v in verdicts.items():
            if v == "CHANGES":
                body = _read_text(os.path.join(rd, "review-%s.md" % key)).split("\n", 1)[-1].strip()
                parts.append("## %s review: CHANGES (source: @job/round-%d/review-%s.md)\n\n%s\n" % (key, n, key, body))
        bad = [r for r in te.get("commands", []) if r["status"] in ("failed", "timeout")]
        if bad:
            parts.append("## Test execution failures (source: @job/round-%d/test-execution.json)\n" % n)
            for r in bad:
                parts.append("### [HIGH] `%s` %s (exit %s)\n```\n%s\n```\n" % (r["command"], r["status"], r["exit_code"], r["output_tail"][-1200:]))
        if te.get("integrity_violations"):
            parts.append("## Test integrity violations\nExisting tests must never be modified or deleted:\n" +
                         "\n".join("- " + v for v in te["integrity_violations"]) + "\n")
        browser = browser_check.consolidated_lines(te.get("browser") or {})
        if browser:
            parts.append("## Browser verification failures (source: @job/round-%d/browser-check.md, screenshots in round-%d/browser/)\n" % (n, n))
            parts += browser
        _write_text(os.path.join(rd, "consolidated-findings.md"), "\n".join(parts))

    def _rework(self, jid, n):
        rd = self.jf(jid, "round-%d" % n)
        marker = os.path.join(rd, "rework-complete.json")
        if os.path.exists(marker):
            return
        build, meta = self._ensure_ws(jid, "build"), self.meta(jid)
        verdicts, te = self._round_result(jid, n)
        self._consolidate(jid, n, verdicts, te)
        head_before, build_md = gitops.head(build), _read_text(self.jf(jid, "build.md"))
        extra = " Also read @job/round-%d/human-rework.md (instructions from a human)." % n if os.path.exists(os.path.join(rd, "human-rework.md")) else ""
        self._set(jid, stage="rework")

        def check():
            errs = self._git_clean_check(build)
            if gitops.head(build) == head_before and _read_text(self.jf(jid, "build.md")) == build_md:
                errs.append("nothing changed: commit fixes, or explain in build.md why a finding is not valid")
            return errs
        self._run_agent(jid, "builder", self._header(jid, (
            "Task (REWORK, round %d): read @job/round-%d/consolidated-findings.md and fix every finding in the application code "
            "(you cannot edit test files; if a finding is about tests or the tests contradict the spec, say so in build.md). "
            "Re-run the validations, commit, and append a 'Round %d rework' section to @job/build.md.%s") % (n, n, n, extra)),
            build, ["build.md"], [("build.md", "build")], ws_write="any",
            protected=self._base_test_files(jid) | set(meta.get("test_files", [])), post_check=check, label="builder-rework-r%d" % n)
        _write_json(marker, {"completed_at": now(), "head": gitops.head(build)})

    # -- approval + merge -------------------------------------------------------------------------------------
    def _decision(self, jid):
        if validate_file(self.jf(jid, "decision.md"), "decision"):
            return None
        return _read_text(self.jf(jid, "decision.md")).strip().splitlines()[0].strip()

    def _approval(self, jid, n):
        if self._decision(jid) is None:
            self._set(jid, stage="approval")
            self._run_agent(jid, "approver", self._header(jid, (
                "Task: write @job/decision.md (first line exactly APPROVE or ESCALATE, then '## Reason').\nInspect @job/repository-profile.md, "
                "@job/standards.md, @job/spec.md, @job/build.md, @job/test-agent.md, every @job/round-*/ folder (reviews, "
                "test-execution.json, consolidated findings), @job/evidence.jsonl and the real diff (`git diff %s...HEAD`). "
                "Do not trust summaries: verify. The final round is round %d.") % (self.meta(jid)["base_commit"][:10], n)),
                self._ensure_ws(jid, "build"), ["decision.md"], [("decision.md", "decision")])
        decision = self._decision(jid)
        self._set(jid, decision=decision)
        verdicts, te = self._round_result(jid, n)
        if decision != "APPROVE":
            raise Escalate("Approver escalated: %s" % _first_reason(self.jf(jid, "decision.md")))
        if not self._round_ok(verdicts, te):
            raise Escalate("Approver said APPROVE but the final round has unresolved CHANGES or failing validation")
        if te.get("integrity_violations"):
            raise Escalate("existing tests were modified or deleted: " + "; ".join(te["integrity_violations"]))
        self._checkpoint(jid)  # a change requested while the approver worked must not be delivered unapplied
        self._deliver(jid)

    def _deliver(self, jid, human=False):
        """Hand an approved job over: open a pull request, or merge locally (runtime.yaml delivery.mode)."""
        try:
            cfg = delivery.settings(self.runtime)
        except delivery.DeliveryError as e:
            raise FactoryError(str(e))
        if cfg["mode"] == "pull_request":
            self._open_pr(jid, cfg, human)
        else:
            self._merge(jid, human)

    def _check_approved(self, jid, human, action):
        meta = self.meta(jid)
        if not human and self._decision(jid) != "APPROVE":
            raise FactoryError("refusing to %s without an APPROVE decision" % action)
        if human and not meta.get("human_approved"):
            raise FactoryError("refusing to %s without recorded human approval" % action)
        return meta

    def _sync_base(self, jid, meta):
        """If the base branch moved since the job started, merge it into the feature branch and re-validate."""
        repo, base = meta["repository_path"], meta["base_branch"]
        build = self._ensure_ws(jid, "build")
        if gitops.head(repo, base) != meta.get("synced_base_commit", meta["base_commit"]):
            ok, msg = gitops.merge(build, base, "factory: sync with %s" % base)
            if not ok:
                raise Escalate("base branch '%s' moved and merging it into the feature branch conflicts: %s" % (base, msg))
            te = self._test_execution(jid, 0, label="sync-%s" % gitops.head(build)[:8])
            if te["overall"] == "failed":
                raise Escalate("validation fails after syncing with the updated '%s' (see sync-*-test-execution.json)" % base)
            meta["synced_base_commit"] = gitops.head(repo, base)
            self.save_meta(jid, meta)

    def _release_workspaces(self, jid, repo):
        for name in ("tests", "base", "build"):
            if os.path.isdir(self.ws(jid, name)):
                gitops.remove_worktree(repo, self.ws(jid, name))

    def _merge(self, jid, human=False):
        meta = self._check_approved(jid, human, "merge")
        repo, base, branch = meta["repository_path"], meta["base_branch"], "factory/" + jid
        self._set(jid, stage="merging")
        self._sync_base(jid, meta)
        if gitops.current_branch(repo) != base or gitops.dirty_files(repo, untracked=False):
            raise Escalate("ready to merge, but the target checkout is not on '%s' with a clean tree; fix that, then run: factory approve %s" % (base, jid))
        ok, msg = gitops.merge(repo, branch, "factory: %s (%s)" % (meta["feature"][:60], jid), no_ff=True)
        if not ok:
            raise Escalate("merge into '%s' failed and was aborted: %s" % (base, msg))
        self._set(jid, stage="merged", status="completed", reason="")
        self._backlog_done(jid)
        self._release_workspaces(jid, repo)
        self.log("%s: merged into %s" % (jid, base))
        self.floor.event("artifact", "Merged into %s: %s" % (base, _first_line(meta["feature"])))

    def _pr_description(self, jid, meta):
        rounds = sorted(int(m.group(1)) for d in os.listdir(self.jdir(jid)) for m in [re.match(r"^round-(\d+)$", d)] if m)
        last = rounds[-1] if rounds else 0
        history = self._history(jid, last + 1) if last else []
        verdicts, te = self._round_result(jid, last) if last else ({}, {})
        acs = [ln.strip().lstrip("-* ").strip() for ln in validators.section(_read_text(self.jf(jid, "spec.md")), "Acceptance criteria").splitlines()
               if re.match(r"^\s*[-*]?\s*\**AC-\d+", ln)]
        return delivery.pr_body(meta, [a[:240] for a in acs[:20]], _first_reason(self.jf(jid, "decision.md")), history,
                                te.get("overall", "n/a"), (te.get("browser") or {}).get("overall", "n/a"), meta.get("human_approved"))

    def _open_pr(self, jid, cfg, human=False):
        meta = self._check_approved(jid, human, "open a pull request")
        repo, base, branch = meta["repository_path"], meta["base_branch"], "factory/" + jid
        self._set(jid, stage="opening-pr")
        problem = delivery.preflight(repo, cfg)
        if problem:
            raise Escalate("approved and ready, but a pull request cannot be opened: %s. Branch %s is complete and unpushed; fix that, then run: "
                           "factory approve %s (or push the branch and open the pull request yourself)" % (problem, branch, jid))
        self._sync_base(jid, meta)
        body_file = self.jf(jid, "pr-body.md")
        _write_text(body_file, self._pr_description(jid, meta))
        try:
            url = delivery.open_pull_request(cfg, repo, base, branch, delivery.pr_title(meta["feature"]), body_file)
        except delivery.DeliveryError as e:
            raise Escalate("%s. Branch %s is intact; fix that, then run: factory approve %s" % (e, branch, jid))
        meta["pull_request"] = {"url": url, "opened_at": now(), "remote": cfg["remote"], "base": base, "draft": cfg["draft"]}
        self.save_meta(jid, meta)
        self._set(jid, stage="pr-opened", status="completed", reason="", pr_url=url)
        self._backlog_done(jid)
        self._release_workspaces(jid, repo)
        self.log("%s: pull request opened: %s" % (jid, url))
        self.floor.event("artifact", "Pull request opened for %s: %s" % (_first_line(meta["feature"]), url))

    # -- questions for a human (core/questions.py): the spec's open questions, and decisions for jobs that need a person ------
    def question_mode(self):
        mode = str((self.runtime.get("questions") or {}).get("mode", "assume")).strip().lower()
        if mode not in ("assume", "ask"):
            raise FactoryError("questions.mode must be 'assume' or 'ask', not '%s'" % mode)
        return mode

    def questions(self, jid):
        return questions.Questions(self.jf(jid, "questions.json"))

    def _sync_questions_board(self, jid):
        self._set(jid, questions=self.questions(jid).summary())

    def _collect_questions(self, jid):
        """Record what the Spec Writer left under '## Open questions'. Asked once: a question already recorded is not asked again."""
        found = questions.parse_open_questions(_read_text(self.jf(jid, "spec.md")))
        new = self.questions(jid).add_many(found, blocking=self.question_mode() == "ask") if found else []
        if new:
            self.log("%s: %d open question(s) for a human: %s" % (jid, len(new), ", ".join(q["id"] for q in new)))
        if new or found:
            self._sync_questions_board(jid)

    def _await_answers(self, jid):
        """questions.mode: ask: do not start building until every blocking question has an answer."""
        waiting = self.questions(jid).open_blocking()
        if waiting:
            raise NeedAnswer("%d question(s) need an answer before the build starts: %s. Answer them on the dashboard (Needs you), or: "
                             "factory answer %s %s \"<answer>\" (add --default to keep the spec's assumption)"
                             % (len(waiting), "; ".join("%s %s" % (q["id"], q["text"][:90]) for q in waiting[:3]), jid, waiting[0]["id"]))

    def answer_question(self, ident, qid, answer=None, run=True):
        """Answer one of a job's open questions; no text (or None) keeps the spec's stated assumption.
        An answer is applied like an amendment (next stage boundary: spec revised, only the delta redone) but does not use up
        the amendment budget. If the job was waiting only for answers, or is not running, it continues now (run=False: the caller does).
        -> {"job", "item", "applied_now", "needs_run", "note"}"""
        jid, entry = self._resolve(ident)
        if jid is None:
            raise FactoryError("request %s has not started yet, so it has no questions" % ident)
        job = self.board.get(jid)
        if job["status"] in ("completed", "cancelled"):
            raise FactoryError("job %s is already %s: an answer can no longer change anything" % (jid, job["status"]))
        store = self.questions(jid)
        item = store.get(qid)
        if item is None:
            raise FactoryError("job %s has no question '%s' (see: factory questions %s)" % (jid, qid, jid))
        if item["status"] != "open":
            raise FactoryError("%s of job %s was already answered" % (qid, jid))
        text = (answer or "").strip()[:2000]
        number = None
        if text:
            number = self.amendments(jid).add("Answer to open question %s (%s): %s" % (qid, " ".join(item["text"].split()), text),
                                              self.amend_cap(), kind="answer")["n"]
        store.resolve(qid, text or None, number)
        if text:  # "keep the default" is not a person changing anything
            self._intervention("answer", jid, "%s: %s" % (qid, text))
        self._sync_questions_board(jid)
        if number:
            self._sync_amend_board(jid)
        res = {"job": self.board.get(jid), "item": store.get(qid), "applied_now": False, "needs_run": False,
               "note": "answer recorded; the running job applies it at its next stage boundary" if number and self.job_running(jid) else ""}
        if job["stage"] == "needs-answer":   # stopped for answers: continue only when the LAST blocking one is in, so all apply in one revision
            go = not store.open_blocking()
        else:                                # anything else that is not running continues for an answer that changes something
            go = number is not None
        if go and not self.job_running(jid):
            res["needs_run"] = True
            if run:
                try:
                    res["job"], res["applied_now"], res["needs_run"] = self.run_job(jid), True, False
                except FactoryError as e:  # another process picked the job up: it applies the answer at its next boundary
                    res["note"] = "recorded (%s)" % e
        return res

    def open_questions(self):
        """Every open question of every job that has not finished. For the dashboard and `factory questions`."""
        out = []
        for job in self.board.read()["jobs"]:
            if job["status"] in ("completed", "cancelled"):
                continue
            for q in self.questions(job["id"]).open():
                out.append(dict(q, job=job["id"], feature=job["feature"], job_stage=job["stage"]))
        return out

    def pending_decisions(self):
        """Jobs that are stopped and need a person to choose what happens next, with the actions that make sense for each."""
        out = []
        for job in self.board.read()["jobs"]:
            if job["status"] not in ("needs-human", "failed", "interrupted") or job["stage"] == "needs-answer":
                continue
            actions = ["resume", "amend", "cancel"]
            if job["status"] == "needs-human":
                actions = ["approve"] + (["rework"] if self._rounds(job["id"]) else []) + actions
            out.append({"job": job["id"], "feature": job["feature"], "status": job["status"], "stage": job["stage"],
                        "reason": job.get("reason") or job["status"], "actions": actions, "pr_url": job.get("pr_url")})
        return out

    # -- changing a request mid-way: amendments and cancel (core/amendments.py) --------------------------------------------
    def amend_cap(self):
        return max(1, int((self.runtime.get("amend") or {}).get("max_per_job", 2)))

    def _rounds(self, jid):
        return sorted(int(m.group(1)) for d in os.listdir(self.jdir(jid)) for m in [re.match(r"^round-(\d+)$", d)] if m)

    def _sync_amend_board(self, jid):
        self._set(jid, amendments=self.amendments(jid).summary())

    def _checkpoint(self, jid):
        """Called between stages, never inside an agent: honour a cancel request, then apply amendments recorded so far."""
        cancel = self.cancel_requested(jid)
        if cancel is not None:
            raise Cancelled(cancel.get("reason") or "cancelled by a human")
        if self.amendments(jid).unapplied():
            self._apply_amendments(jid)
            raise _Amended()  # the pipeline restarts; every step skips work that is still valid

    def _apply_amendments(self, jid):
        am = self.amendments(jid)
        while True:
            batch, items = am.claim_batch()
            if not items:
                return
            self.log("%s: applying amendment(s) %s" % (jid, ", ".join(str(i["n"]) for i in items)))
            self._apply_batch(jid, batch, items)
            am.mark_applied(batch)
            self._sync_amend_board(jid)

    def _apply_batch(self, jid, batch, items):
        """Revise the spec, redo only the delta of the build and the tests, and void the old review rounds and approval.
        Each step records itself in jobs/<id>/amendments/batch-N.json, so a crash part-way resumes instead of starting over."""
        state_path = self.jf(jid, "amendments", "batch-%d.json" % batch)
        state = _read_json(state_path, {}) or {}

        def save(**kw):
            state.update(kw)
            _write_json(state_path, state)
        self._set(jid, stage="amending")
        spec_path = self.jf(jid, "spec.md")
        if validate_file(spec_path, "spec"):  # no valid spec yet: nothing to revise; every agent's task now carries the amendment
            return
        meta, repo = self.meta(jid), self.meta(jid)["repository_path"]
        old_spec = self.jf(jid, "spec-before-amendment-%d.md" % batch)
        if not os.path.exists(old_spec):
            shutil.copyfile(spec_path, old_spec)
        if not state.get("spec_revised"):
            before, numbers = _read_text(old_spec).strip(), [i["n"] for i in items]

            def spec_check():
                text, errs = _read_text(spec_path), []
                if text.strip() == before:
                    errs.append("the spec is unchanged: apply the amendment to it")
                errs += ["record 'Amendment %d' under a '## Amendments' section of the spec, naming the criteria it changed, added or removed" % n
                         for n in numbers if not re.search(r"Amendment\s+%d\b" % n, text)]
                return errs
            self._run_agent(jid, "spec_writer", self._header(jid, (
                "Task (REVISE for AMENDMENT %d): the request changed after the spec was written (see the amendments above). The previous spec "
                "is saved as @job/spec-before-amendment-%d.md: read it, then rewrite @job/spec.md. Keep the id and wording of every acceptance "
                "criterion the amendment does not touch; change the ones it affects; give new criteria the next free AC id; drop withdrawn ones "
                "and say so. An amendment that is an 'Answer to open question Q-n' settles that question: take it out of '## Open questions' "
                "(write 'None' there if no question is left) and build the answer into the criteria. "
                "Keep the same required sections (Scenarios, Screens and User journeys too when User-facing: yes) and end with "
                "'## Amendments': one line per amendment, 'Amendment N: <what changed>. Changed: AC-x. Added: AC-y. Removed: none.'")),
                self._ensure_ws(jid, "base"), ["spec.md"], [("spec.md", "spec")], post_check=spec_check, label="spec_writer-amend%d" % batch)
            save(spec_revised=True)
        build_branch, tests_branch = "factory/" + jid, "factory/%s-tests" % jid
        has_work = any(gitops.branch_exists(repo, b) and gitops.commits_ahead(self._ensure_ws(jid, w), meta["base_commit"]) > 0
                       for b, w in ((build_branch, "build"), (tests_branch, "tests")))
        if has_work and not state.get("implemented"):
            if "build_head" not in state:  # the state the agents must change, recorded once so a resume judges against the same baseline
                save(build_head=gitops.head(self._ensure_ws(jid, "build")), tests_head=gitops.head(self._ensure_ws(jid, "tests")),
                     build_md=_read_text(self.jf(jid, "build.md")), report=_read_text(self.jf(jid, "test-agent.md")))
            self._do_implement(jid, delta={"n": batch, **{k: state[k] for k in ("build_head", "tests_head", "build_md", "report")}})
            save(implemented=True)
        if not state.get("rounds_reset"):
            last = (self._rounds(jid) or [0])[-1]
            if last:  # reviews and approval judged the old spec: they start again, with a fresh rework budget
                m = self.meta(jid)
                m["round_floor"], m["round_limit"] = last, last + int(self.runtime["max_review_rounds"])
                self.save_meta(jid, m)
            if os.path.exists(self.jf(jid, "decision.md")):
                os.replace(self.jf(jid, "decision.md"), self.jf(jid, "decision-before-amendment-%d.md" % batch))
            if last or os.path.exists(self.jf(jid, "decision-before-amendment-%d.md" % batch)):
                self._set(jid, decision="pending", test_execution="pending", browser_check="pending",
                          reviews={k: "pending" for k in REVIEW_KEYS})
            save(rounds_reset=True)

    def _late_amendments(self, jid):
        """The job was delivered before some amendments were picked up: say so instead of dropping them silently."""
        if (self.board.get(jid) or {}).get("status") != "completed":
            return
        n = self.amendments(jid).mark_not_applied("the job was delivered before this amendment was applied")
        if n:
            self.board.patch(jid, lambda j: j["warnings"].append(
                "%d amendment(s) arrived after delivery and were NOT applied: start a new request for them" % n))
        self._sync_amend_board(jid)

    def _untag_backlog(self, jid):
        with self._backlog_lock:
            text = _read_text(self.backlog_path)
            if "<!-- job:%s -->" % jid in text:
                _write_text(self.backlog_path, text.replace(" <!-- job:%s -->" % jid, ""))

    def _finalize_cancel(self, jid, reason):
        """Mark a job cancelled. Its branches, evidence and reports stay; only the working copies are released."""
        self._set(jid, stage="cancelled", status="cancelled", reason=("cancelled: " + (reason or "by a human"))[:600])
        self._untag_backlog(jid)  # the backlog item can be run again
        try:
            self._release_workspaces(jid, self.meta(jid)["repository_path"])
        except (gitops.GitError, OSError, FactoryError) as e:
            self.log("%s: could not remove the working copies: %s" % (jid, e))
        self.log("%s: cancelled (%s); branch factory/%s kept" % (jid, reason or "by a human", jid))

    def _resolve(self, ident):
        """A job id, or a queue request id such as q-003 -> (job id or None, queue request or None)."""
        if self.board.get(ident):
            return ident, None
        entry = next((e for e in self.queue.snapshot()[0] if e["id"] == ident), None)
        if entry:
            return entry.get("job"), entry
        raise FactoryError("unknown job or request '%s' (see: factory status)" % ident)

    def amend_job(self, ident, text, run=True):
        """Change the requirement of a job that has not been delivered. -> {"job", "item", "applied_now", "needs_run", "note"}.
        A running job applies it at its next stage boundary; a job that is not running is continued now (like `resume`),
        or, with run=False, only recorded and reported as needs_run so the caller can continue it (the dashboard does, in the background)."""
        jid, entry = self._resolve(ident)
        cap = self.amend_cap()
        if jid is None:  # still waiting in the queue: nothing has run, so the request itself is edited
            try:
                item = self.queue.amend(entry["id"], text, cap)
            except (amendments.AmendError, QueueFull) as e:
                raise FactoryError(str(e))
            self._intervention("amend", entry["id"], text)
            return {"job": None, "item": item, "applied_now": True, "needs_run": False,
                    "note": "the request is still queued; it will start with the amended requirement"}
        job = self.board.get(jid)
        if job["status"] == "cancelled":
            raise FactoryError("job %s was cancelled; submit a new request" % jid)
        if job["status"] == "completed":
            raise FactoryError("job %s is already delivered%s. Changing delivered work is a new request: submit it once the pull request is "
                               "merged or closed" % (jid, " (pull request %s)" % job["pr_url"] if job.get("pr_url") else ""))
        try:
            item = self.amendments(jid).add(text, cap)
        except amendments.AmendError as e:
            raise FactoryError(str(e))
        self._intervention("amend", jid, text)
        self._sync_amend_board(jid)
        if self.job_running(jid):
            return {"job": self.board.get(jid), "item": item, "applied_now": False, "needs_run": False,
                    "note": "recorded; the running job applies it at its next stage boundary (it is in '%s' now)" % job["stage"]}
        if not run:
            return {"job": self.board.get(jid), "item": item, "applied_now": False, "needs_run": True, "note": "recorded"}
        try:
            job = self.run_job(jid)
        except FactoryError as e:  # another process picked the job up in the meantime: it applies the amendment at its next boundary
            return {"job": self.board.get(jid), "item": item, "applied_now": False, "needs_run": False, "note": "recorded (%s)" % e}
        return {"job": job, "item": item, "applied_now": True, "needs_run": False, "note": ""}

    def cancel_job(self, ident, reason=""):
        """Stop a job that has not been delivered. A running job stops within one model step. -> {"job", "stopped", "note"}"""
        jid, entry = self._resolve(ident)
        if jid is None:
            try:
                self.queue.cancel(entry["id"], reason)
            except amendments.AmendError as e:
                raise FactoryError(str(e))
            self._intervention("cancel", entry["id"], reason)
            return {"job": None, "stopped": True, "note": "the queued request was removed"}
        job = self.board.get(jid)
        if job["status"] == "completed":
            raise FactoryError("job %s is already delivered%s; close the pull request by hand" % (
                jid, " (pull request %s)" % job["pr_url"] if job.get("pr_url") else ""))
        if job["status"] == "cancelled":
            return {"job": job, "stopped": True, "note": "already cancelled"}
        amendments.request_cancel(self.jf(jid, "cancel.json"), reason)
        self._intervention("cancel", jid, reason)
        if self.job_running(jid):
            return {"job": job, "stopped": False, "note": "cancel requested; the job stops within one model step"}
        self._finalize_cancel(jid, reason)
        return {"job": self.board.get(jid), "stopped": True, "note": ""}

    # -- driving a job -------------------------------------------------------------------------------------------
    def _lock(self, jid):
        path = self.jf(jid, ".lock")
        try:
            pid = int(_read_text(path).strip() or 0)
        except ValueError:
            pid = 0
        if pid and pid != os.getpid() and _pid_alive(pid):
            raise FactoryError("job %s is already being run by process %d" % (jid, pid))
        _write_text(path, str(os.getpid()))
        return path

    # -- periodic status report (factory/status.json + status.md; see core/status_report.py) ------------------------
    def report_now(self):
        """Write the status report once, and hand the same numbers to Factory Floor. Never raises: reporting must not break a job."""
        try:
            rep = status_report.write(self)
        except Exception as e:  # noqa: BLE001
            self.log("status report failed: %s" % e)
            return None
        self.floor.beat(rep)  # never raises either
        return rep

    def _heartbeat_start(self):
        """Start the report timer (or count one more user of it). It runs outside every agent loop. Long-lived processes
        (`factory dashboard`, `factory worker`) hold it for their whole life, so Factory Floor gets a heartbeat even while idle."""
        cfg, fcfg = status_report.settings(self.runtime), self.floor.cfg()
        intervals = ([cfg["interval_seconds"]] if cfg["enabled"] else []) + ([fcfg["interval_seconds"]] if fcfg["mode"] in ("live", "dry-run") else [])
        if not intervals:
            return
        interval = min(intervals)
        with self._hb["guard"]:
            self._hb["depth"] += 1
            if self._hb["depth"] > 1:
                return
            stop = self._hb["stop"] = threading.Event()

            def beat():
                self.report_now()
                while not stop.wait(interval):
                    self.report_now()
            self._hb["thread"] = threading.Thread(target=beat, name="status-report", daemon=True)
            self._hb["thread"].start()

    def _heartbeat_stop(self):
        with self._hb["guard"]:
            if self._hb["depth"] == 0:
                return
            self._hb["depth"] -= 1
            if self._hb["depth"] > 0:
                return
            self._hb["stop"].set()
            thread = self._hb["thread"]
        thread.join(timeout=15)
        self.report_now()  # the last word: final state of this run
        self.floor.drain(timeout=8)  # let it leave before a short-lived process exits

    # -- Factory Floor: people's actions, artifacts and the end of the run (core/floor_report.py) ----------------------
    def _intervention(self, kind, jid, detail=""):
        """A person did something (approve, send back, amend, answer, resume, cancel): log it, and tell Factory Floor."""
        try:
            floor_report.record_intervention(self.fdir, kind, jid, detail)
            self.floor.event("human_intervention", "%s %s%s" % (kind, jid, (": " + " ".join(detail.split())[:120]) if detail else ""))
        except Exception as e:  # noqa: BLE001  keeping count must never block the action
            self.log("could not record the intervention: %s" % e)

    def finish_factory(self, message="", force=False):
        """The run is over: send `done` to Factory Floor. Your FIRST done fixes your finish time, so this is only ever
        called by a person, and it refuses while work is still open (unless `force`). -> {"sent", "http", "error", "message"}"""
        jobs = [j for j in self.board.read()["jobs"] if j["status"] != "cancelled"]
        open_jobs = [j["id"] for j in jobs if j["status"] in ("in_progress", "needs-human", "failed", "interrupted")]
        queued = self.queue.waiting()
        if not force:
            if open_jobs:
                raise FactoryError("not finished: %s still open. Finish or cancel them first (or use --force)" % ", ".join(open_jobs[:4]))
            if queued:
                raise FactoryError("not finished: %d request(s) still queued (cancel them, or use --force)" % queued)
            if not any(j["status"] == "completed" for j in jobs):
                raise FactoryError("not finished: nothing has been delivered yet (use --force to report done anyway)")
        return self.floor.finish(message)

    def run_job(self, jid):
        lock = self._lock(jid)
        self._heartbeat_start()
        try:
            self._set(jid, status="in_progress", reason="")
            while True:
                try:
                    self._pipeline(jid)
                    break
                except _Amended:
                    self.log("%s: amendment applied; continuing from the revised spec" % jid)
            self._late_amendments(jid)
        except Cancelled as e:
            self._finalize_cancel(jid, str(e))
        except NeedAnswer as e:
            self.log("%s: waiting for answers: %s" % (jid, e))
            self._set(jid, stage="needs-answer", status="needs-human", reason=str(e)[:600])
        except Escalate as e:
            self._needs_human(jid, str(e))
        except AgentFailed as e:
            self._needs_human(jid, "agent failure: %s" % e)
        except (FactoryError, gitops.GitError, ConfigError, OSError) as e:
            self.log("%s: FAILED: %s" % (jid, e))
            self._set(jid, stage="failed", status="failed", reason=str(e)[:400])
        finally:
            try:
                os.remove(lock)
            except OSError:
                pass
            self._heartbeat_stop()
        return self.board.get(jid)

    def _needs_human(self, jid, reason):
        self.log("%s: needs-human: %s" % (jid, reason))
        self._set(jid, stage="needs-human", status="needs-human", reason=reason[:600])

    def _pipeline(self, jid):
        # _checkpoint() sits between stages: a cancel request or an amendment is handled there, never mid-agent.
        self._checkpoint(jid)
        self._do_discovery(jid)
        self._checkpoint(jid)
        self._do_spec(jid)
        self._collect_questions(jid)
        self._await_answers(jid)
        self._checkpoint(jid)
        self._do_implement(jid)
        n = int(self.meta(jid).get("round_floor", 0)) + 1  # rounds before an amendment judged the old spec: they are not counted again
        while True:
            self._checkpoint(jid)
            limit = int(self.meta(jid)["round_limit"])
            self._set(jid, round=n, round_limit=limit, history=self._history(jid, n))
            if not self._round_complete(jid, n):
                os.makedirs(self.jf(jid, "round-%d" % n), exist_ok=True)
                self._required_reviews(jid, n)
                self._test_agent_execute(jid, n)
                self._checkpoint(jid)
                self._test_execution(jid, n)
                browser = self._browser_check(jid, n)
                if browser.get("overall") == "unavailable":
                    raise Escalate("round %d: browser verification of the user-facing change could not run, so it is NOT treated as passed "
                                   "(%s). Fix the environment then run: factory resume %s, or verify by hand and run: factory approve %s"
                                   % (n, browser.get("reason", "no reason given"), jid, jid))
                self._checkpoint(jid)
                self._review_round(jid, n)
                self._checkpoint(jid)  # reviews written, verdicts not acted on yet: an amendment now voids this round
            verdicts, te = self._round_result(jid, n)
            self._set(jid, reviews={**{k: "not_required" for k in REVIEW_KEYS}, **verdicts}, test_execution=te.get("overall", "pending"))
            rd = self.jf(jid, "round-%d" % n)
            human_note = os.path.exists(os.path.join(rd, "human-rework.md")) and not os.path.exists(os.path.join(rd, "rework-complete.json"))
            ok = self._round_ok(verdicts, te)
            if ok and not human_note:
                break
            if not ok and n >= limit:
                why = [k for k, v in verdicts.items() if v != "PASS"]
                if te.get("overall") not in ("passed", "no_commands"):
                    why.append("test execution %s" % te.get("overall", "?"))
                if (te.get("browser") or {}).get("overall") not in ("passed", "not_required"):
                    why.append("browser verification %s" % (te.get("browser") or {}).get("overall", "?"))
                raise Escalate("round %d still has unresolved findings (%s); %d-round limit reached" % (n, ", ".join(why), limit))
            self._checkpoint(jid)
            self._rework(jid, n)
            n += 1
        self._checkpoint(jid)
        self._approval(jid, n)

    def _history(self, jid, upto):
        out = []
        for i in range(1, upto):
            try:
                v, te = self._round_result(jid, i)
            except (TypeError, KeyError, OSError):
                continue
            out.append({"round": i, "reviews": v, "tests": te.get("overall")})
        return out

    # -- commands ------------------------------------------------------------------------------------------------------
    def run_feature(self, repo, feature, verify=None, backlog_item=None):
        jid = self.create_job(repo, feature, verify, backlog_item)
        return self.run_job(jid)

    def run_next(self, repo, verify=None):
        with self._backlog_lock:  # two processes must not both take the same backlog item
            item = self.backlog_next()
            if not item:
                raise FactoryError("backlog has no unchecked item")
            jid = self.create_job(repo, item, verify, backlog_item=item)
        return self.run_job(jid)

    # -- request queue (core/jobqueue.py): new requests while the factory is busy -------------------------------------
    def queue_limits(self):
        q = {"max_concurrent": 1, "max_queued": 20}
        q.update(self.runtime.get("queue") or {})
        return max(1, int(q["max_concurrent"])), max(1, int(q["max_queued"]))

    def has_capacity(self):
        """True if another job may start now without exceeding queue.max_concurrent."""
        return self.queue.active_count() < self.queue_limits()[0]

    def submit_request(self, repo, feature, verify=None):
        """Queue a request for a worker. Validated now (repository, models, delivery mode), so a bad request fails here, not later."""
        if not gitops.is_repo(repo):
            raise FactoryError("'%s' is not a git repository" % repo)
        self.registry.check(ROLES)
        try:
            delivery.settings(self.runtime)
            return self.queue.submit(gitops.toplevel(repo), feature, verify, self.queue_limits()[1])
        except delivery.DeliveryError as e:
            raise FactoryError(str(e))
        except QueueFull as e:
            raise FactoryError(str(e))

    def run_claimed(self, entry):
        """Run one request taken from the queue to its end (done, needs-human or failed)."""
        qid = entry["id"]
        try:
            jid = self.create_job(entry["repo"], entry["feature"], entry.get("verify"))
        except (FactoryError, ConfigError, gitops.GitError, OSError) as e:
            self.queue.finish(qid, "failed", str(e))
            self.log("request %s failed before a job was created: %s" % (qid, e))
            return None
        self.queue.attach_job(qid, jid)
        try:
            job = self.run_job(jid)
        except Exception as e:  # noqa: BLE001  (run_job handles the expected failures itself)
            self.queue.finish(qid, "failed", "unexpected error: %s" % e)
            raise
        self.queue.finish(qid, {"completed": "done", "needs-human": "needs-human", "cancelled": "cancelled"}.get(job["status"], "failed"),
                          job.get("reason") or "")
        return job

    def work_queue(self, watch=False, poll_seconds=5.0, on_job=None, stop=None):
        """Worker loop: run queued requests in order while capacity allows. Returns when the queue is empty (never, if `watch`),
        or when the `stop` event is set (checked between requests; a running job is not interrupted)."""
        ran = []
        while True:
            if stop is not None and stop.is_set():
                return ran
            entry = self.queue.claim(self.queue_limits()[0])
            if entry:
                job = self.run_claimed(entry)
                if job:
                    ran.append(job)
                    if on_job:
                        on_job(job)
                continue
            if not watch and self.queue.waiting() == 0:
                return ran
            if stop is not None:
                stop.wait(poll_seconds)
            else:
                time.sleep(poll_seconds)  # at the concurrency limit (another worker is busy) or watching for new requests

    def recover(self):
        """Reconcile board with reality after a crash/restart. Returns ids of interrupted jobs."""
        interrupted = []
        for job in self.board.read()["jobs"]:
            if job["status"] != "in_progress":
                continue
            jid = job["id"]
            lock_pid = _read_text(self.jf(jid, ".lock")).strip()
            if lock_pid.isdigit() and int(lock_pid) != os.getpid() and _pid_alive(int(lock_pid)):
                continue
            checks = {"repository_discovery": not validate_file(self.jf(jid, "repository-profile.md"), "profile"),
                      "spec_writer": not validate_file(self.jf(jid, "spec.md"), "spec"),
                      "builder": not validate_file(self.jf(jid, "build.md"), "build"),
                      "test_agent": not validate_file(self.jf(jid, "test-agent.md"), "testagent"),
                      "approver": not validate_file(self.jf(jid, "decision.md"), "decision")}
            self.board.patch(jid, lambda j: (
                j["agents"].update({r: ("completed" if ok else "pending") for r, ok in checks.items()}),
                j.update(status="interrupted", reason="factory stopped mid-run; continue with: factory resume %s" % jid)))
            interrupted.append(jid)
        return interrupted

    def resume(self, jid=None):
        ids = [jid] if jid else [j["id"] for j in self.board.read()["jobs"] if j["status"] in ("interrupted", "in_progress")]
        for i in ids:
            self._intervention("resume", i)
        return [self.run_job(i) for i in ids]

    def approve_job(self, jid):
        job = self.board.get(jid)
        if not job or job["stage"] != "needs-human":
            raise FactoryError("job %s is not waiting for a human (stage: %s)" % (jid, job and job["stage"]))
        if self.amendments(jid).unapplied():
            raise FactoryError("job %s has an amendment that is not applied yet, so what was reviewed is out of date. Apply it first: "
                               "factory resume %s (or cancel the job)" % (jid, jid))
        self._intervention("approve", jid)
        meta = self.meta(jid)
        meta["human_approved"] = {"at": now(), "by": os.environ.get("USERNAME") or os.environ.get("USER") or "unknown"}
        self.save_meta(jid, meta)
        lock = self._lock(jid)
        self._heartbeat_start()
        try:
            self._set(jid, status="in_progress", decision="APPROVE")
            self._deliver(jid, human=True)
        except (Escalate, FactoryError, gitops.GitError) as e:
            self._needs_human(jid, str(e))
        finally:
            try:
                os.remove(lock)
            except OSError:
                pass
            self._heartbeat_stop()
        return self.board.get(jid)

    def rework_job(self, jid, note):
        job = self.board.get(jid)
        if not job or job["stage"] != "needs-human":
            raise FactoryError("rework is only allowed for jobs in needs-human (job %s is %s)" % (jid, job and job["stage"]))
        meta = self.meta(jid)
        if meta["human_reworks"] >= int(self.runtime["max_human_reworks"]):
            raise FactoryError("this job already used its %s human rework requests" % self.runtime["max_human_reworks"])
        rounds = sorted(int(m.group(1)) for d in os.listdir(self.jdir(jid)) for m in [re.match(r"^round-(\d+)$", d)] if m)
        if not rounds:
            raise FactoryError("job %s has not reached review yet; use `factory resume %s`" % (jid, jid))
        self._intervention("send-back", jid, note)
        last = rounds[-1]
        meta["human_reworks"] += 1
        meta["round_limit"] = max(meta["round_limit"], last) + int(self.runtime["max_review_rounds"])
        self.save_meta(jid, meta)
        _write_text(self.jf(jid, "round-%d" % last, "human-rework.md"), "# Human rework request\n\n%s\n" % note)
        try:
            os.remove(self.jf(jid, "round-%d" % last, "rework-complete.json"))
        except OSError:
            pass
        if os.path.exists(self.jf(jid, "decision.md")):
            os.replace(self.jf(jid, "decision.md"), self.jf(jid, "decision-before-rework-%d.md" % meta["human_reworks"]))
        self._set(jid, decision="pending", status="in_progress", reason="")
        return self.run_job(jid)


def _first_line(text):
    return " ".join((text or "").strip().split("\n")[0].split())[:100]


def _read_json_line(line):
    try:
        return json.loads(line)
    except ValueError:
        return None


def _first_reason(path):
    lines = [l.strip() for l in _read_text(path).splitlines() if l.strip()]
    return cap(" ".join(lines[1:4]) if len(lines) > 1 else "see decision.md", 300)
