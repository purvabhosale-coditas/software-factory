"""Execution environment: the only way agents touch files and run commands.

Every agent action goes through Sandbox, which enforces path boundaries, per-role
write permissions and a command policy, and records every command in an evidence
log (command, exit code, duration, output tail). This is a policy layer, not an OS
sandbox: for untrusted repositories run the whole factory inside a container or VM.
"""
import fnmatch
import json
import os
import re
import shlex
import signal
import subprocess
import threading
import time

SECRET_ENV = re.compile(r"(KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL)", re.I)
SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", "dist", "build", ".next",
             "target", ".tox", ".mypy_cache", ".pytest_cache", ".idea", ".vscode"}
DENY_READ = [".env", ".env.*", "*.pem", "*.key", "id_rsa*", "id_ed25519*", "*.pfx", "*.p12", "credentials*.json"]
READ_OK_SUFFIX = (".example", ".sample", ".template")
GIT_ALLOWED = {"status", "diff", "log", "show", "add", "commit", "rev-parse", "ls-files", "blame", "grep"}
_evidence_lock = threading.Lock()

_TEST_DIR = re.compile(r"(^|/)(tests?|__tests__|specs?|e2e|cypress|testing)(/|$)", re.I)
_TEST_FILE = re.compile(r"(^|/)(test_[^/]*\.py|[^/]*_test\.(py|go|rb|rs|exs?)|[^/]*\.(test|spec)\.[a-z]+|"
                        r"[^/]*(Test|Tests|Spec|IT)\.(java|kt|cs|scala|swift)|[^/]*_spec\.rb|conftest\.py)$")

_DENY = [
    (r"\bsudo\b", "sudo is not allowed"),
    (r"\brm\s+(?:-[a-zA-Z]+\s+)*-[a-zA-Z]*[rR][a-zA-Z]*\s+(?:-[a-zA-Z]+\s+)*(?:/|~|\$HOME|\*|\.{1,2}(?:/|\s|$))",
     "recursive delete of a root/home/parent/wildcard target"),
    (r"\b(mkfs|fdisk|shutdown|reboot|halt|poweroff)\b", "system-level command"),
    (r"\bdd\s+if=", "raw disk access"),
    (r"(curl|wget)\b[^|;&]*\|\s*(sh|bash|zsh|python\d?|node|powershell|pwsh)\b", "piping a download into an interpreter"),
    (r"\bchmod\s+-R\s+[0-7]*7[0-7]*\s+/", "recursive chmod on /"),
    (r"\b(del|erase)\s+/[sS]\b|\b(rd|rmdir)\s+/[sS]\b|Remove-Item\b.*-Recurse|\bformat\s+[a-zA-Z]:", "recursive delete / format"),
    (r"\b(npm|yarn|pnpm)\s+(publish|login|adduser)\b|\bdocker\s+(push|login)\b", "publishing / login"),
    (r"\bgh\s+\w+", "GitHub CLI is not allowed"),
    (r"\b(ssh|scp|sftp|nc|ncat)\b", "remote shell / copy tools are not allowed"),
    (r"board\.json", "the factory board is orchestrator-only"),
]
_INSTALL = (r"\b(npm|yarn|pnpm|bun)\s+(install|i|add|ci)\b|\bpip3?\s+install\b|-m\s+pip\s+install\b|"
            r"\buv\s+(add|sync|pip)\b|\bpoetry\s+(add|install)\b|\b(go\s+get|cargo\s+(add|install)|gem\s+install|"
            r"composer\s+(require|install))\b|\b(apt|apt-get|brew|choco|winget)\s+install\b")


def is_test_path(rel):
    rel = rel.replace("\\", "/")
    return bool(_TEST_DIR.search(rel) or _TEST_FILE.search(rel))


def redact(text):
    for k, v in os.environ.items():
        if SECRET_ENV.search(k) and len(v) >= 8:
            text = text.replace(v, "***")
    text = re.sub(r"\bsk-[A-Za-z0-9_\-]{16,}", "sk-***", text)
    return re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._\-]{16,}", r"\1***", text)


def check_command(cmd, allow_install=False):
    """Return an error string if the command breaks policy, else None."""
    if not cmd or not cmd.strip():
        return "empty command"
    for pattern, reason in _DENY:
        if re.search(pattern, cmd):
            return "blocked: " + reason
    if not allow_install and re.search(_INSTALL, cmd):
        return "blocked: installing dependencies is disabled (runtime.yaml allow_dependency_install)"
    for seg in re.split(r"&&|\|\||;|\||\n", cmd):
        try:
            tokens = shlex.split(seg.strip(), posix=(os.name != "nt"))
        except ValueError:
            continue
        while tokens and re.match(r"^\w+=", tokens[0]):
            tokens.pop(0)
        if tokens and os.path.basename(tokens[0]) in ("git", "git.exe"):
            i = 1
            while i < len(tokens) and tokens[i].startswith("-"):
                i += 2 if tokens[i] in ("-C", "-c") else 1
            sub = tokens[i] if i < len(tokens) else ""
            if sub not in GIT_ALLOWED:
                return "blocked: git '%s' is not allowed (allowed: %s)" % (sub, ", ".join(sorted(GIT_ALLOWED)))
    return None


