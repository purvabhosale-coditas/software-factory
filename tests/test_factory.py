"""Factory validation suite. Run:  python -m unittest discover -s tests -v   (from factory-system/)

What this proves and what it does not:
- Unit tests exercise real code: config parsing, command policy, sandbox, validators, discovery, model adapter.
- End-to-end tests run the REAL orchestrator, git worktrees, sandbox, evidence log and model adapter (over real
  HTTP) against a local stub server that speaks the OpenAI-compatible protocol. The stub's replies are scripted,
  so these tests verify the factory's plumbing (coordination, WAIT FOR ALL, rework limit, escalation, merge,
  recovery). They say NOTHING about how well any real model performs the agent roles.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from core import gitops, miniyaml, validators  # noqa: E402
from core.agent_runner import fit_messages, parse_action  # noqa: E402
from core.execution import Sandbox, check_command, is_test_path  # noqa: E402
from core.model_adapter import ConfigError, ModelAdapter, ModelError, ModelRegistry  # noqa: E402
from core.orchestrator import ROLES, Factory, FactoryError  # noqa: E402
from core.repository_discovery import discover_facts  # noqa: E402

PY = sys.executable


def sh(cwd, *args):
    subprocess.run(["git", "-C", cwd] + list(args), check=True, capture_output=True)


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


def read(path):
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


def make_sample_repo(tmp):
    repo = os.path.join(tmp, "sample-repo")
    os.makedirs(repo)
    write(os.path.join(repo, "calc.py"), "def add(a, b):\n    return a + b\n")
    write(os.path.join(repo, "tests", "__init__.py"), "")
    write(os.path.join(repo, "tests", "test_calc.py"),
          "import unittest\nimport calc\n\n\nclass T(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(calc.add(1, 2), 3)\n")
    write(os.path.join(repo, ".gitignore"), "__pycache__/\n*.pyc\n")
    subprocess.run(["git", "init", "-q", "-b", "main", repo], check=True, capture_output=True)
    sh(repo, "config", "user.name", "tester")
    sh(repo, "config", "user.email", "tester@example.com")
    sh(repo, "add", "-A")
    sh(repo, "commit", "-q", "-m", "initial")
    return repo


# --------------------------------------------------------------------------- unit tests
class TestConfig(unittest.TestCase):
    def test_miniyaml_parses_real_configs(self):
        models = miniyaml.load(os.path.join(ROOT, "config", "models.yaml"))
        self.assertEqual(models["agents"]["builder"]["model"], "model_c")
        self.assertEqual(models["models"]["model_a"]["provider"], "openai_compatible")
        self.assertEqual(models["models"]["model_a"]["context_window"], 32768)
        runtime = miniyaml.load(os.path.join(ROOT, "config", "runtime.yaml"))
        self.assertEqual(runtime["verify_kinds"], ["test", "typecheck", "lint", "build"])
        self.assertIs(runtime["allow_dependency_install"], False)
        standards = miniyaml.load(os.path.join(ROOT, "config", "standards.yaml"))["standards"]
        self.assertIn("potato_login", standards)
        self.assertIn("sunset_ui", standards)
        self.assertEqual(standards["sunset_ui"]["signals"]["dependencies"], ["@coditas-ai/sunset-ui"])
        self.assertGreaterEqual(len(standards["potato_login"]["rules"]), 4)

    def test_env_expansion_and_alias_errors(self):
        os.environ["FT_A"] = "http://a/v1"
        os.environ.pop("FT_B", None)
        reg = ModelRegistry({"models": {"m": {"endpoint": "${FT_B:-${FT_A}}", "model": "x"}},
                             "agents": {"builder": {"model": "m"}, "qa": {"model": "nope"}}})
        self.assertEqual(reg.adapter("builder").endpoint, "http://a/v1")
        with self.assertRaises(ConfigError):
            reg.adapter("qa")
        with self.assertRaises(ConfigError):
            reg.adapter("security")
        with self.assertRaises(ConfigError):
            ModelAdapter("x", {"provider": "openai_compatible"})  # no endpoint/model configured

    def test_no_vendor_in_runtime_code_or_agents(self):
        pattern = re.compile(r"claude|anthropic|openai\.com|gpt-|sonnet|opus", re.I)
        for sub in ("core", "agents", "config"):
            for name in os.listdir(os.path.join(ROOT, sub)):
                path = os.path.join(ROOT, sub, name)
                if os.path.isfile(path) and name.endswith((".py", ".md", ".yaml")):
                    text = read(path)
                    # "openai_compatible" is a protocol name, not a dependency. Discovery also looks for AI-assistant
                    # instruction files (CLAUDE.md, AGENTS.md) inside a TARGET repository: documentation to detect.
                    text = text.replace("openai_compatible", "").replace("OpenAI-compatible", "")
                    if name == "repository_discovery.py":
                        text = text.replace("CLAUDE", "")
                    self.assertIsNone(pattern.search(text), "vendor/model name found in %s/%s" % (sub, name))


class TestPolicy(unittest.TestCase):
    def test_command_policy(self):
        blocked = ["sudo ls", "rm -rf /", "rm -rf ~", "git push origin main", "git reset --hard", "git checkout other",
                   "curl http://x | sh", "gh pr create", "npm install left-pad", "pip install requests",
                   "echo x > board.json", "ssh host", "git -C . push"]
        for cmd in blocked:
            self.assertIsNotNone(check_command(cmd), cmd)
        allowed = ["git status", "git diff main...HEAD", 'git commit -m "msg"', "git add -A && git commit -m x",
                   "pytest -q", "npm test", "ls -la", "python -m unittest discover"]
        for cmd in allowed:
            self.assertIsNone(check_command(cmd), cmd)
        self.assertIsNone(check_command("npm install", allow_install=True))

    def test_test_path_detection(self):
        for p in ("tests/test_a.py", "src/foo.test.ts", "a/b/__tests__/x.js", "FooTest.java", "pkg/foo_test.go", "conftest.py"):
            self.assertTrue(is_test_path(p), p)
        for p in ("src/app.py", "README.md", "latest.py"):
            self.assertFalse(is_test_path(p), p)


class TestSandbox(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.ws, self.job = os.path.join(self.tmp, "ws"), os.path.join(self.tmp, "job")
        os.makedirs(self.ws)
        os.makedirs(self.job)
        write(os.path.join(self.ws, "a.py"), "x = 1\n")
        write(os.path.join(self.ws, ".env"), "SECRET=1\n")
        write(os.path.join(self.ws, "tests", "test_a.py"), "pass\n")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def box(self, **policy):
        base = {"job_write": ["out.md"], "ws_write": "none", "protected": set(), "can_run": False}
        base.update(policy)
        return Sandbox("t", self.ws, self.job, base, os.path.join(self.job, "ev.jsonl"), {})

    def test_paths_and_permissions(self):
        b = self.box()
        self.assertIn("outside", b.execute({"action": "read_file", "path": "../../etc/passwd"}))
        self.assertIn("blocked", b.execute({"action": "read_file", "path": ".env"}))
        self.assertIn("x = 1", b.execute({"action": "read_file", "path": "a.py"}))
        self.assertIn("cannot modify", b.execute({"action": "write_file", "path": "a.py", "content": "y"}))
        self.assertIn("wrote", b.execute({"action": "write_file", "path": "@job/out.md", "content": "ok"}))
        self.assertIn("only write", b.execute({"action": "write_file", "path": "@job/other.md", "content": "no"}))
        self.assertIn("cannot run", b.execute({"action": "run", "command": "echo hi"}))
        self.assertEqual(read(os.path.join(self.ws, "a.py")), "x = 1\n")

    def test_write_modes_and_protection(self):
        tests_only = self.box(ws_write="tests", protected={"tests/test_a.py"})
        self.assertIn("not a test path", tests_only.execute({"action": "write_file", "path": "a.py", "content": "z"}))
        self.assertIn("protected", tests_only.execute({"action": "write_file", "path": "tests/test_a.py", "content": "z"}))
        self.assertIn("wrote", tests_only.execute({"action": "write_file", "path": "tests/test_new.py", "content": "z"}))
        anyw = self.box(ws_write="any", protected={"tests/test_a.py"})
        self.assertIn("wrote", anyw.execute({"action": "write_file", "path": "b.py", "content": "z"}))
        self.assertIn("off limits", anyw.execute({"action": "write_file", "path": ".git/config", "content": "z"}))
        self.assertIn("replaced", anyw.execute({"action": "replace_in_file", "path": "a.py", "old": "x = 1", "new": "x = 2"}))

    def test_run_records_evidence(self):
        b = self.box(can_run=True)
        out = b.execute({"action": "run", "command": '"%s" -c "print(40+2)"' % PY})
        self.assertIn("exit_code: 0", out)
        self.assertIn("42", out)
        self.assertIn("blocked", b.execute({"action": "run", "command": "git push"}))
        entries = [json.loads(l) for l in read(os.path.join(self.job, "ev.jsonl")).splitlines()]
        self.assertEqual(entries[0]["exit_code"], 0)
        self.assertIsNone(entries[1]["exit_code"])

    def test_timeout_kills_command(self):
        b = self.box(can_run=True)
        b.cmd_timeout = 1
        out = b.execute({"action": "run", "command": '"%s" -c "import time; time.sleep(30)"' % PY})
        self.assertIn("TIMED OUT", out)


class TestValidatorsAndProtocol(unittest.TestCase):
    GOOD = "VERDICT: PASS\n## Summary\nok\n## Findings\nNo findings.\n## Evidence inspected\n- a.py\n"

    def test_review_validation(self):
        self.assertEqual(validators.v_review(self.GOOD), [])
        self.assertTrue(validators.v_review("Looks fine\n" + self.GOOD))
        self.assertTrue(validators.v_review(self.GOOD.replace("No findings.", "")))
        high_pass = self.GOOD.replace("No findings.", "### [HIGH] bad\nFile: a.py:1")
        self.assertTrue(any("PASS cannot" in e for e in validators.v_review(high_pass)))
        changes_empty = self.GOOD.replace("PASS", "CHANGES")
        self.assertTrue(any("at least one finding" in e for e in validators.v_review(changes_empty)))
        changes_ok = self.GOOD.replace("PASS", "CHANGES").replace("No findings.", "### [MEDIUM] t\nFile: a.py:1")
        self.assertEqual(validators.v_review(changes_ok), [])
        self.assertEqual(validators.verdict_of(changes_ok), "CHANGES")

    def test_decision_and_spec_validation(self):
        self.assertEqual(validators.v_decision("APPROVE\n\n## Reason\nall good"), [])
        self.assertTrue(validators.v_decision("Approve\n\n## Reason\nx"))
        self.assertTrue(validators.v_spec("## Goal\nx"))

    def test_parse_action_variants(self):
        self.assertEqual(parse_action('```json\n{"action":"list_dir","path":"."}\n```')["path"], ".")
        self.assertEqual(parse_action('Sure.\n{"action":"finish","summary":"done {x}"}')["summary"], "done {x}")
        a = parse_action('```json\n{"action":"write_file","path":"x.md"}\n```\n```content\n# T\n```py\nprint(1)\n```\nend\n```')
        self.assertEqual(a["content"], "# T\n```py\nprint(1)\n```\nend")
        self.assertIsNone(parse_action("no action here"))

    def test_context_fitting_keeps_system_and_task(self):
        msgs = [{"role": "system", "content": "S" * 100}, {"role": "user", "content": "task"}]
        for i in range(30):
            msgs += [{"role": "assistant", "content": "a" * 500}, {"role": "user", "content": "o" * 500}]
        fitted = fit_messages(msgs, 4000)
        self.assertEqual(fitted[0]["content"], msgs[0]["content"])
        self.assertTrue(fitted[1]["content"].startswith("task"))
        self.assertLessEqual(sum(len(m["content"]) for m in fitted), 4400)
        self.assertEqual([m["role"] for m in fitted[1::2]], ["user"] * len(fitted[1::2]))


class TestDiscovery(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_plain_python_repo_uses_evidence_only(self):
        repo = make_sample_repo(self.tmp)
        facts = discover_facts(repo, miniyaml.load(os.path.join(ROOT, "config", "standards.yaml")), "add multiply")
        self.assertEqual(facts["languages"][0][0], "Python")
        tests = [c for c in facts["commands"] if c["kind"] == "test"]
        self.assertEqual(len(tests), 1)
        self.assertIn("unittest", tests[0]["command"])
        self.assertEqual(tests[0]["confidence"], "inferred")
        self.assertFalse(any(s["adopted_by_repo"] for s in facts["standards"].values()))

    def test_node_repo_declared_commands_and_standards(self):
        repo = os.path.join(self.tmp, "web")
        write(os.path.join(repo, "frontend", "package.json"), json.dumps({
            "scripts": {"test": "vitest run", "lint": "eslint .", "build": "vite build", "dev": "vite"},
            "dependencies": {"react": "^19", "@coditas-ai/sunset-ui": "^0.15.0"}}))
        write(os.path.join(repo, "frontend", "pnpm-lock.yaml"), "")
        write(os.path.join(repo, "backend", "src", "auth.py"), "POTATO_CLIENT_ID = 'x'\n")
        write(os.path.join(repo, "backend", "requirements.txt"), "fastapi\npytest\n")
        subprocess.run(["git", "init", "-q", repo], check=True, capture_output=True)
        sh(repo, "add", "-A")
        std = miniyaml.load(os.path.join(ROOT, "config", "standards.yaml"))
        facts = discover_facts(repo, std, "Add a login page")
        cmds = {(c["cwd"], c["command"], c["confidence"]) for c in facts["commands"]}
        self.assertIn(("frontend", "pnpm test", "declared"), cmds)
        self.assertIn(("frontend", "pnpm run build", "declared"), cmds)
        self.assertTrue(any(c[0] == "backend" and "pytest" in c[1] for c in cmds))
        self.assertIn("React", facts["frameworks"])
        self.assertTrue(facts["standards"]["sunset_ui"]["adopted_by_repo"])
        self.assertTrue(facts["standards"]["potato_login"]["adopted_by_repo"])
        self.assertIn("login", facts["standards"]["potato_login"]["feature_matches"])

    def test_standard_is_advisory_not_enforced_when_repo_does_not_use_it(self):
        repo = make_sample_repo(self.tmp)
        std = miniyaml.load(os.path.join(ROOT, "config", "standards.yaml"))
        facts = discover_facts(repo, std, "Add login with sso")
        self.assertFalse(facts["standards"]["potato_login"]["adopted_by_repo"])
        self.assertTrue(facts["standards"]["potato_login"]["feature_matches"])


# --------------------------------------------------------------------------- stub model server
CALC_V1 = "def add(a, b):\n    return a + b\n\n\ndef multiply(a, b):\n    return a * b\n"
CALC_V2 = ("def add(a, b):\n    return a + b\n\n\ndef _check(x):\n    if isinstance(x, bool) or not isinstance(x, (int, float)):\n"
           "        raise TypeError('numbers only')\n\n\ndef multiply(a, b):\n    _check(a)\n    _check(b)\n    return a * b\n")
TEST_CODE = ("import unittest\nimport calc\n\n\nclass TestMultiply(unittest.TestCase):\n    def test_multiply(self):\n"
             "        self.assertEqual(calc.multiply(3, 4), 12)\n\n    def test_zero(self):\n        self.assertEqual(calc.multiply(0, 5), 0)\n")
PROFILE = "\n".join("## " + h + "\nn/a" for h in ("Technology stack", "Architecture", "Conventions", "Commands", "Standards", "Uncertainties"))
SPEC = ("## Goal\nAdd multiply.\nUser-facing: no\n## Scope\ncalc.py\n## Acceptance criteria\nAC-1: multiply(a, b) returns a*b\n"
        "AC-2: multiply(0, n) is 0\n## Scenarios\npositive, zero\n## Regression risks\nnone\n## Open questions\nNone\n")
BUILD = "## Summary\nadded multiply\n## Files changed\ncalc.py\n## Acceptance criteria\nAC-1 met\n## Validation\nunittest ok\n"
TA = "## Summary\ntests\n## Tests created\ntests/test_multiply.py\n## Coverage\nAC-1, AC-2\n## Execution results\n%s\n## Gaps\nnone\n"


def act(**a):
    return "```json\n%s\n```" % json.dumps(a)


def put(path, body):
    return "```json\n%s\n```\n```content\n%s\n```" % (json.dumps({"action": "write_file", "path": path}), body)


FIN = act(action="finish", summary="done")


def review(verdict):
    if verdict == "PASS":
        return "VERDICT: PASS\n## Summary\nlooks good\n## Findings\nNo findings.\n## Evidence inspected\n- calc.py\n"
    return ("VERDICT: CHANGES\n## Summary\ninput is not validated\n## Findings\n### [MEDIUM] multiply accepts non-numbers\n"
            "File: calc.py:5\nProblem: strings are multiplied\nFix: validate types\n## Evidence inspected\n- calc.py\n")


class Stub:
    def __init__(self):
        self.calls, self.fail_roles = [], set()
        self.security_mode, self.approver_mode = "round1_changes", "approve"
        stub = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                msgs = body["messages"]
                role = re.match(r"ROLE: (\w+)", msgs[0]["content"]).group(1)
                step = sum(1 for m in msgs if m["role"] == "assistant")
                stub.calls.append(role)
                if role in stub.fail_roles:
                    self.send_response(500)
                    self.end_headers()
                    self.wfile.write(b"boom")
                    return
                reply = stub.reply(role, step, msgs[1]["content"])
                data = json.dumps({"choices": [{"message": {"content": reply}}]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()

    def reply(self, role, step, task):
        unittest_cmd = '"%s" -m unittest discover -s tests -t .' % PY
        commit = lambda msg: act(action="run", command='git add -A && git commit -m "%s"' % msg)
        if role == "repository_discovery":
            s = [act(action="read_file", path="@job/facts.json"), put("@job/repository-profile.md", PROFILE), FIN]
        elif role == "spec_writer":
            s = [act(action="read_file", path="@job/repository-profile.md"), put("@job/spec.md", SPEC), FIN]
        elif role == "builder" and "REWORK" in task:
            s = [act(action="read_file", path="@job/round-1/consolidated-findings.md"), put("calc.py", CALC_V2),
                 put("@job/build.md", BUILD + "## Round 1 rework\nvalidated input\n"), commit("validate input"), FIN]
        elif role == "builder":
            s = [act(action="read_file", path="calc.py"), put("calc.py", CALC_V1), put("@job/build.md", BUILD),
                 commit("add multiply"), FIN]
        elif role == "test_agent" and "WRITE mode" in task:
            s = [put("tests/test_multiply.py", TEST_CODE), put("@job/test-agent.md", TA % "not yet executed against the implementation"),
                 commit("add multiply tests"), FIN]
        elif role == "test_agent":
            s = [act(action="run", command=unittest_cmd), put("@job/test-agent.md", TA % "ran unittest discover: exit 0"), FIN]
        elif role == "approver":
            text = ("APPROVE\n\n## Reason\nall reviews pass and tests ran" if stub.approver_mode == "approve"
                    else "ESCALATE\n\n## Reason\na human should look at this")
            s = [act(action="read_file", path="@job/spec.md"), put("@job/decision.md", text), FIN]
        else:  # reviewers
            m = re.search(r"review round (\d+) as the (\w+) reviewer", task)
            rnd, key = int(m.group(1)), m.group(2)
            verdict = "PASS"
            if key == "security":
                if stub.security_mode == "garbage":
                    return "I think it is fine, no further comment."
                if stub.security_mode == "always_changes" or (stub.security_mode == "round1_changes" and rnd == 1):
                    verdict = "CHANGES"
            s = [act(action="read_file", path="@job/spec.md"), put("@job/round-%d/review-%s.md" % (rnd, key), review(verdict)), FIN]
        return s[min(step, len(s) - 1)]


def make_factory(stub, tmp):
    cfg = os.path.join(tmp, "config")
    os.makedirs(cfg)
    agents = "\n".join("  %s:\n    model: m" % r for r in ROLES)
    write(os.path.join(cfg, "models.yaml"),
          "models:\n  m:\n    provider: openai_compatible\n    endpoint: http://127.0.0.1:%d/v1\n    model: stub-model\n"
          "    timeout_seconds: 30\n    retries: 1\n    retry_backoff_seconds: 0.01\n    context_window: 32768\nagents:\n%s\n" % (stub.port, agents))
    write(os.path.join(cfg, "runtime.yaml"), "agent_attempts: 2\ncommand_timeout_seconds: 120\nverify_timeout_seconds: 120\n")
    shutil.copy(os.path.join(ROOT, "config", "standards.yaml"), cfg)
    return Factory(config_dir=cfg, factory_dir=os.path.join(tmp, "factory"), work_dir=os.path.join(tmp, "ws"), log=lambda m: None)


VERIFY = ['"%s" -m unittest discover -s tests -t .' % PY]


class TestModelAdapter(unittest.TestCase):
    def serve(self, handler_fn):
        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                handler_fn(self)
        server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        return "http://127.0.0.1:%d/v1" % server.server_address[1]

    def adapter(self, endpoint, **kw):
        cfg = {"endpoint": endpoint, "model": "m", "retries": 3, "retry_backoff_seconds": 0.01, "timeout_seconds": 5}
        cfg.update(kw)
        return ModelAdapter("a", cfg)

    def test_retries_rate_limit_and_malformed_then_succeeds(self):
        state = {"n": 0}

        def handler(h):
            state["n"] += 1
            if state["n"] == 1:
                h.send_response(429)
                h.send_header("Retry-After", "0")
                h.end_headers()
            elif state["n"] == 2:
                h.send_response(200)
                h.end_headers()
                h.wfile.write(b"{not json")
            else:
                h.send_response(200)
                h.end_headers()
                h.wfile.write(json.dumps({"choices": [{"message": {"content": "<think>hmm</think>hello"}}]}).encode())
        text = self.adapter(self.serve(handler)).chat([{"role": "user", "content": "hi"}])
        self.assertEqual(text, "hello")
        self.assertEqual(state["n"], 3)

    def test_client_error_is_not_retried(self):
        state = {"n": 0}

        def handler(h):
            state["n"] += 1
            h.send_response(400)
            h.end_headers()
            h.wfile.write(b"bad request")
        with self.assertRaises(ModelError) as ctx:
            self.adapter(self.serve(handler)).chat([{"role": "user", "content": "hi"}])
        self.assertFalse(ctx.exception.retryable)
        self.assertEqual(state["n"], 1)

    def test_gives_up_after_retries(self):
        state = {"n": 0}

        def handler(h):
            state["n"] += 1
            h.send_response(503)
            h.end_headers()
        with self.assertRaises(ModelError):
            self.adapter(self.serve(handler), retries=2).chat([{"role": "user", "content": "hi"}])
        self.assertEqual(state["n"], 3)

    def test_command_provider(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        script = os.path.join(tmp, "model.py")
        write(script, "import json,sys\nd=json.load(sys.stdin)\nprint('echo:' + d['messages'][-1]['content'])\n")
        a = ModelAdapter("c", {"provider": "command", "command": '"%s" "%s"' % (PY, script)})
        self.assertEqual(a.chat([{"role": "user", "content": "ping"}]), "echo:ping")


# --------------------------------------------------------------------------- end-to-end
class E2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stub = Stub()

    @classmethod
    def tearDownClass(cls):
        cls.stub.close()

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.stub.calls.clear()
        self.stub.fail_roles.clear()
        self.stub.security_mode, self.stub.approver_mode = "round1_changes", "approve"
        self.repo = make_sample_repo(self.tmp)
        write(os.path.join(self.repo, "notes.txt"), "my uncommitted notes\n")  # pre-existing user change
        self.f = make_factory(self.stub, self.tmp)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def job_file(self, jid, *p):
        return os.path.join(self.f.jdir(jid), *p)

    def test_happy_path_with_one_rework_round_and_merge(self):
        job = self.f.run_feature(self.repo, "Add a multiply function to calc", verify=VERIFY)
        jid = job["id"]
        self.assertEqual((job["stage"], job["status"], job["decision"]), ("merged", "completed", "APPROVE"), job["reason"])
        self.assertEqual(job["round"], 2)
        # every artifact exists
        for rel in ("repository-profile.md", "standards.md", "spec.md", "build.md", "test-agent.md", "decision.md",
                    "facts.json", "baseline.json", "evidence.jsonl"):
            self.assertTrue(os.path.exists(self.job_file(jid, rel)), rel)
        for n in (1, 2):
            for k in ("security", "qa", "code"):
                self.assertTrue(os.path.exists(self.job_file(jid, "round-%d" % n, "review-%s.md" % k)))
            self.assertFalse(os.path.exists(self.job_file(jid, "round-%d" % n, "review-ux.md")))  # backend-only: not required
        self.assertTrue(os.path.exists(self.job_file(jid, "round-1", "consolidated-findings.md")))
        self.assertEqual(validators.verdict_of(read(self.job_file(jid, "round-1", "review-security.md"))), "CHANGES")
        self.assertEqual(validators.verdict_of(read(self.job_file(jid, "round-2", "review-security.md"))), "PASS")
        self.assertEqual(job["history"][0]["reviews"]["security"], "CHANGES")
        self.assertEqual(job["reviews"]["ux"], "not_required")
        # merged into main, user's work preserved, builder rework present
        self.assertIn("multiply", read(os.path.join(self.repo, "calc.py")))
        self.assertIn("_check", read(os.path.join(self.repo, "calc.py")))
        self.assertTrue(os.path.exists(os.path.join(self.repo, "tests", "test_multiply.py")))
        self.assertEqual(read(os.path.join(self.repo, "notes.txt")), "my uncommitted notes\n")
        log = subprocess.run(["git", "-C", self.repo, "log", "--oneline", "--merges"], capture_output=True, text=True).stdout
        self.assertIn("factory:", log)
        self.assertEqual(gitops.current_branch(self.repo), "main")
        # evidence really contains command executions by the test agent and orchestrator
        agents = {json.loads(l)["agent"] for l in read(self.job_file(jid, "evidence.jsonl")).splitlines()}
        self.assertTrue({"test_agent", "orchestrator", "builder"} <= agents, agents)
        # board and models
        self.assertEqual(self.f.board.get(jid)["models"]["builder"]["alias"], "m")
        # builder and test agent both ran before any reviewer
        first_review = min(i for i, r in enumerate(self.stub.calls) if r in ("security", "qa", "code"))
        self.assertLess(self.stub.calls.index("builder"), first_review)
        self.assertLess(self.stub.calls.index("test_agent"), first_review)

    def test_rework_limit_escalates_to_needs_human_without_merging(self):
        self.stub.security_mode = "always_changes"
        job = self.f.run_feature(self.repo, "Add a multiply function to calc", verify=VERIFY)
        self.assertEqual((job["stage"], job["status"]), ("needs-human", "needs-human"), job["reason"])
        self.assertIn("limit", job["reason"])
        self.assertFalse(os.path.exists(self.job_file(job["id"], "decision.md")))  # approver never ran
        self.assertNotIn("multiply", read(os.path.join(self.repo, "calc.py")))     # nothing merged
        self.assertNotIn("approver", self.stub.calls)

    def test_missing_review_is_never_treated_as_pass(self):
        self.stub.security_mode = "garbage"
        job = self.f.run_feature(self.repo, "Add a multiply function to calc", verify=VERIFY)
        self.assertEqual(job["stage"], "needs-human")
        self.assertIn("never treated as PASS", job["reason"])
        self.assertEqual(job["reviews"]["security"], "pending")
        self.assertNotIn("approver", self.stub.calls)

    def test_escalation_then_human_approve_merges(self):
        self.stub.security_mode = "none"
        self.stub.approver_mode = "escalate"
        job = self.f.run_feature(self.repo, "Add a multiply function to calc", verify=VERIFY)
        jid = job["id"]
        self.assertEqual((job["stage"], job["decision"]), ("needs-human", "ESCALATE"))
        with self.assertRaises(FactoryError):
            self.f._merge(jid)  # never merge without APPROVE
        self.assertNotIn("multiply", read(os.path.join(self.repo, "calc.py")))
        job = self.f.approve_job(jid)
        self.assertEqual((job["stage"], job["status"]), ("merged", "completed"), job["reason"])
        self.assertIn("multiply", read(os.path.join(self.repo, "calc.py")))
        self.assertTrue(self.f.meta(jid)["human_approved"])

    def test_recovery_resumes_without_redoing_completed_work(self):
        self.stub.security_mode = "none"
        self.stub.fail_roles = {"approver"}
        job = self.f.run_feature(self.repo, "Add a multiply function to calc", verify=VERIFY)
        jid = job["id"]
        self.assertEqual(job["stage"], "needs-human")
        self.assertIn("agent failure", job["reason"])
        before = {r: self.stub.calls.count(r) for r in ("repository_discovery", "spec_writer", "builder", "test_agent", "security")}
        self.stub.fail_roles.clear()
        self.f.board.patch(jid, lambda j: j.update(status="in_progress", stage="approval"))  # simulate a crash mid-run
        self.assertEqual(self.f.recover(), [jid])
        self.assertEqual(self.f.board.get(jid)["status"], "interrupted")
        job = self.f.resume(jid)[0]
        self.assertEqual((job["stage"], job["status"]), ("merged", "completed"), job["reason"])
        after = {r: self.stub.calls.count(r) for r in before}
        self.assertEqual(before, after, "completed agents must not be re-run on resume")

    def test_job_ids_are_sequential_and_never_overwritten(self):
        a = self.f.create_job(self.repo, "First feature", VERIFY)
        b = self.f.create_job(self.repo, "Second feature", VERIFY)
        self.assertTrue(a.startswith("001-") and b.startswith("002-"))

    def test_refuses_non_git_dir_and_missing_model_config(self):
        with self.assertRaises(FactoryError):
            self.f.create_job(self.tmp, "x")
        broken = Factory(config_dir=os.path.join(ROOT, "config"), factory_dir=os.path.join(self.tmp, "f2"),
                         work_dir=os.path.join(self.tmp, "w2"), log=lambda m: None)
        for k in ("FACTORY_MODEL_A_ENDPOINT", "FACTORY_MODEL_A_ID"):
            os.environ.pop(k, None)
        with self.assertRaises(ConfigError):
            broken.create_job(self.repo, "x")


if __name__ == "__main__":
    unittest.main()
