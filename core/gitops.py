"""Thin git helpers used by the orchestrator. Agents never call these.

The target repository's own working tree is never modified by agents: every job
works in separate git worktrees outside the repo, so pre-existing uncommitted user
changes are preserved. In `merge` delivery the only write to the target checkout is the final
`git merge --no-ff`, and only when that checkout is on the base branch and clean. In `pull_request`
delivery nothing in the checkout changes: the single permitted push sends one `factory/<job-id>` branch.
"""
import os
import subprocess


class GitError(Exception):
    pass


def git(cwd, *args, check=True):
    p = subprocess.run(["git", "-C", cwd] + list(args), capture_output=True, text=True, errors="replace",
                       env=dict(os.environ, GIT_TERMINAL_PROMPT="0"))
    if check and p.returncode != 0:
        raise GitError("git %s failed: %s" % (" ".join(args), (p.stderr or p.stdout).strip()[:400]))
    return p


def is_repo(path):
    return os.path.isdir(path) and git(path, "rev-parse", "--is-inside-work-tree", check=False).returncode == 0


def toplevel(path):
    return os.path.normpath(git(path, "rev-parse", "--show-toplevel").stdout.strip())


def current_branch(cwd):
    name = git(cwd, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    return None if name == "HEAD" else name


def head(cwd, ref="HEAD"):
    return git(cwd, "rev-parse", ref).stdout.strip()


def dirty_files(cwd, untracked=True):
    args = ["status", "--porcelain"] + ([] if untracked else ["--untracked-files=no"])
    return [l for l in git(cwd, *args).stdout.splitlines() if l.strip()]


def tracked_files(cwd):
    out = git(cwd, "ls-files", check=False)
    return [l for l in out.stdout.splitlines() if l] if out.returncode == 0 else []


def branch_exists(repo, branch):
    return git(repo, "show-ref", "--verify", "--quiet", "refs/heads/" + branch, check=False).returncode == 0


def add_worktree(repo, path, branch=None, start=None, detach=False):
    if os.path.isdir(path):
        return path
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if detach:
        git(repo, "worktree", "add", "--detach", path, start)
    elif branch_exists(repo, branch):
        git(repo, "worktree", "add", path, branch)
    else:
        git(repo, "worktree", "add", "-b", branch, path, start)
    return path


def _is_link(path):
    if os.path.islink(path):
        return True
    try:  # Windows junction: a directory with the reparse-point attribute
        return bool(os.lstat(path).st_file_attributes & 0x400)
    except (AttributeError, OSError):
        return False


def remove_worktree(repo, path):
    # Unlink linked dependency folders first so git can never delete the real ones through the link.
    for d, dirs, _ in os.walk(path):
        for name in list(dirs):
            full = os.path.join(d, name)
            if name in ("node_modules", ".venv", "venv") and _is_link(full):
                dirs.remove(name)
                try:
                    os.unlink(full) if os.path.islink(full) else os.rmdir(full)
                except OSError:
                    pass
            elif name == ".git":
                dirs.remove(name)
        if d.count(os.sep) - path.count(os.sep) >= 2:
            dirs[:] = []
    git(repo, "worktree", "remove", "--force", path, check=False)


def is_ancestor(cwd, ancestor, descendant):
    return git(cwd, "merge-base", "--is-ancestor", ancestor, descendant, check=False).returncode == 0


def commits_ahead(cwd, base, ref="HEAD"):
    out = git(cwd, "rev-list", "--count", "%s..%s" % (base, ref), check=False)
    return int(out.stdout.strip() or 0) if out.returncode == 0 else 0


def commits_made(cwd, ref, *excluding):
    """Commits reachable from `ref` but from none of `excluding` (the branch's own work). 0 if a ref is missing."""
    args = ["rev-list", "--count", ref] + ["^" + x for x in excluding if x]
    out = git(cwd, *args, check=False)
    return int(out.stdout.strip() or 0) if out.returncode == 0 else 0


def changed_files(cwd, base, ref="HEAD"):
    """[(status, path)] for base...ref (changes made on the branch)."""
    out = git(cwd, "diff", "--name-status", "%s...%s" % (base, ref), check=False).stdout
    rows = []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2:
            rows.append((parts[0][0], parts[-1]))
    return rows


def identity_args(repo):
    has = lambda k: git(repo, "config", k, check=False).stdout.strip()
    return [] if has("user.name") and has("user.email") else ["-c", "user.name=factory", "-c", "user.email=factory@localhost"]


def merge(cwd, ref, message=None, no_ff=False):
    """Merge ref into the checked-out branch of cwd. Aborts on conflict. -> (ok, message)"""
    args = identity_args(cwd) + ["merge"] + (["--no-ff"] if no_ff else []) + ["-m", message or "factory: merge " + ref, ref]
    p = git(cwd, *args, check=False)
    if p.returncode != 0:
        git(cwd, "merge", "--abort", check=False)
        return False, (p.stdout + p.stderr).strip()[:400]
    return True, "merged"


def remote_url(repo, remote):
    """URL of a configured remote, or None."""
    p = git(repo, "remote", "get-url", remote, check=False)
    return p.stdout.strip() or None if p.returncode == 0 else None


def push_branch(repo, remote, branch, timeout=180):
    """Push one factory branch to `remote`. Never forced, never a base branch. -> (ok, message)"""
    if not branch.startswith("factory/"):
        raise GitError("refusing to push '%s': only factory/<job-id> branches are ever pushed" % branch)
    try:
        p = subprocess.run(["git", "-C", repo, "push", "--set-upstream", remote, "refs/heads/%s:refs/heads/%s" % (branch, branch)],
                           capture_output=True, text=True, errors="replace", timeout=timeout,
                           env=dict(os.environ, GIT_TERMINAL_PROMPT="0"))
    except subprocess.TimeoutExpired:
        return False, "git push timed out after %ds" % timeout
    return (p.returncode == 0), (p.stderr or p.stdout).strip()[-400:]


def link_dependency_dirs(repo, worktree):
    """Reuse already-installed dependency folders (node_modules, .venv, venv) in a worktree
    by linking them, but only when git ignores them, so they can never be committed."""
    for d, dirs, _ in os.walk(repo):
        rel_dir = os.path.relpath(d, repo)
        if rel_dir != "." and rel_dir.count(os.sep) >= 2:
            dirs[:] = []
            continue
        dirs[:] = [x for x in dirs if x not in (".git", "__pycache__")]
        for name in list(dirs):
            if name in ("node_modules", ".venv", "venv"):
                dirs.remove(name)
                rel = os.path.normpath(os.path.join(rel_dir, name))
                src, dst = os.path.join(repo, rel), os.path.join(worktree, rel)
                if os.path.lexists(dst) or git(repo, "check-ignore", "-q", rel, check=False).returncode != 0:
                    continue
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                try:
                    os.symlink(src, dst, target_is_directory=True)
                except OSError:
                    if os.name == "nt":
                        subprocess.run(["cmd", "/c", "mklink", "/J", dst, src], capture_output=True)