def clean_env(extra=None):
    env = {k: v for k, v in os.environ.items() if not SECRET_ENV.search(k) and not k.startswith("FACTORY_")}
    env.update({"CI": "1", "GIT_TERMINAL_PROMPT": "0", "NO_COLOR": "1"})
    env.update(extra or {})
    return env


def _kill_tree(proc):
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
        else:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (OSError, ProcessLookupError):
        proc.kill()


def run_command(cmd, cwd, timeout, env=None):
    """Run a shell command with a timeout. Returns a result dict; never raises."""
    start = time.time()
    kw = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
    try:
        proc = subprocess.Popen(cmd, shell=True, cwd=cwd, env=env or clean_env(), stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **kw)
    except OSError as e:
        return {"exit_code": 127, "timed_out": False, "duration": 0.0, "output": "could not start: %s" % e}
    timed_out = False
    try:
        out, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_tree(proc)
        try:
            out, _ = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            out = b""
    code = 124 if timed_out else proc.returncode
    return {"exit_code": code, "timed_out": timed_out, "duration": round(time.time() - start, 2),
            "output": redact(out.decode("utf-8", "replace"))}


def cap(text, limit):
    if len(text) <= limit:
        return text
    head = int(limit * 0.4)
    return text[:head] + "\n...[%d chars omitted]...\n" % (len(text) - limit) + text[-(limit - head):]


def append_evidence(path, entry):
    entry = dict(entry, ts=time.strftime("%Y-%m-%dT%H:%M:%S%z"))
    with _evidence_lock:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")


def _walk_files(path):
    if os.path.isfile(path):
        yield path
        return
    for d, dirs, names in os.walk(path):
        dirs[:] = [x for x in dirs if x not in SKIP_DIRS]
        for n in names:
            yield os.path.join(d, n)


def _inside(path, root):
    a, b = os.path.normcase(os.path.realpath(path)), os.path.normcase(os.path.realpath(root))
    return a == b or a.startswith(b + os.sep)


