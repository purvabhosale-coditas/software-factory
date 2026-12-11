"""Delivery of an approved job: push its branch and open a pull request.

Only the Orchestrator calls this, and only after an APPROVE decision (or a recorded human approval).
The single push the factory ever makes is `factory/<job-id>` to the configured remote: never forced,
never a base branch (see gitops.push_branch). The pull request is opened with the GitHub CLI (`gh`),
which uses the credentials the person already has; the factory stores and sees none.

Nothing here depends on an AI vendor.
"""
import os
import re
import shlex
import shutil
import subprocess

from . import gitops

DEFAULTS = {"mode": "merge", "remote": "origin", "draft": False, "gh_command": "gh", "timeout_seconds": 180}
MODES = ("merge", "pull_request")


class DeliveryError(Exception):
    pass


def settings(runtime):
    cfg = dict(DEFAULTS)
    cfg.update(runtime.get("delivery") or {})
    cfg["mode"] = str(cfg["mode"]).strip().lower().replace("-", "_")
    if cfg["mode"] not in MODES:
        raise DeliveryError("runtime.yaml delivery.mode must be one of %s (got '%s')" % (", ".join(MODES), cfg["mode"]))
    cmd = cfg["gh_command"]
    cfg["gh_argv"] = list(cmd) if isinstance(cmd, (list, tuple)) else shlex.split(str(cmd), posix=(os.name != "nt"))
    cfg["draft"] = str(cfg["draft"]).strip().lower() in ("true", "1", "yes")
    cfg["timeout_seconds"] = int(cfg["timeout_seconds"])
    return cfg


def preflight(repo, cfg):
    """Why a pull request cannot be opened right now, or None. Checked before anything is pushed."""
    if not gitops.remote_url(repo, cfg["remote"]):
        return ("the repository has no git remote named '%s' (set delivery.remote in runtime.yaml, or add the remote)" % cfg["remote"])
    if not shutil.which(cfg["gh_argv"][0]):
        return "the GitHub CLI ('%s') is not installed or not on PATH; install it and run 'gh auth login'" % cfg["gh_argv"][0]
    return None


def _gh(cfg, repo, *args):
    try:
        p = subprocess.run(cfg["gh_argv"] + list(args), cwd=repo, capture_output=True, text=True, errors="replace",
                           timeout=cfg["timeout_seconds"], env=dict(os.environ, GH_PROMPT_DISABLED="1", GIT_TERMINAL_PROMPT="0"))
    except subprocess.TimeoutExpired:
        raise DeliveryError("gh %s timed out after %ds" % (args[0] + " " + args[1] if len(args) > 1 else args[0], cfg["timeout_seconds"]))
    except OSError as e:
        raise DeliveryError("could not run the GitHub CLI: %s" % e)
    return p


def _url_in(text):
    found = re.findall(r"https?://\S+", text or "")
    return found[-1].rstrip(".,)") if found else None


def existing_pr(cfg, repo, branch):
    """URL of an already-open pull request for `branch` (makes a retry after a partial failure safe), or None."""
    p = _gh(cfg, repo, "pr", "view", branch, "--json", "url", "-q", ".url")
    return _url_in(p.stdout) if p.returncode == 0 else None


def open_pull_request(cfg, repo, base, branch, title, body_file):
    """Push `branch`, then open (or find) its pull request into `base`. Returns the PR URL."""
    ok, msg = gitops.push_branch(repo, cfg["remote"], branch, cfg["timeout_seconds"])
    if not ok:
        raise DeliveryError("pushing %s to '%s' failed: %s" % (branch, cfg["remote"], msg))
    url = existing_pr(cfg, repo, branch)
    if url:
        return url
    args = ["pr", "create", "--base", base, "--head", branch, "--title", title[:200], "--body-file", body_file]
    if cfg["draft"]:
        args.append("--draft")
    p = _gh(cfg, repo, *args)
    url = _url_in(p.stdout) if p.returncode == 0 else None
    if not url:
        raise DeliveryError("the branch was pushed but 'gh pr create' failed: %s" % (p.stderr or p.stdout).strip()[-400:])
    return url


def pr_title(feature):
    one_line = " ".join((feature or "").split())
    return one_line if len(one_line) <= 72 else one_line[:69].rstrip() + "..."


def pr_body(meta, spec_summary, decision_reason, rounds, tests, browser, human_approved):
    """Deterministic pull request description from the job's own evidence. Contains no secrets."""
    lines = ["## Summary", "", meta["feature"], "", "Built by the software factory, job `%s`, branch `factory/%s`." % (meta["id"], meta["id"]), ""]
    if spec_summary:
        lines += ["## Acceptance criteria", ""] + ["- " + s for s in spec_summary] + [""]
    lines += ["## Verification", ""]
    lines.append("- Test execution: **%s**" % tests)
    lines.append("- Browser verification: **%s**" % browser)
    for r in rounds:
        lines.append("- Round %s reviews: %s" % (r["round"], ", ".join("%s %s" % (k, v) for k, v in r["reviews"].items() if v != "not_required")))
    lines += ["", "## Approval", ""]
    if human_approved:
        lines.append("Approved by a human (`%s`) at %s after the automatic approver escalated or a check could not run." % (human_approved.get("by", "?"), human_approved.get("at", "?")))
    else:
        lines.append("Approved by the automatic approver.")
    if decision_reason:
        lines += ["", "> " + decision_reason.replace("\n", " ")[:600]]
    lines += ["", "## Reviewer note", "",
              "This change was written and reviewed by AI agents. The evidence log is `factory/jobs/%s/evidence.jsonl` in the factory workspace. "
              "A person should read the diff before merging." % meta["id"], ""]
    return "\n".join(lines)