class Sandbox:
    """policy keys: job_write (job-relative files the role may write), ws_write
    ('none' | 'any' | 'tests'), protected (workspace files that may never be written),
    can_run (bool)."""

    def __init__(self, role, workspace, job_dir, policy, evidence_path, runtime):
        self.role, self.workspace, self.job_dir = role, workspace, job_dir
        self.policy, self.evidence_path, self.runtime = policy, evidence_path, runtime
        self.cmd_timeout = int(runtime.get("command_timeout_seconds") or 600)
        self.out_cap = int(runtime.get("max_observation_chars") or 6000)

    # -- path handling ---------------------------------------------------
    def _resolve(self, path):
        path = (path or ".").replace("\\", "/")
        if path.startswith("@job/") or path == "@job":
            root, rel = self.job_dir, path[5:] or "."
        else:
            root, rel = self.workspace, path
        full = os.path.normpath(rel if os.path.isabs(rel) else os.path.join(root, rel))
        if not _inside(full, root):
            for r in (self.workspace, self.job_dir):
                if _inside(full, r):
                    root = r
                    break
            else:
                raise PermissionError("path '%s' is outside the workspace and job folder" % path)
        rel = os.path.relpath(os.path.realpath(full), os.path.realpath(root)).replace("\\", "/")
        return full, root, ("" if rel == "." else rel)

    def _check_read(self, full):
        base = os.path.basename(full)
        if base.lower().endswith(READ_OK_SUFFIX):
            return
        if any(fnmatch.fnmatch(base, p) for p in DENY_READ):
            raise PermissionError("reading '%s' is blocked (credential/secret file)" % base)

    def _check_write(self, full, root, rel):
        if root == self.job_dir:
            allowed = self.policy.get("job_write", [])
            if rel not in allowed:
                raise PermissionError("you may only write these job files: %s" % (
                    ", ".join("@job/" + p for p in allowed) or "none"))
            return
        mode = self.policy.get("ws_write", "none")
        if mode == "none":
            raise PermissionError("your role cannot modify workspace files")
        if rel == ".git" or rel.startswith(".git/"):
            raise PermissionError("the .git directory is off limits")
        if rel in self.policy.get("protected", ()):
            raise PermissionError("'%s' is a protected test file (existing tests and Test Agent files are never edited by others)" % rel)
        if mode == "tests" and not is_test_path(rel):
            raise PermissionError("you may only write test files; '%s' is not a test path" % rel)

    # -- actions -----------------------------------------------------------
    def list_dir(self, path="."):
        full, root, rel = self._resolve(path)
        if not os.path.isdir(full):
            return "error: not a directory: %s" % path
        names = sorted(os.listdir(full))
        lines = [n + ("/" if os.path.isdir(os.path.join(full, n)) else "") for n in names if n != ".git"]
        more = "\n...(%d more)" % (len(lines) - 200) if len(lines) > 200 else ""
        return "\n".join(lines[:200]) + more if lines else "(empty directory)"

    def read_file(self, path, start=1, end=None):
        full, root, rel = self._resolve(path)
        self._check_read(full)
        if not os.path.isfile(full):
            return "error: file not found: %s" % path
        with open(full, "r", encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
        start = max(1, int(start or 1))
        end = min(len(lines), int(end) if end else start + 399, start + 399)
        body = "\n".join("%d: %s" % (i + 1, lines[i]) for i in range(start - 1, end))
        return cap("[%s lines %d-%d of %d]\n%s" % (path, start, end, len(lines), body), self.out_cap * 3)

    def search(self, pattern, path=".", glob=None):
        full, root, rel = self._resolve(path)
        try:
            rx = re.compile(pattern)
        except re.error as e:
            return "error: bad regex: %s" % e
        hits = []
        for fp in _walk_files(full):
            if glob and not fnmatch.fnmatch(os.path.basename(fp), glob):
                continue
            base = os.path.basename(fp)
            if any(fnmatch.fnmatch(base, p) for p in DENY_READ) and not base.lower().endswith(READ_OK_SUFFIX):
                continue
            try:
                if os.path.getsize(fp) > 1_000_000:
                    continue
                with open(fp, "r", encoding="utf-8", errors="strict") as f:
                    for n, line in enumerate(f, 1):
                        if rx.search(line):
                            hits.append("%s:%d: %s" % (os.path.relpath(fp, root).replace("\\", "/"), n, line.strip()[:200]))
                            if len(hits) >= 60:
                                return "\n".join(hits) + "\n...(truncated at 60 matches)"
            except (UnicodeDecodeError, OSError):
                continue
        return "\n".join(hits) if hits else "no matches"

    def write_file(self, path, content):
        full, root, rel = self._resolve(path)
        self._check_write(full, root, rel)
        if not isinstance(content, str):
            return "error: write_file needs 'content' (a string, or a ```content block after the json block)"
        if len(content) > 400_000:
            return "error: file too large"
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
        return "wrote %d bytes to %s" % (len(content.encode("utf-8")), path)

    def replace_in_file(self, path, old, new):
        full, root, rel = self._resolve(path)
        self._check_write(full, root, rel)
        if not os.path.isfile(full):
            return "error: file not found: %s" % path
        with open(full, "r", encoding="utf-8", newline="") as f:
            text = f.read()
        if not isinstance(old, str) or not isinstance(new, str) or not old:
            return "error: replace_in_file needs string 'old' and 'new'"
        count = text.count(old)
        if count != 1:
            return "error: 'old' text found %d times in %s (it must appear exactly once)" % (count, path)
        with open(full, "w", encoding="utf-8", newline="") as f:
            f.write(text.replace(old, new))
        return "replaced 1 occurrence in %s" % path

    def run(self, command):
        if not self.policy.get("can_run"):
            return "error: your role cannot run commands"
        problem = check_command(command, bool(self.runtime.get("allow_dependency_install")))
        if problem:
            self._evidence(command, None, problem)
            return "error: " + problem
        ident = "factory-" + self.role
        env = clean_env({"GIT_AUTHOR_NAME": ident, "GIT_AUTHOR_EMAIL": "factory@localhost",
                         "GIT_COMMITTER_NAME": ident, "GIT_COMMITTER_EMAIL": "factory@localhost"})
        res = run_command(command, self.workspace, self.cmd_timeout, env)
        self._evidence(command, res)
        note = " (TIMED OUT after %ss and was killed)" % self.cmd_timeout if res["timed_out"] else ""
        return "exit_code: %s%s\n%s" % (res["exit_code"], note, cap(res["output"], self.out_cap))

    def _evidence(self, command, res, blocked=None):
        entry = {"agent": self.role, "cwd": self.workspace, "command": redact(command)}
        if res is None:
            entry.update(exit_code=None, blocked=blocked)
        else:
            entry.update(exit_code=res["exit_code"], timed_out=res["timed_out"], duration=res["duration"],
                         output_tail=res["output"][-1500:])
        append_evidence(self.evidence_path, entry)

    def execute(self, action):
        """Dispatch one parsed action dict; returns an observation string."""
        name = action.get("action")
        try:
            if name == "list_dir":
                return self.list_dir(action.get("path", "."))
            if name == "read_file":
                return self.read_file(action.get("path"), action.get("start", 1), action.get("end"))
            if name == "search":
                return self.search(action.get("pattern", ""), action.get("path", "."), action.get("glob"))
            if name == "write_file":
                return self.write_file(action.get("path"), action.get("content"))
            if name == "replace_in_file":
                return self.replace_in_file(action.get("path"), action.get("old"), action.get("new"))
            if name == "run":
                return self.run(action.get("command", ""))
        except PermissionError as e:
            return "error: " + str(e)
        except (OSError, ValueError, TypeError) as e:
            return "error: %s" % e
        return "error: unknown action '%s'. Valid: list_dir, read_file, search, write_file, replace_in_file, run, finish" % name
