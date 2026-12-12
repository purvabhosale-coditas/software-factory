"""Factory validation suite. Run:  python -m unittest discover -s tests -v   (from factory-system/)

What this proves and what it does not:
- Unit tests exercise real code: config parsing, command policy, sandbox, validators, discovery, model adapter.
- End-to-end tests run the REAL orchestrator, git worktrees, sandbox, evidence log and model adapter (over real
  HTTP) against a local stub server that speaks the OpenAI-compatible protocol. The stub's replies are scripted,
  so these tests verify the factory's plumbing (coordination, WAIT FOR ALL, rework limit, escalation, merge,
  recovery). They say NOTHING about how well any real model performs the agent roles.
"""
import http.client
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from core import amendments, browser_check, delivery, filelock, gitops, miniyaml, status_report, testcounts, usage, validators  # noqa: E402
from core.agent_runner import fit_messages, parse_action  # noqa: E402
from core.dashboard_server import DashboardServer, ticket_feature  # noqa: E402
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


# --------------------------------------------------------------------------- test-coverage rules and browser check
SPEC_FOR_COVERAGE = "## Acceptance criteria\nAC-1: a\nAC-2: b\n- **AC-10**: c\n"
SCENARIO_LINES = ("Positive: tests/test_a.py::test_ok\nNegative: tests/test_a.py::test_bad\nBoundary: tests/test_a.py::test_max\n"
                  "Invalid input: tests/test_a.py::test_invalid\nError handling: tests/test_a.py::test_err\n"
                  "Empty values: tests/test_a.py::test_empty\nNull values: tests/test_a.py::test_none\n"
                  "Duplicates: tests/test_a.py::test_dupes\nLarge inputs: tests/test_a.py::test_big\n"
                  "Unexpected values: tests/test_a.py::test_odd\n")


def report(coverage, scenarios=SCENARIO_LINES):
    return ("## Summary\nx\n## Tests created\nx\n## Coverage\n%s\n## Scenario coverage\n%s\n## Execution results\nx\n## Gaps\nnone\n"
            % (coverage, scenarios))


class TestCoverageRules(unittest.TestCase):
    FULL = "AC-1 -> tests/test_a.py::test_one\nAC-2 -> tests/test_a.py::test_two\nAC-10 -> tests/test_a.py::test_ten\n"

    def test_every_ac_needs_a_named_test(self):
        self.assertEqual(validators.testagent_semantic_errors(report(self.FULL), SPEC_FOR_COVERAGE), [])
        errs = validators.coverage_errors(report("AC-1 -> tests/test_a.py::test_one\nAC-10 -> tests/test_a.py::test_ten"), SPEC_FOR_COVERAGE)
        self.assertEqual(len(errs), 1)
        self.assertIn("AC-2", errs[0])

    def test_ac_id_is_matched_exactly_not_as_a_prefix(self):
        # AC-10 is mapped but AC-1 is not: "AC-10" must not satisfy AC-1
        errs = validators.coverage_errors(report("AC-10 -> tests/test_a.py::test_ten\nAC-2 -> tests/test_a.py::test_two"), SPEC_FOR_COVERAGE)
        self.assertEqual(len(errs), 1)
        self.assertIn("AC-1 ", errs[0] + " ")

    def test_mapping_without_a_test_name_is_rejected(self):
        errs = validators.coverage_errors(report("AC-1 covered\nAC-2 see above\nAC-10 per spec"), SPEC_FOR_COVERAGE)
        self.assertEqual(len(errs), 3)

    def test_missing_coverage_section_fails_every_ac(self):
        self.assertEqual(len(validators.coverage_errors("## Summary\nx\n", SPEC_FOR_COVERAGE)), 3)

    def test_scenario_checklist_needs_every_class(self):
        lines = SCENARIO_LINES.replace("Duplicates: tests/test_a.py::test_dupes\n", "")
        errs = validators.scenario_errors(report(self.FULL, lines))
        self.assertEqual(len(errs), 1)
        self.assertIn("duplicates", errs[0])
        self.assertEqual(len(validators.scenario_errors("## Summary\nx\n")), len(validators.SCENARIOS))

    def test_na_needs_a_real_reason(self):
        ok = SCENARIO_LINES.replace("Boundary: tests/test_a.py::test_max", "Boundary: N/A: the feature has no numeric limits")
        self.assertEqual(validators.scenario_errors(report(self.FULL, ok)), [])
        for bad in ("Boundary: N/A", "Boundary: N/A: none", "Boundary: nothing to say"):
            errs = validators.scenario_errors(report(self.FULL, SCENARIO_LINES.replace("Boundary: tests/test_a.py::test_max", bad)))
            self.assertEqual(len(errs), 1, bad)
            self.assertIn("boundary", errs[0])

    def test_scenario_lines_accept_bullets_bold_and_tables(self):
        styled = ("- **Positive**: tests/test_a.py::test_ok\n1. Negative: tests/test_a.py::test_bad\n| Boundary | tests/test_a.py::test_max |\n"
                  "* Invalid input: tests/test_a.py::test_invalid\nError handling: tests/test_a.py::test_err\n"
                  "Empty values: tests/test_a.py::test_empty\nNull values: tests/test_a.py::test_none\n"
                  "Duplicates: tests/test_a.py::test_dupes\nLarge inputs: tests/test_a.py::test_big\n"
                  "Unexpected values: tests/test_a.py::test_odd\n")
        self.assertEqual(validators.scenario_errors(report(self.FULL, styled)), [])

    def test_report_needs_the_scenario_coverage_heading(self):
        self.assertEqual(validators.v_testagent(report(self.FULL)), [])
        self.assertTrue(any("Scenario coverage" in e for e in validators.v_testagent(
            "## Summary\nx\n## Tests created\nx\n## Coverage\nx\n## Execution results\nx\n## Gaps\nx\n")))

    def test_user_facing_spec_needs_screens_and_journeys(self):
        base = ("## Goal\nx\nUser-facing: yes\n## Acceptance criteria\nAC-1: a\n## Scenarios\nx\n## Regression risks\nx\n## Open questions\nx\n")
        errs = validators.v_spec(base)
        self.assertTrue(any("Screens" in e for e in errs) and any("User journeys" in e for e in errs))
        full = base + "## Screens\nS-1: /x (new) - page\n## User journeys\nJ-1 (AC-1): 1. open /x. Result: it loads\n"
        self.assertEqual(validators.v_spec(full), [])
        self.assertEqual(validators.v_spec(base.replace("yes", "no")), [])
        self.assertEqual(validators.v_spec(SPEC), [])


def good_plan():
    return {"screens": [{"id": "S-1", "path": "/new", "changed": True, "compare_with": "S-9"},
                        {"id": "S-9", "path": "/old", "changed": False}],
            "journeys": [{"id": "J-1", "name": "open", "steps": [{"do": "goto", "path": "/new"},
                                                                 {"do": "click", "role": "button", "name": "Go"},
                                                                 {"do": "expect_visible", "text": "Done"}]}]}


class TestBrowserPlan(unittest.TestCase):
    def test_good_plan_is_valid(self):
        self.assertEqual(browser_check.validate_plan(good_plan(), SPEC_UI), [])

    def errors(self, mutate, spec=None):
        plan = good_plan()
        mutate(plan)
        return browser_check.validate_plan(plan, SPEC_UI if spec is None else spec)

    def test_structure_errors(self):
        self.assertTrue(browser_check.validate_plan([], ""))
        self.assertTrue(self.errors(lambda p: p.update(screens=[])))
        self.assertTrue(self.errors(lambda p: p.update(journeys=[])))
        self.assertTrue(self.errors(lambda p: p["screens"][0].update(path="new")))
        self.assertTrue(self.errors(lambda p: p["journeys"][0].update(steps=[])))

    def test_step_errors(self):
        self.assertTrue(any("unknown action" in e for e in self.errors(lambda p: p["journeys"][0]["steps"].append({"do": "teleport"}))))
        self.assertTrue(any("needs a target" in e for e in self.errors(lambda p: p["journeys"][0]["steps"].append({"do": "click"}))))
        self.assertTrue(any("missing 'value'" in e for e in self.errors(
            lambda p: p["journeys"][0]["steps"].append({"do": "fill", "label": "Email"}))))
        self.assertTrue(any("missing 'path'" in e for e in self.errors(lambda p: p["journeys"][0]["steps"].append({"do": "goto"}))))
        self.assertEqual(self.errors(lambda p: p["journeys"][0]["steps"].append({"do": "press", "key": "Tab"})), [])

    def test_changed_screen_must_name_an_existing_screen_to_compare_with(self):
        self.assertTrue(self.errors(lambda p: p["screens"][0].pop("compare_with")))
        self.assertTrue(self.errors(lambda p: p["screens"][0].update(compare_with="S-404")))
        self.assertTrue(self.errors(lambda p: p["screens"][0].update(compare_with="S-1")))  # compares with itself (changed)
        self.assertTrue(self.errors(lambda p: p["screens"][0].update(compare_with="none")))  # no reason given
        self.assertEqual(self.errors(lambda p: p["screens"][0].update(compare_with="none", compare_reason="the app has no other screens")), [])

    def test_plan_must_cover_the_specs_screens_and_journeys(self):
        errs = self.errors(lambda p: (p["screens"].pop(0), p["screens"][0].update(compare_with=None)))
        self.assertTrue(any("spec screen S-1" in e for e in errs))
        errs = self.errors(lambda p: p["journeys"][0].update(id="J-7"))
        self.assertTrue(any("spec journey J-1" in e for e in errs))

    def test_service_commands_follow_the_command_policy(self):
        self.assertTrue(any("refused" in e for e in self.errors(lambda p: p.update(services=[{"command": "npm install && npm run dev"}]))))
        self.assertTrue(any("refused" in e for e in self.errors(lambda p: p.update(services=[{"command": "git push origin main"}]))))
        self.assertTrue(self.errors(lambda p: p.update(services=[{"name": "x"}])))
        self.assertEqual(self.errors(lambda p: p.update(services=[{"command": "npm run dev", "cwd": "frontend"}])), [])

    def test_invalid_ignore_regex_is_rejected(self):
        self.assertTrue(self.errors(lambda p: p.update(ignore={"console": ["("]})))

    def test_plan_file_errors(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        path = os.path.join(tmp, "browser-plan.json")
        self.assertTrue(any("required" in e for e in browser_check.plan_file_errors(path, SPEC_UI)))
        write(path, "{not json")
        self.assertTrue(any("not valid JSON" in e for e in browser_check.plan_file_errors(path, SPEC_UI)))
        write(path, json.dumps(good_plan()))
        self.assertEqual(browser_check.plan_file_errors(path, SPEC_UI), [])


class TestBrowserHelpers(unittest.TestCase):
    def test_services_come_from_the_plan_or_the_repository_run_command(self):
        facts = {"commands": [{"kind": "run", "command": "uv run dev", "cwd": "backend", "tool_available": True},
                              {"kind": "run", "command": "npm run dev", "cwd": "frontend", "tool_available": True},
                              {"kind": "test", "command": "pytest", "cwd": "backend", "tool_available": True}]}
        svc = browser_check.resolve_services({}, facts)
        self.assertEqual([(s["command"], s["cwd"], s["base"]) for s in svc], [("npm run dev", "frontend", True)])
        own = browser_check.resolve_services({"services": {"command": "python -m http.server 9", "name": "web x!"}}, facts)
        self.assertEqual((own[0]["command"], own[0]["name"], own[0]["base"]), ("python -m http.server 9", "webx", True))
        with self.assertRaises(browser_check.BrowserUnavailable):
            browser_check.resolve_services({}, {"commands": [{"kind": "test", "command": "pytest", "cwd": ".", "tool_available": True}]})

    def test_url_from_dev_server_output(self):
        self.assertEqual(browser_check.url_from_log("  VITE ready\n  \x1b[32m➜\x1b[0m  Local:   http://localhost:5173/\n"), "http://localhost:5173")
        self.assertEqual(browser_check.url_from_log("listening on http://0.0.0.0:3000"), "http://127.0.0.1:3000")
        self.assertIsNone(browser_check.url_from_log("compiling..."))


def shot(vp, sid, **kw):
    e = {"viewport": vp, "id": sid, "path": "/" + sid, "status": 200, "load_error": None, "screenshot": "%s-%s.png" % (vp, sid),
         "overflow": {"horizontal": False}, "console": [], "page_errors": [], "failed_requests": [],
         "a11y": {"engine": "axe-core", "violations": []}}
    e.update(kw)
    return e


def journey(vp, jid, ok=True, **kw):
    e = {"viewport": vp, "id": jid, "ok": ok, "steps": [{"i": 1, "do": "goto", "ok": ok, "error": None if ok else "boom"}],
         "console": [], "page_errors": [], "failed_requests": []}
    e.update(kw)
    return e


def clean_results(plan):
    return {"screens": [shot(v["name"], s["id"]) for v in browser_check.VIEWPORTS for s in plan["screens"]],
            "journeys": [journey(v["name"], j["id"]) for v in browser_check.VIEWPORTS for j in plan["journeys"]]}


class TestBrowserEvaluate(unittest.TestCase):
    def setUp(self):
        self.plan = good_plan()

    def evaluate(self, mutate=None, plan=None):
        results = clean_results(plan or self.plan)
        if mutate:
            mutate(results)
        return browser_check.evaluate(results, plan or self.plan)[0]

    def sev(self, findings, category):
        return sorted(f["severity"] for f in findings if f["category"] == category)

    def test_clean_run_has_no_findings(self):
        self.assertEqual(self.evaluate(), [])

    def test_phone_overflow_is_high_desktop_is_medium(self):
        def m(r):
            bad = {"horizontal": True, "scrollWidth": 800, "viewportWidth": 390, "offenders": [{"selector": "div.wide", "right": 800}]}
            r["screens"][0]["overflow"] = bad                           # phone S-1
            r["screens"][2]["overflow"] = dict(bad, viewportWidth=1440)  # desktop S-1
        self.assertEqual(self.sev(self.evaluate(m), "overflow"), ["HIGH", "MEDIUM"])

    def test_missing_viewport_meta_is_reported_on_phone_only(self):
        def m(r):
            r["screens"][0]["overflow"] = {"horizontal": False, "viewportMeta": False}  # phone S-1
            r["screens"][2]["overflow"] = {"horizontal": False, "viewportMeta": False}  # desktop S-1: not a problem there
            r["screens"][1]["overflow"] = {"horizontal": False, "viewportMeta": True}   # phone S-9 has the tag
        self.assertEqual(self.sev(self.evaluate(m), "responsive"), ["MEDIUM"])

    def test_console_and_page_errors(self):
        def m(r):
            r["screens"][0]["console"] = [{"type": "error", "text": "TypeError: x is undefined"},
                                          {"type": "error", "text": "Failed to load resource: the server responded with 404"}]
            r["screens"][1]["page_errors"] = ["Uncaught ReferenceError: y"]
        f = self.evaluate(m)
        self.assertEqual(self.sev(f, "console"), ["HIGH", "MEDIUM"])  # the "Failed to load resource" line is the network finding's job

    def test_network_severities(self):
        def m(r):
            r["screens"][0]["failed_requests"] = [
                {"url": "http://a/api", "method": "GET", "status": 500}, {"url": "http://a/x", "method": "GET", "status": 404},
                {"url": "http://a/me", "method": "GET", "status": 401}, {"url": "http://a/favicon.ico", "method": "GET", "status": 404},
                {"url": "http://a/y", "method": "POST", "status": None, "failure": "net::ERR_CONNECTION_REFUSED"},
                {"url": "http://a/z", "method": "GET", "status": None, "failure": "net::ERR_ABORTED"}]
        self.assertEqual(self.sev(self.evaluate(m), "network"), ["HIGH", "LOW", "LOW", "MEDIUM", "MEDIUM"])

    def test_accessibility_impacts(self):
        def m(r):
            r["screens"][0]["a11y"]["violations"] = [
                {"id": "image-alt", "impact": "critical", "help": "Images need alt", "nodes": 2, "targets": ["img"]},
                {"id": "region", "impact": "moderate", "help": "Use landmarks", "nodes": 1, "targets": ["div"]},
                {"id": "x", "impact": "minor", "help": "minor", "nodes": 1, "targets": []}]
        self.assertEqual(self.sev(self.evaluate(m), "a11y"), ["HIGH", "LOW", "MEDIUM"])

    def test_keyboard_findings(self):
        def m(r):
            r["screens"][2]["keyboard"] = {"unreachable": ['div "Fake button"'], "trap": True, "trap_on": "input#a",
                                           "no_focus_indicator": ["a.link"]}
        self.assertEqual(self.sev(self.evaluate(m), "keyboard"), ["HIGH", "HIGH", "MEDIUM"])

    def test_failed_and_missing_journeys_and_screens(self):
        def m(r):
            r["journeys"][0] = journey("phone", "J-1", ok=False)   # phone J-1 fails
            r["journeys"].pop(1)                                    # desktop J-1 never ran
            r["screens"].pop(0)                                     # phone S-1 has no result
        f = self.evaluate(m)
        self.assertEqual(self.sev(f, "journey"), ["HIGH", "HIGH"])
        self.assertEqual(self.sev(f, "screenshot"), ["HIGH"])

    def test_journey_runtime_errors_count_too(self):
        def m(r):
            r["journeys"][0]["failed_requests"] = [{"url": "http://a/api", "method": "POST", "status": 502}]
        self.assertEqual(self.sev(self.evaluate(m), "network"), ["HIGH"])

    def test_missing_screenshot_and_load_error(self):
        def m(r):
            r["screens"][0].update(screenshot=None, load_error="net::ERR_CONNECTION_REFUSED")
        f = self.evaluate(m)
        self.assertEqual(self.sev(f, "load"), ["HIGH"])
        self.assertEqual(self.sev(f, "screenshot"), ["HIGH"])

    def test_ignore_list_waives_and_reports_it(self):
        plan = good_plan()
        plan["ignore"] = {"console": ["ResizeObserver"], "requests": ["/analytics"]}
        results = clean_results(plan)
        results["screens"][0]["console"] = [{"type": "error", "text": "ResizeObserver loop limit exceeded"}]
        results["screens"][0]["failed_requests"] = [{"url": "http://a/analytics", "method": "POST", "status": 500}]
        findings, waived = browser_check.evaluate(results, plan)
        self.assertEqual(findings, [])
        self.assertEqual(len(waived), 2)

    def test_style_differences_with_the_compared_screen_are_low(self):
        def m(r):
            same = {"button": {"font-size": "14px", "border-radius": "4px"}}
            r["screens"][2]["fingerprint"] = {"button": {"font-size": "16px", "border-radius": "4px"}}  # desktop S-1
            r["screens"][3]["fingerprint"] = same                                                         # desktop S-9
        f = self.evaluate(m)
        self.assertEqual(self.sev(f, "consistency"), ["LOW"])
        self.assertIn("font-size", f[0]["title"])


class TestBrowserRun(unittest.TestCase):
    """Orchestration with a fake runner (a Python script instead of Node + Playwright): proves the app is started and
    stopped, the plan reaches the runner, and results are judged. The real runner is covered by TestRealRunner."""
    FAKE = ("import json, sys, urllib.request\n"
            "cfg = json.load(open(sys.argv[1]))\n"
            "res = {'runner': {'browser': 'fake', 'a11y': 'fake'}, 'unavailable': None, 'screens': [], 'journeys': []}\n"
            "try:\n    urllib.request.urlopen(cfg['baseUrl'] + '/', timeout=5).read()\n"
            "except Exception as e:\n    res['unavailable'] = 'app not reachable from the runner: %s' % e\n"
            "for vp in cfg['viewports']:\n"
            "    for s in cfg['screens']:\n"
            "        res['screens'].append({'viewport': vp['name'], 'id': s['id'], 'path': s['path'], 'status': 200, 'load_error': None,\n"
            "            'screenshot': '%s-%s.png' % (vp['name'], s['id']), 'overflow': {'horizontal': False}, 'console': [],\n"
            "            'page_errors': [], 'failed_requests': [], 'a11y': {'engine': 'fake', 'violations': []}})\n"
            "    for j in cfg['journeys']:\n"
            "        ok = j['id'] != 'J-FAIL'\n"
            "        res['journeys'].append({'viewport': vp['name'], 'id': j['id'], 'ok': ok, 'console': [], 'page_errors': [],\n"
            "            'failed_requests': [], 'steps': [{'i': 1, 'do': 'goto', 'ok': ok, 'error': None if ok else 'boom'}]})\n"
            "json.dump(res, open(cfg['outDir'] + '/results.json', 'w'))\n")

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.ws = os.path.join(self.tmp, "ws")
        os.makedirs(self.ws)
        write(os.path.join(self.tmp, "fake_runner.py"), self.FAKE)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.plan = good_plan()
        self.plan["services"] = [{"name": "web", "base": True, "cwd": ".", "ready_url": "http://127.0.0.1:%d/" % self.port,
                                  "command": '"%s" -m http.server %d --bind 127.0.0.1' % (PY, self.port)}]
        self.cfg = browser_check.settings({"browser": {"node_command": PY, "runner": os.path.join(self.tmp, "fake_runner.py"),
                                                       "start_timeout_seconds": 30, "run_timeout_seconds": 60}})

    def run_check(self, plan=None, cfg=None):
        path = os.path.join(self.tmp, "browser-plan.json")
        write(path, json.dumps(plan or self.plan))
        return browser_check.run(path, SPEC_UI, self.ws, os.path.join(self.tmp, "out"), {}, cfg or self.cfg, log=lambda m: None)

    def test_passes_and_stops_the_app(self):
        res = self.run_check()
        self.assertEqual((res["overall"], res["findings"]), ("passed", []), res.get("reason"))
        self.assertEqual((res["screens_checked"], res["journeys_run"]), (4, 2))
        self.assertEqual(res["base_url"], "http://127.0.0.1:%d" % self.port)
        for _ in range(20):  # the process tree is killed in the background
            if not browser_check._http_ok("http://127.0.0.1:%d/" % self.port):
                break
            time.sleep(0.25)
        self.assertFalse(browser_check._http_ok("http://127.0.0.1:%d/" % self.port), "the app was left running")

    def test_failing_journey_fails_the_check(self):
        self.plan["journeys"].append({"id": "J-FAIL", "steps": [{"do": "goto", "path": "/"}]})
        res = self.run_check()
        self.assertEqual(res["overall"], "failed")
        self.assertEqual({f["category"] for f in res["findings"]}, {"journey"})
        self.assertEqual(len(res["findings"]), 2)  # phone and desktop
        self.assertTrue(browser_check.consolidated_lines(res))
        self.assertIn("J-FAIL", browser_check.render_markdown(res, 1))

    def test_missing_node_is_unavailable_never_a_pass(self):
        res = self.run_check(cfg=dict(self.cfg, node_command="definitely-not-a-real-node-binary"))
        self.assertEqual(res["overall"], "unavailable")
        self.assertIn("Node.js was not found", res["reason"])
        self.assertEqual(browser_check.consolidated_lines(res), [])
        self.assertIn("NOT a pass", browser_check.render_markdown(res, 1))

    def test_app_that_never_starts_is_unavailable(self):
        self.plan["services"][0]["command"] = '"%s" -c "import sys; sys.exit(3)"' % PY
        res = self.run_check()
        self.assertEqual(res["overall"], "unavailable")
        self.assertIn("exited with code 3", res["reason"])

    def test_refused_service_command_fails_plan_validation(self):
        self.plan["services"][0]["command"] = "git push origin main"
        res = self.run_check()
        self.assertEqual(res["overall"], "failed")  # the plan itself is invalid: it is caught before anything starts
        self.assertTrue(any("refused" in f["title"] for f in res["findings"]))

    def test_invalid_plan_fails_before_starting_anything(self):
        res = self.run_check(plan={"screens": [], "journeys": []})
        self.assertEqual(res["overall"], "failed")
        self.assertTrue(res["findings"])

    def test_runner_that_crashes_is_unavailable(self):
        write(os.path.join(self.tmp, "crash.py"), "import sys\nsys.exit(9)\n")
        res = self.run_check(cfg=dict(self.cfg, runner=os.path.join(self.tmp, "crash.py")))
        self.assertEqual(res["overall"], "unavailable")
        self.assertIn("no results", res["reason"])


class TestRealRunner(unittest.TestCase):
    """Runs the real Node + Playwright runner. Skipped unless FACTORY_TEST_PLAYWRIGHT_DIR points at a folder whose
    node_modules contains playwright (with Chromium installed) and Node is on PATH."""
    NOMETA = '<!doctype html><html lang="en"><head><title>t</title></head><body><h1>No viewport tag</h1></body></html>'
    PAGE = ('<!doctype html><html><head><meta name="viewport" content="width=device-width, initial-scale=1"><title>t</title>'
            '<script>console.error("boom")</script></head><body><h1>Demo</h1>'
            '<img src="data:image/gif;base64,R0lGODlhAQABAAAAACH5BAEKAAEALAAAAAABAAEAAAICTAEAOw==">'
            '<div style="width:800px;height:20px;background:#ccc">wide</div><div role="button">Fake button</div>'
            '<button onclick="document.getElementById(\'out\').textContent=\'Done\'">Go</button><p id="out"></p></body></html>')

    @unittest.skipUnless(os.environ.get("FACTORY_TEST_PLAYWRIGHT_DIR") and shutil.which("node"),
                         "set FACTORY_TEST_PLAYWRIGHT_DIR (folder with node_modules/playwright) and install Node to run this")
    def test_real_browser_finds_the_planted_problems(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        write(os.path.join(tmp, "site", "index.html"), self.PAGE)
        write(os.path.join(tmp, "site", "nometa.html"), self.NOMETA)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        plan = {"services": [{"name": "web", "base": True, "cwd": "site", "ready_url": "http://127.0.0.1:%d/" % port,
                              "command": '"%s" -m http.server %d --bind 127.0.0.1' % (PY, port)}],
                "screens": [{"id": "S-1", "path": "/index.html", "changed": True, "compare_with": "none",
                             "compare_reason": "no other screens exist"},
                            {"id": "S-2", "path": "/nometa.html", "changed": True, "compare_with": "none",
                             "compare_reason": "no other screens exist"}],
                "journeys": [{"id": "J-1", "steps": [{"do": "goto", "path": "/index.html"},
                                                     {"do": "click", "role": "button", "name": "Go"},
                                                     {"do": "expect_visible", "text": "Done"}]}]}
        write(os.path.join(tmp, "browser-plan.json"), json.dumps(plan))
        old = os.environ.get("NODE_PATH")
        os.environ["NODE_PATH"] = os.path.join(os.environ["FACTORY_TEST_PLAYWRIGHT_DIR"], "node_modules")
        self.addCleanup(lambda: os.environ.pop("NODE_PATH", None) if old is None else os.environ.__setitem__("NODE_PATH", old))
        cfg = browser_check.settings({"browser": {"start_timeout_seconds": 30, "run_timeout_seconds": 180}})
        res = browser_check.run(os.path.join(tmp, "browser-plan.json"), "", tmp, os.path.join(tmp, "out"), {}, cfg, log=lambda m: None)
        self.assertNotEqual(res["overall"], "unavailable", res.get("reason"))
        self.assertEqual(res["overall"], "failed")
        by = {(f["category"], f["severity"]) for f in res["findings"]}
        self.assertIn(("overflow", "HIGH"), by)       # 800px block in a 390px viewport (S-1 has the viewport tag)
        meta = [f for f in res["findings"] if f["category"] == "responsive"]
        self.assertEqual([f["where"].split()[1] for f in meta], ["S-2"], meta)  # only the page without the viewport tag
        self.assertIn(("a11y", "HIGH"), by)           # image without alt
        self.assertIn(("console", "MEDIUM"), by)      # console.error("boom")
        self.assertIn(("keyboard", "HIGH"), by)       # role=button div that Tab cannot reach
        self.assertFalse([f for f in res["findings"] if f["category"] == "journey"], "the Go journey should pass")
        for name in ("phone-S-1.png", "desktop-S-1.png", "journey-phone-J-1.png", "journey-desktop-J-1.png"):
            with open(os.path.join(tmp, "out", name), "rb") as f:
                self.assertEqual(f.read(8), b"\x89PNG\r\n\x1a\n", name)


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
SPEC_UI = ("## Goal\nAdd a multiply page.\nUser-facing: yes\n## Scope\ncalc.py\n## Acceptance criteria\nAC-1: multiply(a, b) returns a*b\n"
           "AC-2: multiply(0, n) is 0\n## Scenarios\npositive, zero\n## Screens\nS-1: /index.html (new) - the calculator page\n"
           "## User journeys\nJ-1 (AC-1): 1. the user opens the page 2. sees the directory. Result: the page loads\n"
           "## Regression risks\nnone\n## Open questions\nNone\n")
TA = ("## Summary\ntests\n## Tests created\ntests/test_multiply.py\n"
      "## Coverage\nAC-1 -> tests/test_multiply.py::test_multiply\nAC-2 -> tests/test_multiply.py::test_zero\n"
      "## Scenario coverage\nPositive: tests/test_multiply.py::test_multiply\n"
      "Negative: N/A: the function has no rejection path in this version\n"
      "Boundary: tests/test_multiply.py::test_zero\nInvalid input: N/A: types are not validated in this version\n"
      "Error handling: N/A: the function raises no errors in this version\nEmpty values: N/A: no collection arguments are accepted\n"
      "Null values: N/A: None is not a supported operand here\nDuplicates: N/A: duplicates are not meaningful here\n"
      "Large inputs: tests/test_multiply.py::test_zero\nUnexpected values: N/A: unexpected types are out of scope\n"
      "## Execution results\n%s\n## Gaps\nnone\n")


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


AMEND_TEST = ("import unittest\nimport calc\n\n\nclass TestAmend%d(unittest.TestCase):\n    def test_amend%d(self):\n"
              "        self.assertEqual(calc.multiply(2, 3), 6)\n")


def amendment_numbers(task):
    """Amendment numbers listed in an agent's task (the Orchestrator adds '- Amendment N: ...' lines to every task once in force)."""
    return sorted({int(n) for n in re.findall(r"^- Amendment (\d+):", task, re.M)})


def spec_amended(task):
    nums = amendment_numbers(task)
    acs = "".join("AC-%d: amendment %d is honoured\n" % (2 + n, n) for n in nums)
    notes = "".join("Amendment %d: changed behaviour. Changed: none. Added: AC-%d. Removed: none.\n" % (n, 2 + n) for n in nums)
    return SPEC.replace("## Scenarios", acs + "## Scenarios") + "## Amendments\n" + notes


def coverage_report(task, execution):
    """The Test Agent's report, with a coverage line for every amendment criterion in force."""
    extra = "".join("AC-%d -> tests/test_multiply_amend%d.py::test_amend%d\n" % (2 + n, n, n) for n in amendment_numbers(task))
    return (TA % execution).replace("## Scenario coverage", extra + "## Scenario coverage")


class Stub:
    def __init__(self):
        self.calls, self.tasks, self.fail_roles = [], [], set()
        self.hooks = {}  # role -> callable, run once on that role's next model call (used to change the request mid-run)
        self.security_mode, self.approver_mode = "round1_changes", "approve"
        self.ui, self.plan = False, None  # ui: the spec says User-facing: yes; plan: browser-plan.json the Test Agent writes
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
                if step == 0:
                    stub.tasks.append((role, msgs[1]["content"]))
                hook = stub.hooks.pop(role, None)
                if hook:
                    hook()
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
        elif role == "spec_writer" and "REVISE" in task:
            s = [act(action="read_file", path="@job/spec-before-amendment-1.md"), put("@job/spec.md", spec_amended(task)), FIN]
        elif role == "spec_writer":
            s = [act(action="read_file", path="@job/repository-profile.md"), put("@job/spec.md", SPEC_UI if self.ui else SPEC), FIN]
        elif role == "builder" and "AMENDMENT" in task:
            n = max(amendment_numbers(task) or [1])
            s = [act(action="read_file", path="calc.py"), put("calc.py", CALC_V1 + "\n\ndef amended():\n    return %d\n" % n),
                 put("@job/build.md", BUILD + "## Amendment %d\nadded amended()\n" % n), commit("apply amendment %d" % n), FIN]
        elif role == "test_agent" and "AMENDMENT" in task:
            n = max(amendment_numbers(task) or [1])
            s = [put("tests/test_multiply_amend%d.py" % n, AMEND_TEST % (n, n)),
                 put("@job/test-agent.md", coverage_report(task, "not yet executed against the implementation")),
                 commit("add amendment %d tests" % n), FIN]
        elif role == "builder" and "REWORK" in task:
            s = [act(action="read_file", path="@job/round-1/consolidated-findings.md"), put("calc.py", CALC_V2),
                 put("@job/build.md", BUILD + "## Round 1 rework\nvalidated input\n"), commit("validate input"), FIN]
        elif role == "builder":
            s = [act(action="read_file", path="calc.py"), put("calc.py", CALC_V1), put("@job/build.md", BUILD),
                 commit("add multiply"), FIN]
        elif role == "test_agent" and "WRITE mode" in task:
            s = [put("tests/test_multiply.py", TEST_CODE), put("@job/test-agent.md", TA % "not yet executed against the implementation")]
            if self.ui:
                s.append(put("@job/browser-plan.json", json.dumps(self.plan)))
            s += [commit("add multiply tests"), FIN]
        elif role == "test_agent":
            s = [act(action="run", command=unittest_cmd), put("@job/test-agent.md", coverage_report(task, "ran unittest discover: exit 0")), FIN]
        elif role == "approver":
            text = ("APPROVE\n\n## Reason\nall reviews pass and tests ran" if self.approver_mode == "approve"
                    else "ESCALATE\n\n## Reason\na human should look at this")
            s = [act(action="read_file", path="@job/spec.md"), put("@job/decision.md", text), FIN]
        else:  # reviewers
            m = re.search(r"review round (\d+) as the (\w+) reviewer", task)
            rnd, key = int(m.group(1)), m.group(2)
            verdict = "PASS"
            if key == "security":
                if self.security_mode == "garbage":
                    return "I think it is fine, no further comment."
                if self.security_mode == "always_changes" or (self.security_mode == "round1_changes" and rnd == 1):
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


class TestDelivery(unittest.TestCase):
    def test_settings_defaults_and_validation(self):
        cfg = delivery.settings({})
        self.assertEqual((cfg["mode"], cfg["remote"], cfg["draft"]), ("merge", "origin", False))
        cfg = delivery.settings({"delivery": {"mode": "Pull-Request", "draft": "true", "gh_command": "gh"}})
        self.assertEqual((cfg["mode"], cfg["draft"], cfg["gh_argv"]), ("pull_request", True, ["gh"]))
        with self.assertRaises(delivery.DeliveryError):
            delivery.settings({"delivery": {"mode": "push-to-main"}})

    def test_only_factory_branches_are_ever_pushed(self):
        for bad in ("main", "develop", "feature/x"):
            with self.assertRaises(gitops.GitError):
                gitops.push_branch(os.getcwd(), "origin", bad)

    def test_title_is_one_line_and_bounded(self):
        self.assertEqual(delivery.pr_title("Add   a\nthing"), "Add a thing")
        self.assertLessEqual(len(delivery.pr_title("x " * 100)), 72)

    def test_body_lists_evidence_and_no_secrets(self):
        meta = {"id": "001-demo", "feature": "Add demo"}
        body = delivery.pr_body(meta, ["AC-1: it works"], "all good", [{"round": 1, "reviews": {"qa": "PASS", "ux": "not_required"}}],
                                "passed", "not_required", None)
        for text in ("Add demo", "AC-1: it works", "qa PASS", "Test execution: **passed**", "Approved by the automatic approver", "read the diff"):
            self.assertIn(text, body)
        self.assertNotIn("ux", body.split("Round 1 reviews:")[1].split("\n")[0])


WORKER = r'''
import json, os, sys
sys.path.insert(0, %(root)r)
from core.filelock import FileLock
from core.orchestrator import Board
mode, path, n, tag = sys.argv[1], sys.argv[2], int(sys.argv[3]), sys.argv[4]
if mode == "counter":
    for _ in range(n):
        with FileLock(path + ".lock", timeout=60):
            v = int(open(path).read() or 0) if os.path.exists(path) else 0
            open(path, "w").write(str(v + 1))
else:
    board = Board(path)
    for i in range(n):
        jid = "%%s-%%d" %% (tag, i)
        board.add({"id": jid, "status": "in_progress", "stage": "queued", "n": 0})
        for k in range(3):
            board.patch(jid, lambda j, k=k: j.update(n=j["n"] + 1))
'''


class TestFileLock(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.script = os.path.join(self.tmp, "worker.py")
        write(self.script, WORKER % {"root": ROOT})

    def spawn(self, mode, path, n, count=4):
        procs = [subprocess.Popen([PY, self.script, mode, path, str(n), "p%d" % i]) for i in range(count)]
        self.assertEqual([p.wait(timeout=300) for p in procs], [0] * count)

    def test_read_modify_write_is_exclusive_across_processes(self):
        counter = os.path.join(self.tmp, "counter.txt")
        self.spawn("counter", counter, 25)
        self.assertEqual(int(read(counter)), 100)  # no lost update

    def test_board_updates_from_several_processes_are_never_lost(self):
        path = os.path.join(self.tmp, "board.json")
        self.spawn("board", path, 8)
        jobs = json.loads(read(path))["jobs"]
        self.assertEqual(len(jobs), 32)
        self.assertEqual(len({j["id"] for j in jobs}), 32)
        self.assertTrue(all(j["n"] == 3 for j in jobs))

    def test_reentrant_in_one_process_and_times_out_when_held_elsewhere(self):
        path = os.path.join(self.tmp, "x.lock")
        with filelock.FileLock(path):
            with filelock.FileLock(path):
                self.assertTrue(os.path.exists(path))
            self.assertTrue(os.path.exists(path))
        self.assertFalse(os.path.exists(path))
        holder = subprocess.Popen([PY, "-c", "import sys,time;open(sys.argv[1],'w').write(str(__import__('os').getpid()));time.sleep(30)", path])
        self.addCleanup(holder.kill)
        deadline = time.time() + 10
        while not os.path.exists(path) and time.time() < deadline:
            time.sleep(0.05)
        with self.assertRaises(filelock.LockTimeout):
            with filelock.FileLock(path, timeout=0.5):
                pass

    def test_a_lock_left_by_a_dead_process_is_taken_over(self):
        path = os.path.join(self.tmp, "dead.lock")
        gone = subprocess.Popen([PY, "-c", "pass"])
        gone.wait()
        write(path, str(gone.pid))
        with filelock.FileLock(path, timeout=5):
            pass
        write(path, str(os.getpid()))   # a leftover of our own pid (crashed thread) is stale too
        with filelock.FileLock(path, timeout=5):
            pass
        self.assertFalse(os.path.exists(path))


class TestTestCounts(unittest.TestCase):
    def check(self, text, passed, failed, skipped=0):
        r = testcounts.parse(text)
        self.assertIsNotNone(r, text)
        self.assertEqual((r["passed"], r["failed"], r["skipped"], r["total"]), (passed, failed, skipped, passed + failed + skipped))

    def test_runners(self):
        self.check("....\nRan 16 tests in 0.004s\n\nOK\n", 16, 0)
        self.check("Ran 16 tests in 0.1s\n\nFAILED (failures=2, errors=1, skipped=1)\n", 12, 3, 1)
        self.check("Ran 5 tests in 0.1s\n\nOK (skipped=2)\n", 3, 0, 2)
        self.check("=== 2 failed, 14 passed, 1 skipped in 0.31s ===", 14, 2, 1)
        self.check("16 passed in 0.02s", 16, 0)
        self.check("Tests:       1 failed, 2 skipped, 14 passed, 17 total\nTime: 1s", 14, 1, 2)
        self.check("      Tests  2 failed | 14 passed | 1 skipped (17)\n", 14, 2, 1)
        self.check("  14 passing (30ms)\n  2 failing\n  1 pending\n", 14, 2, 1)
        self.check("[INFO] Tests run: 3, Failures: 0, Errors: 0, Skipped: 0, Time elapsed: 0.1 s\n[INFO] Tests run: 16, Failures: 2, Errors: 1, Skipped: 1\n", 12, 3, 1)

    def test_unrecognised_output_is_none_not_a_guess(self):
        for text in ("", "ok  \texample.com/pkg\t0.2s\n", "Ran 3 tests in 0.1s\n"):
            self.assertIsNone(testcounts.parse(text), text)

    def test_combine(self):
        a, b = testcounts.parse("Ran 4 tests in 1s\n\nOK\n"), testcounts.parse("2 failed, 3 passed in 1s")
        self.assertEqual(testcounts.combine([a, None, b]), {"passed": 7, "failed": 2, "skipped": 0, "total": 9})
        self.assertIsNone(testcounts.combine([None, None]))


class TestUsage(unittest.TestCase):
    PRICES = {"a": (1.0, 2.0), "b": None}

    def test_cost_from_prices_and_never_free_when_unpriced(self):
        recs = [{"alias": "a", "prompt_tokens": 1_000_000, "completion_tokens": 500_000}]
        s = usage.summarize(recs, self.PRICES)
        self.assertEqual((s["cost_usd"], s["cost_complete"], s["calls"]), (2.0, True, 1))
        self.assertEqual(usage.money(s), "$2.00 so far")
        s = usage.summarize(recs + [{"alias": "b", "prompt_tokens": 10, "completion_tokens": 10, "estimated": True}], self.PRICES)
        self.assertEqual((s["cost_usd"], s["cost_complete"]), (2.0, False))
        self.assertIn("some models unpriced", usage.money(s))
        self.assertIn("1 of 2 calls estimated", usage.money(s))
        s = usage.summarize([{"alias": "b", "prompt_tokens": 1500, "completion_tokens": 500}], self.PRICES)
        self.assertIsNone(s["cost_usd"])
        self.assertEqual(usage.money(s), "unpriced (2,000 tokens)")
        self.assertEqual(usage.summarize([], self.PRICES)["cost_usd"], 0.0)

    def test_merge_and_roundtrip_through_the_jsonl_file(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        path = os.path.join(tmp, "j", "usage.jsonl")
        usage.record(path, alias="a", prompt_tokens=100, completion_tokens=50, estimated=False)
        usage.record(path, alias="a", prompt_tokens=10, completion_tokens=5, estimated=True)
        with open(path, "a") as f:
            f.write("not json\n")
        s = usage.summarize(usage.read(path), self.PRICES)
        self.assertEqual((s["calls"], s["prompt_tokens"], s["estimated_calls"]), (2, 110, 1))
        m = usage.merge(s, usage.summarize([], self.PRICES))
        self.assertEqual(m["calls"], 2)


class TestAdapterUsage(unittest.TestCase):
    def serve(self, body):
        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())
        server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        return "http://127.0.0.1:%d/v1" % server.server_address[1]

    def test_backend_reported_usage_is_used_as_is(self):
        url = self.serve({"choices": [{"message": {"content": "hi"}}], "usage": {"prompt_tokens": 123, "completion_tokens": 7}})
        text, u = ModelAdapter("a", {"endpoint": url, "model": "m"}).chat_ex([{"role": "user", "content": "hello"}])
        self.assertEqual((text, u), ("hi", {"prompt_tokens": 123, "completion_tokens": 7, "estimated": False}))

    def test_missing_usage_is_estimated_and_flagged(self):
        url = self.serve({"choices": [{"message": {"content": "x" * 40}}]})
        _, u = ModelAdapter("a", {"endpoint": url, "model": "m"}).chat_ex([{"role": "user", "content": "y" * 80}])
        self.assertEqual(u, {"prompt_tokens": 20, "completion_tokens": 10, "estimated": True})

    def test_command_provider_is_estimated_and_prices_come_from_config(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        script = os.path.join(tmp, "m.py")
        write(script, "import sys; sys.stdin.read(); print('ok')\n")
        a = ModelAdapter("c", {"provider": "command", "command": '"%s" "%s"' % (PY, script)})
        self.assertTrue(a.chat_ex([{"role": "user", "content": "ping"}])[1]["estimated"])
        reg = ModelRegistry({"models": {"p": {"price_input_per_million": 0.5, "price_output_per_million": "1.5"}, "q": {}, "r": {"price_input_per_million": "x", "price_output_per_million": 1}}})
        self.assertEqual(reg.prices(), {"p": (0.5, 1.5), "q": None, "r": None})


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


class TestAmendments(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.am = amendments.Amendments(os.path.join(self.tmp, "jobs", "001-x", "amendments.json"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_amendments_are_numbered_and_capped(self):
        a, b = self.am.add("first change", 2), self.am.add("second change", 2)
        self.assertEqual((a["n"], b["n"], a["status"]), (1, 2, "pending"))
        with self.assertRaises(amendments.AmendError) as ctx:
            self.am.add("third change", 2)
        self.assertIn("amend.max_per_job", str(ctx.exception))
        with self.assertRaises(amendments.AmendError):
            self.am.add("   ", 5)
        self.assertEqual(len(self.am.items()), 2)

    def test_pending_items_form_one_batch_that_survives_a_crash(self):
        self.am.add("one", 9)
        self.am.add("two", 9)
        batch, items = self.am.claim_batch()
        self.assertEqual((batch, [i["n"] for i in items]), (1, [1, 2]))
        self.am.add("three", 9)                                              # arrives while batch 1 is being applied
        again, items = self.am.claim_batch()                                 # the crashed batch is finished first
        self.assertEqual((again, [i["n"] for i in items]), (1, [1, 2]))
        self.assertEqual([i["n"] for i in self.am.in_force()], [1, 2])       # agents see the batch in progress, not the waiting one
        self.am.mark_applied(1)
        batch, items = self.am.claim_batch()
        self.assertEqual((batch, [i["n"] for i in items]), (2, [3]))
        self.am.mark_applied(2)
        self.assertEqual(self.am.claim_batch(), (None, []))
        self.assertEqual(self.am.summary(), {"applied": 3, "pending": 0, "not_applied": 0})

    def test_late_items_are_marked_not_applied(self):
        self.am.add("too late", 9)
        self.assertEqual(self.am.mark_not_applied("the job was delivered first"), 1)
        self.assertEqual((self.am.unapplied(), self.am.summary()["not_applied"]), ([], 1))
        self.assertEqual(self.am.in_force(), [])

    def test_text_for_agents_lists_each_amendment(self):
        self.assertEqual(amendments.render_for_agents([]), "")
        self.am.add("make it\nfaster", 9)
        self.am.claim_batch()
        text = amendments.render_for_agents(self.am.in_force())
        self.assertIn("- Amendment 1: make it faster", text)
        self.assertIn("amendment wins", text)

    def test_cancel_request_file(self):
        path = os.path.join(self.tmp, "jobs", "001-x", "cancel.json")
        self.assertIsNone(amendments.cancel_requested(path))
        amendments.request_cancel(path, "wrong direction")
        self.assertEqual(amendments.cancel_requested(path)["reason"], "wrong direction")
        write(path, "not json")                                              # a damaged file still counts as a request
        self.assertEqual(amendments.cancel_requested(path), {"reason": ""})


class TestStatusHistory(unittest.TestCase):
    class Fake:
        def __init__(self, fdir):
            self.fdir = fdir

        def log(self, msg):
            pass

    @staticmethod
    def rep(t, tokens=100, usd=0.5, complete=True):
        return {"generated_epoch": t, "generated_at": "x", "station": "build", "task": {"index": 1, "total": 2, "title": "t"},
                "tests": {"text": "3 of 4 passing", "passing": 3, "total": 4}, "commits": 2,
                "cost": {"calls": 5, "prompt_tokens": tokens, "completion_tokens": 10, "estimated_calls": 5, "usd": usd, "complete": complete},
                "stuck_on": [], "queue": {"active_jobs": 1, "queued": 0}}

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.f = self.Fake(self.tmp)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_default_interval_is_one_minute(self):
        self.assertEqual(status_report.settings({})["interval_seconds"], 60)
        self.assertEqual(miniyaml.load(os.path.join(ROOT, "config", "runtime.yaml"))["status"]["interval_seconds"], 60)

    def test_row_carries_the_numbers_of_the_report(self):
        row = status_report.history_row(self.rep(1000, tokens=90))
        self.assertEqual((row["tokens"], row["calls"], row["cost_usd"], row["tests_passing"], row["tests_total"], row["commits"]),
                         (100, 5, 0.5, 3, 4, 2))
        self.assertEqual((row["station"], row["task"], row["running"]), ("build", "1 of 2", 1))

    def test_rows_accumulate_in_time_order_and_the_file_is_trimmed(self):
        path = status_report.history_path(self.f)
        for i in range(30):
            status_report.append_history(self.f, self.rep(1000 + i, tokens=i), keep=10)
        rows = status_report.read_history(path)
        self.assertLessEqual(len(rows), 12)                                  # trimmed in one go once it passes keep * 1.2
        self.assertGreaterEqual(len(rows), 10)
        self.assertEqual(rows[-1]["t"], 1029)                                # the newest is always kept
        self.assertEqual([r["t"] for r in rows], sorted(r["t"] for r in rows))
        self.assertIsNone(status_report.append_history(self.f, self.rep(5), keep=10))   # a clock that went backwards adds nothing
        self.assertEqual(status_report.read_history(path, last=3)[-1]["t"], 1029)

    def test_damaged_lines_are_skipped(self):
        path = status_report.history_path(self.f)
        status_report.append_history(self.f, self.rep(1000), keep=10)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("{broken\n\n")
        status_report.append_history(self.f, self.rep(1060), keep=10)
        self.assertEqual([r["t"] for r in status_report.read_history(path)], [1000, 1060])

    def test_table_says_unpriced_and_partial_cost_plainly(self):
        rows = [status_report.history_row(self.rep(1000, usd=None, complete=False)),
                status_report.history_row(self.rep(1060, usd=1.25, complete=False)),
                status_report.history_row(self.rep(1120, usd=2.0))]
        out = status_report.render_history(rows)
        self.assertIn("unpriced", out)
        self.assertIn("$1.25+", out)
        self.assertIn("$2.00", out)
        self.assertIn("no history yet", status_report.render_history([]))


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
        self.stub.tasks.clear()
        self.stub.hooks.clear()
        self.stub.fail_roles.clear()
        self.stub.security_mode, self.stub.approver_mode = "round1_changes", "approve"
        self.stub.ui, self.stub.plan = False, None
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
        self.assertEqual(json.loads(read(self.job_file(jid, "round-1", "browser-check.json")))["overall"], "not_required")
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

    # -- user-facing jobs: browser verification (fake runner; the real Node/Playwright runner has its own opt-in test)
    def ui_setup(self, extra_journeys=()):
        fake = os.path.join(self.tmp, "fake_runner.py")
        write(fake, TestBrowserRun.FAKE)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        plan = good_plan()
        plan["services"] = [{"name": "web", "base": True, "cwd": ".", "ready_url": "http://127.0.0.1:%d/" % port,
                             "command": '"%s" -m http.server %d --bind 127.0.0.1' % (PY, port)}]
        plan["journeys"] += list(extra_journeys)
        self.stub.ui, self.stub.plan, self.stub.security_mode = True, plan, "none"
        self.f.runtime["browser"] = {"node_command": PY, "runner": fake, "start_timeout_seconds": 30, "run_timeout_seconds": 60}

    def test_user_facing_job_is_browser_checked_before_reviews_and_merges(self):
        self.ui_setup()
        job = self.f.run_feature(self.repo, "Add a multiply page", verify=VERIFY)
        jid = job["id"]
        self.assertEqual((job["stage"], job["status"]), ("merged", "completed"), job["reason"])
        result = json.loads(read(self.job_file(jid, "round-1", "browser-check.json")))
        self.assertEqual((result["overall"], job["browser_check"]), ("passed", "passed"))
        self.assertTrue(os.path.exists(self.job_file(jid, "round-1", "browser-check.md")))
        self.assertTrue(os.path.exists(self.job_file(jid, "browser-plan.json")))
        for k in ("security", "qa", "code", "ux", "ui"):  # UX and UI reviewers ran because the spec is user-facing
            self.assertTrue(os.path.exists(self.job_file(jid, "round-1", "review-%s.md" % k)), k)

    def test_unavailable_browser_check_escalates_and_resume_retries_only_it(self):
        self.ui_setup()
        self.f.runtime["browser"]["node_command"] = "definitely-not-a-real-node-binary"
        job = self.f.run_feature(self.repo, "Add a multiply page", verify=VERIFY)
        jid = job["id"]
        self.assertEqual((job["stage"], job["status"], job["browser_check"]), ("needs-human", "needs-human", "unavailable"), job["reason"])
        self.assertIn("NOT treated as passed", job["reason"])
        self.assertNotIn("approver", self.stub.calls)
        self.assertFalse(os.path.exists(self.job_file(jid, "round-1", "review-security.md")))  # no tokens spent on reviews
        self.assertNotIn("multiply", read(os.path.join(self.repo, "calc.py")))
        builders = self.stub.calls.count("builder")
        self.f.runtime["browser"]["node_command"] = PY  # the environment is fixed
        job = self.f.resume(jid)[0]
        self.assertEqual((job["stage"], job["status"]), ("merged", "completed"), job["reason"])
        self.assertEqual(self.stub.calls.count("builder"), builders, "the builder must not be re-run")

    def test_failed_browser_journey_is_sent_to_the_builder_and_blocks_at_the_limit(self):
        self.ui_setup(extra_journeys=[{"id": "J-FAIL", "steps": [{"do": "goto", "path": "/"}]}])
        job = self.f.run_feature(self.repo, "Add a multiply page", verify=VERIFY)
        jid = job["id"]
        self.assertEqual(job["status"], "needs-human", job["reason"])
        self.assertIn("browser verification failed", job["reason"])
        findings = read(self.job_file(jid, "round-1", "consolidated-findings.md"))
        self.assertIn("Browser verification failures", findings)
        self.assertIn("J-FAIL", findings)
        self.assertNotIn("approver", self.stub.calls)
        self.assertNotIn("multiply", read(os.path.join(self.repo, "calc.py")))

    def test_user_facing_spec_without_a_browser_plan_is_rejected_for_the_test_agent(self):
        self.ui_setup()
        self.stub.plan = {"screens": [], "journeys": []}  # an unusable plan every time the Test Agent writes one
        job = self.f.run_feature(self.repo, "Add a multiply page", verify=VERIFY)
        self.assertEqual(job["status"], "needs-human")
        self.assertIn("browser-plan.json", job["reason"])
        self.assertNotIn("approver", self.stub.calls)

    # -- delivery: approved jobs become a pull request (fake `gh`, real git push to a local bare remote)
    FAKE_GH = (
        "import json, os, sys\n"
        "d = os.path.dirname(os.path.abspath(__file__))\n"
        "a = sys.argv[1:]\n"
        "open(os.path.join(d, 'gh-calls.jsonl'), 'a').write(json.dumps(a) + '\\n')\n"
        "state = os.path.join(d, 'gh-pr.txt')\n"
        "if a[:2] == ['pr', 'view']:\n"
        "    if os.path.exists(state):\n"
        "        print(open(state).read().strip()); sys.exit(0)\n"
        "    sys.exit(1)\n"
        "if a[:2] == ['pr', 'create']:\n"
        "    if os.path.exists(os.path.join(d, 'gh-fail')):\n"
        "        sys.stderr.write('not logged in to any GitHub host\\n'); sys.exit(4)\n"
        "    body = a[a.index('--body-file') + 1]\n"
        "    open(os.path.join(d, 'gh-body.md'), 'w').write(open(body, encoding='utf-8').read())\n"
        "    url = 'https://github.com/acme/widgets/pull/7'\n"
        "    open(state, 'w').write(url); print(url); sys.exit(0)\n"
        "sys.exit(2)\n")

    def pr_setup(self, remote=True, draft=False, gh=None):
        self.gh_dir = os.path.join(self.tmp, "ghbin")
        os.makedirs(self.gh_dir)
        write(os.path.join(self.gh_dir, "gh.py"), self.FAKE_GH)
        self.remote = os.path.join(self.tmp, "remote.git")
        if remote:
            subprocess.run(["git", "init", "--bare", "-q", self.remote], check=True)
            subprocess.run(["git", "-C", self.repo, "remote", "add", "origin", self.remote], check=True)
        self.f.runtime["delivery"] = {"mode": "pull_request", "remote": "origin", "draft": draft,
                                      "gh_command": gh or [PY, os.path.join(self.gh_dir, "gh.py")], "timeout_seconds": 60}

    def gh_calls(self):
        path = os.path.join(self.gh_dir, "gh-calls.jsonl")
        return [json.loads(l) for l in read(path).splitlines()] if os.path.exists(path) else []

    def remote_branches(self):
        out = subprocess.run(["git", "-C", self.remote, "branch", "--list"], capture_output=True, text=True).stdout
        return {l.strip().lstrip("* ") for l in out.splitlines() if l.strip()}

    def test_approved_job_pushes_only_its_branch_and_opens_a_pull_request(self):
        self.pr_setup()
        job = self.f.run_feature(self.repo, "Add a multiply function to calc", verify=VERIFY)
        jid = job["id"]
        self.assertEqual((job["stage"], job["status"], job["decision"]), ("pr-opened", "completed", "APPROVE"), job["reason"])
        self.assertEqual(job["pr_url"], "https://github.com/acme/widgets/pull/7")
        self.assertEqual(self.remote_branches(), {"factory/" + jid})           # only the job branch left the machine
        create = next(c for c in self.gh_calls() if c[:2] == ["pr", "create"])
        self.assertEqual((create[create.index("--base") + 1], create[create.index("--head") + 1]), ("main", "factory/" + jid))
        self.assertNotIn("--draft", create)
        body = read(os.path.join(self.gh_dir, "gh-body.md"))
        for text in ("Add a multiply function to calc", "AC-1", "Test execution: **passed**", "Approved by the automatic approver", jid):
            self.assertIn(text, body)
        # nothing was merged locally and the user's checkout is untouched
        self.assertNotIn("multiply", read(os.path.join(self.repo, "calc.py")))
        self.assertEqual(read(os.path.join(self.repo, "notes.txt")), "my uncommitted notes\n")
        self.assertEqual(gitops.current_branch(self.repo), "main")
        self.assertEqual(self.f.meta(jid)["pull_request"]["url"], job["pr_url"])
        self.assertTrue(gitops.branch_exists(self.repo, "factory/" + jid))

    def test_draft_setting_opens_a_draft_pull_request(self):
        self.pr_setup(draft=True)
        self.stub.security_mode = "none"
        job = self.f.run_feature(self.repo, "Add a multiply function to calc", verify=VERIFY)
        self.assertEqual(job["stage"], "pr-opened", job["reason"])
        self.assertIn("--draft", next(c for c in self.gh_calls() if c[:2] == ["pr", "create"]))

    def test_pull_request_failure_keeps_the_branch_and_approve_retries_without_duplicating(self):
        self.pr_setup()
        self.stub.security_mode = "none"
        write(os.path.join(self.gh_dir, "gh-fail"), "x")
        job = self.f.run_feature(self.repo, "Add a multiply function to calc", verify=VERIFY)
        jid = job["id"]
        self.assertEqual((job["stage"], job["status"], job["decision"]), ("needs-human", "needs-human", "APPROVE"))
        self.assertIn("pushed but 'gh pr create' failed", job["reason"])
        self.assertIn("factory approve", job["reason"])
        self.assertFalse(job.get("pr_url"))
        self.assertEqual(self.remote_branches(), {"factory/" + jid})
        os.remove(os.path.join(self.gh_dir, "gh-fail"))
        job = self.f.approve_job(jid)
        self.assertEqual((job["stage"], job["status"]), ("pr-opened", "completed"), job["reason"])
        self.assertIn("Approved by a human", read(os.path.join(self.gh_dir, "gh-body.md")))
        self.assertEqual(sum(c[:2] == ["pr", "create"] for c in self.gh_calls()), 2)  # the failed attempt plus the one that worked
        self.assertEqual(self.remote_branches(), {"factory/" + jid})  # the retry pushed nothing extra
        self.assertEqual(job["pr_url"], "https://github.com/acme/widgets/pull/7")

    def test_existing_pull_request_is_reused_not_recreated(self):
        self.pr_setup()
        self.stub.security_mode = "none"
        write(os.path.join(self.gh_dir, "gh-pr.txt"), "https://github.com/acme/widgets/pull/3")
        job = self.f.run_feature(self.repo, "Add a multiply function to calc", verify=VERIFY)
        self.assertEqual((job["stage"], job["pr_url"]), ("pr-opened", "https://github.com/acme/widgets/pull/3"), job["reason"])
        self.assertFalse(any(c[:2] == ["pr", "create"] for c in self.gh_calls()))

    def test_escalated_job_approved_by_a_human_gets_a_pull_request(self):
        self.pr_setup()
        self.stub.security_mode, self.stub.approver_mode = "none", "escalate"
        job = self.f.run_feature(self.repo, "Add a multiply function to calc", verify=VERIFY)
        self.assertEqual((job["stage"], job["decision"]), ("needs-human", "ESCALATE"))
        self.assertEqual(self.gh_calls(), [])                                   # nothing opened without approval
        self.assertEqual(self.remote_branches(), set())
        job = self.f.approve_job(job["id"])
        self.assertEqual((job["stage"], job["status"]), ("pr-opened", "completed"), job["reason"])
        self.assertIn("Approved by a human", read(os.path.join(self.gh_dir, "gh-body.md")))

    def test_missing_remote_or_gh_escalates_before_anything_is_pushed(self):
        self.pr_setup(remote=False)
        self.stub.security_mode = "none"
        job = self.f.run_feature(self.repo, "Add a multiply function to calc", verify=VERIFY)
        self.assertEqual((job["stage"], job["decision"]), ("needs-human", "APPROVE"))
        self.assertIn("no git remote named 'origin'", job["reason"])
        self.assertTrue(gitops.branch_exists(self.repo, "factory/" + job["id"]))
        self.assertEqual(self.gh_calls(), [])
        subprocess.run(["git", "init", "--bare", "-q", self.remote], check=True)
        subprocess.run(["git", "-C", self.repo, "remote", "add", "origin", self.remote], check=True)
        self.f.runtime["delivery"]["gh_command"] = "definitely-not-a-real-gh"
        job = self.f.approve_job(job["id"])
        self.assertEqual(job["stage"], "needs-human")
        self.assertIn("GitHub CLI", job["reason"])
        self.assertEqual(self.remote_branches(), set())

    def test_bad_delivery_mode_is_rejected_before_any_work(self):
        self.f.runtime["delivery"] = {"mode": "ship_it"}
        with self.assertRaises(FactoryError) as ctx:
            self.f.create_job(self.repo, "Add a multiply function to calc", VERIFY)
        self.assertIn("delivery.mode", str(ctx.exception))
        self.assertEqual(self.stub.calls, [])

    # -- status report, token/cost accounting
    def test_factory_writes_its_own_status_report_with_numbers_from_the_run(self):
        models = self.f.registry.cfg["models"]["m"]
        models.update(price_input_per_million=1.0, price_output_per_million=2.0)
        self.f.runtime["status"] = {"team": "agent-grid"}
        self.stub.security_mode = "none"
        job = self.f.run_feature(self.repo, "Add a multiply function to calc", verify=VERIFY)
        self.assertEqual(job["stage"], "merged", job["reason"])
        lines = read(os.path.join(self.f.fdir, "status.md")).splitlines()
        self.assertRegex(lines[0], r"^# status · team agent-grid · \d\d:\d\d$")
        self.assertEqual([l.split()[0] for l in lines[1:]], ["task:", "station:", "tests:", "commits:", "cost:", "stuck"])
        rep = json.loads(read(os.path.join(self.f.fdir, "status.json")))
        self.assertEqual((rep["task"]["index"], rep["task"]["total"], rep["station"]), (1, 1, "done"))
        self.assertEqual(rep["tests"]["state"], "counts")                     # parsed from the unittest output itself
        self.assertTrue(rep["tests"]["passing"] == rep["tests"]["total"] >= 1, rep["tests"])
        self.assertIn("%d of %d passing" % (rep["tests"]["passing"], rep["tests"]["total"]), "\n".join(lines))
        self.assertGreaterEqual(rep["commits"], 2)                            # Builder + Test Agent branches
        self.assertGreater(rep["cost"]["usd"], 0)
        self.assertEqual((rep["cost"]["calls"], rep["cost"]["estimated_calls"]), (job["usage"]["calls"], job["usage"]["calls"]))
        self.assertIn("estimated from text length", rep["cost"]["text"])      # the stub reports no usage: never presented as measured
        self.assertEqual(rep["stuck_on"], [])
        self.assertTrue(lines[-1].endswith("nothing"))
        by_role = {r["role"] for r in usage.read(self.job_file(job["id"], "usage.jsonl"))}
        self.assertTrue({"builder", "test_agent", "spec_writer"} <= by_role, by_role)
        # no price configured -> unpriced, never free
        del models["price_input_per_million"], models["price_output_per_million"]
        rep = status_report.build(self.f)
        self.assertIsNone(rep["cost"]["usd"])
        self.assertTrue(rep["cost"]["text"].startswith("unpriced ("), rep["cost"]["text"])

    def test_status_report_says_what_is_stuck(self):
        self.stub.security_mode = "always_changes"
        job = self.f.run_feature(self.repo, "Add a multiply function to calc", verify=VERIFY)
        self.assertEqual(job["status"], "needs-human")
        rep = status_report.build(self.f)
        self.assertEqual(rep["station"], "needs human")
        self.assertIn(job["id"], rep["stuck_on"][0])
        self.assertIn("limit", rep["stuck_on"][0])
        self.assertNotIn("nothing", status_report.render_text(rep).splitlines()[-1])

    def test_status_report_flags_stalled_and_orphaned_jobs(self):
        jid = self.f.create_job(self.repo, "Add a multiply function to calc", VERIFY)
        self.assertIn("no process is running it", status_report.build(self.f)["stuck_on"][0])
        write(self.f.jf(jid, ".lock"), str(os.getpid()))                      # a live process holds the job
        self.assertEqual(status_report.build(self.f)["stuck_on"], [])
        late = status_report.build(self.f, now=time.time() + 3600)
        self.assertIn("no progress for", late["stuck_on"][0])
        self.assertEqual(late["task"]["title"], "Add a multiply function to calc")

    def test_backlog_position_gives_task_x_of_y(self):
        write(self.f.backlog_path, "# Backlog\n- [x] one (job 000-old)\n- [ ] Add a multiply function to calc\n- [ ] three\n")
        self.stub.security_mode = "none"
        self.f.run_next(self.repo, VERIFY)
        rep = status_report.build(self.f)
        self.assertEqual((rep["task"]["index"], rep["task"]["total"], rep["task"]["title"]), (2, 3, "Add a multiply function to calc"))
        self.assertIn("- [x] Add a multiply function to calc", read(self.f.backlog_path))

    # -- concurrent requests and the queue
    def test_concurrent_job_creation_never_reuses_an_id(self):
        ids, errors = [], []

        def go(i):
            try:
                ids.append(self.f.create_job(self.repo, "Feature %d" % i, VERIFY))
            except Exception as e:  # noqa: BLE001
                errors.append(e)
        threads = [threading.Thread(target=go, args=(i,)) for i in range(6)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(errors, [])
        self.assertEqual(len(set(ids)), 6)
        self.assertEqual(len(self.f.board.read()["jobs"]), 6)

    def kill_worker_of(self, qid):
        gone = subprocess.Popen([PY, "-c", "pass"])
        gone.wait()
        path = os.path.join(self.f.fdir, "queue.json")
        data = json.loads(read(path))
        for e in data["requests"]:
            if e["id"] == qid:
                e["worker_pid"] = gone.pid
        write(path, json.dumps(data))

    def test_queue_limits_concurrency_and_recovers_from_a_dead_worker(self):
        self.f.runtime["queue"] = {"max_concurrent": 1, "max_queued": 2}
        e1, p1 = self.f.submit_request(self.repo, "First", VERIFY)
        e2, p2 = self.f.submit_request(self.repo, "Second", VERIFY)
        self.assertEqual((p1, p2), (1, 2))
        with self.assertRaises(FactoryError) as ctx:
            self.f.submit_request(self.repo, "Third", VERIFY)
        self.assertIn("max_queued", str(ctx.exception))
        self.assertEqual(self.f.queue.claim(1)["id"], e1["id"])
        self.assertIsNone(self.f.queue.claim(1))                               # first is running: the second waits
        self.assertFalse(self.f.has_capacity())
        self.kill_worker_of(e1["id"])                                          # worker died before creating a job: back in line
        self.assertEqual(self.f.queue.claim(1)["id"], e1["id"])
        jid = self.f.create_job(self.repo, "First", VERIFY)
        self.f.queue.attach_job(e1["id"], jid)
        self.kill_worker_of(e1["id"])                                          # worker died after the job started
        reqs, active = self.f.queue.snapshot()
        self.assertEqual(([e["status"] for e in reqs], active), (["interrupted", "queued"], 0))
        self.assertEqual(self.f.queue.claim(1)["id"], e2["id"])                # the line moves on; resume continues the first

    def test_running_jobs_from_any_process_count_against_the_limit(self):
        self.f.runtime["queue"] = {"max_concurrent": 1}
        jid = self.f.create_job(self.repo, "Direct run", VERIFY)
        write(self.f.jf(jid, ".lock"), str(os.getpid()))
        self.assertFalse(self.f.has_capacity())
        self.assertIsNone(self.f.queue.claim(1))
        self.f.runtime["queue"] = {"max_concurrent": 2}
        self.assertTrue(self.f.has_capacity())

    def test_worker_runs_queued_requests_to_completion_in_order(self):
        self.stub.security_mode = "none"
        entry, position = self.f.submit_request(self.repo, "Add a multiply function to calc", VERIFY)
        self.assertEqual(position, 1)
        ran = self.f.work_queue(poll_seconds=0.05)
        self.assertEqual([j["status"] for j in ran], ["completed"])
        reqs, active = self.f.queue.snapshot()
        self.assertEqual((reqs[0]["status"], reqs[0]["job"], active), ("done", ran[0]["id"], 0))
        self.assertIn("multiply", read(os.path.join(self.repo, "calc.py")))
        self.assertEqual(self.f.queue.counts()["queued"], 0)

    def test_bad_request_is_refused_at_submit_time(self):
        with self.assertRaises(FactoryError):
            self.f.submit_request(self.tmp, "not a repo")
        self.f.runtime["delivery"] = {"mode": "ship_it"}
        with self.assertRaises(FactoryError):
            self.f.submit_request(self.repo, "x")
        self.assertEqual(self.f.queue.counts()["queued"], 0)

    def test_job_ids_are_sequential_and_never_overwritten(self):
        a = self.f.create_job(self.repo, "First feature", VERIFY)
        b = self.f.create_job(self.repo, "Second feature", VERIFY)
        self.assertTrue(a.startswith("001-") and b.startswith("002-"))

    # -- changing a request mid-way: amend (applied at a stage boundary) and cancel
    def current_job(self):
        return self.f.board.read()["jobs"][-1]["id"]

    def test_amendment_during_build_revises_the_spec_and_redoes_only_the_delta(self):
        self.stub.security_mode = "none"
        seen = {}
        self.stub.hooks["builder"] = lambda: seen.setdefault("res", self.f.amend_job(self.current_job(), "Also add an amended() helper"))
        job = self.f.run_feature(self.repo, "Add a multiply function to calc", verify=VERIFY)   # the hook fires while the builder works
        jid = job["id"]
        self.assertEqual((job["stage"], job["status"], job["decision"]), ("merged", "completed", "APPROVE"), job["reason"])
        self.assertFalse(seen["res"]["applied_now"])                            # a running job is never changed under an agent
        self.assertIn("next stage boundary", seen["res"]["note"])
        spec = read(self.job_file(jid, "spec.md"))
        self.assertIn("Amendment 1", spec)
        self.assertIn("AC-3", spec)
        self.assertNotIn("AC-3", read(self.job_file(jid, "spec-before-amendment-1.md")))   # the old spec is kept
        item = self.f.amendments(jid).items()[0]
        self.assertEqual((item["status"], item["batch"], job["amendments"]["applied"]), ("applied", 1, 1))
        for log in ("builder-amend1.log", "test_agent-amend1.log", "spec_writer-amend1.log"):  # the delta was rebuilt by those agents
            self.assertTrue(os.path.exists(self.job_file(jid, "logs", log)), log)
        self.assertEqual(self.stub.calls.count("repository_discovery"), 3)      # discovery was not redone
        self.assertEqual(self.stub.calls.count("spec_writer"), 6)               # written once, revised once
        delta_tasks = [t for r, t in self.stub.tasks if r in ("builder", "test_agent") and "AMENDMENT" in t]
        self.assertEqual(len(delta_tasks), 2)
        self.assertTrue(all("Amendment 1: Also add an amended() helper" in t for t in delta_tasks))   # every agent is told
        self.assertIn("def amended", read(os.path.join(self.repo, "calc.py")))
        self.assertTrue(os.path.exists(os.path.join(self.repo, "tests", "test_multiply_amend1.py")))
        self.assertEqual(job["round"], 1)                                       # nothing had been reviewed yet: no round was wasted
        # delivered: a further change is refused, and so is a cancel
        with self.assertRaises(FactoryError) as ctx:
            self.f.amend_job(jid, "one more thing")
        self.assertIn("already delivered", str(ctx.exception))
        with self.assertRaises(FactoryError):
            self.f.cancel_job(jid)
        # an amendment that was recorded too late is reported, not dropped silently
        self.f.amendments(jid).add("arrived after delivery", 9)
        self.f._late_amendments(jid)
        self.assertEqual(self.f.amendments(jid).items()[-1]["status"], "not_applied")
        self.assertIn("NOT applied", " ".join(self.f.board.get(jid)["warnings"]))

    def test_amendment_after_a_review_round_voids_that_round_and_resets_the_rework_budget(self):
        self.stub.hooks["security"] = lambda: self.f.amend_job(self.current_job(), "Also add an amended() helper")
        job = self.f.run_feature(self.repo, "Add a multiply function to calc", verify=VERIFY)
        jid = job["id"]
        self.assertEqual((job["stage"], job["status"]), ("merged", "completed"), job["reason"])
        meta = self.f.meta(jid)
        self.assertEqual((meta["round_floor"], meta["round_limit"]), (1, 3))    # round 1 judged the old spec; two fresh rounds are allowed
        self.assertEqual(job["round"], 2)
        self.assertFalse(os.path.exists(self.job_file(jid, "round-1", "consolidated-findings.md")))  # its findings were not sent to rework
        self.assertNotIn("REWORK", " ".join(t for r, t in self.stub.tasks if r == "builder"))
        self.assertTrue(os.path.exists(self.job_file(jid, "round-2", "review-security.md")))
        self.assertEqual(job["history"][0]["reviews"]["security"], "CHANGES")   # the voided round stays visible as evidence
        self.assertIn("Amendment 1", read(self.job_file(jid, "spec.md")))

    def test_amending_a_needs_human_job_continues_it_and_voids_the_old_approval(self):
        self.stub.security_mode, self.stub.approver_mode = "none", "escalate"
        job = self.f.run_feature(self.repo, "Add a multiply function to calc", verify=VERIFY)
        jid = job["id"]
        self.assertEqual((job["status"], job["decision"]), ("needs-human", "ESCALATE"))
        self.stub.approver_mode = "approve"
        res = self.f.amend_job(jid, "Also add an amended() helper")             # the job is not running: this continues it
        job = res["job"]
        self.assertTrue(res["applied_now"])
        self.assertEqual((job["stage"], job["status"], job["decision"]), ("merged", "completed", "APPROVE"), job["reason"])
        self.assertTrue(read(self.job_file(jid, "decision-before-amendment-1.md")).startswith("ESCALATE"))   # old verdict kept, not trusted
        self.assertTrue(read(self.job_file(jid, "decision.md")).startswith("APPROVE"))
        self.assertEqual(self.f.meta(jid)["round_floor"], 1)
        self.assertTrue(os.path.exists(self.job_file(jid, "round-2", "review-security.md")))
        self.assertEqual(self.stub.calls.count("approver"), 6)                  # asked again on the amended work, not reused

    def test_amendment_recorded_before_the_spec_exists_simply_reaches_the_spec_writer(self):
        self.stub.security_mode = "none"
        jid = self.f.create_job(self.repo, "Add a multiply function to calc", VERIFY)
        self.f.amendments(jid).add("Also add an amended() helper", 2)
        job = self.f.run_job(jid)
        self.assertEqual((job["stage"], job["status"]), ("merged", "completed"), job["reason"])
        self.assertFalse(os.path.exists(self.job_file(jid, "spec-before-amendment-1.md")))   # nothing to revise yet
        self.assertEqual(self.stub.calls.count("spec_writer"), 3)               # written once, already knowing
        spec_task = next(t for r, t in self.stub.tasks if r == "spec_writer")
        self.assertIn("Amendment 1: Also add an amended() helper", spec_task)
        self.assertEqual(self.f.amendments(jid).items()[0]["status"], "applied")

    def test_amendment_limit_refuses_more_and_points_to_cancel(self):
        jid = self.f.create_job(self.repo, "Add a multiply function to calc", VERIFY)
        self.f.amendments(jid).add("one", 2)
        self.f.amendments(jid).add("two", 2)
        with self.assertRaises(FactoryError) as ctx:
            self.f.amend_job(jid, "three")
        self.assertIn("cancel", str(ctx.exception))
        self.assertEqual(self.stub.calls, [])                                   # refused before any work was started

    def test_human_approve_is_refused_while_an_amendment_is_unapplied(self):
        self.stub.security_mode, self.stub.approver_mode = "none", "escalate"
        job = self.f.run_feature(self.repo, "Add a multiply function to calc", verify=VERIFY)
        self.f.amendments(job["id"]).add("a change nobody has applied yet", 2)
        with self.assertRaises(FactoryError) as ctx:
            self.f.approve_job(job["id"])
        self.assertIn("not applied yet", str(ctx.exception))
        self.assertNotIn("multiply", read(os.path.join(self.repo, "calc.py")))  # nothing was delivered

    def test_cancelling_a_running_job_stops_it_within_a_step_and_keeps_the_branch(self):
        self.stub.hooks["builder"] = lambda: self.f.cancel_job(self.current_job(), "wrong direction")
        job = self.f.run_feature(self.repo, "Add a multiply function to calc", verify=VERIFY)
        jid = job["id"]
        self.assertEqual((job["stage"], job["status"]), ("cancelled", "cancelled"), job["reason"])
        self.assertIn("wrong direction", job["reason"])
        self.assertNotIn("approver", self.stub.calls)
        self.assertNotIn("security", self.stub.calls)
        self.assertNotIn("multiply", read(os.path.join(self.repo, "calc.py")))  # nothing delivered
        self.assertTrue(gitops.branch_exists(self.repo, "factory/" + jid))      # the work done so far is kept
        self.assertFalse(os.path.isdir(self.f.ws(jid, "build")))                # the working copies are released
        self.assertEqual(self.stub.calls.count("builder"), 1)                   # it stopped at the next step, not after finishing
        with self.assertRaises(FactoryError):
            self.f.amend_job(jid, "too late")
        again = self.f.resume(jid)[0]                                           # a cancelled job stays cancelled
        self.assertEqual(again["status"], "cancelled")
        self.assertEqual(self.stub.calls.count("builder"), 1)

    def test_cancelling_a_job_that_is_not_running_is_immediate_and_frees_its_backlog_item(self):
        write(self.f.backlog_path, "# Backlog\n- [ ] Add a multiply function to calc\n")
        self.stub.security_mode, self.stub.approver_mode = "none", "escalate"
        job = self.f.run_next(self.repo, VERIFY)
        jid = job["id"]
        self.assertIn("<!-- job:%s -->" % jid, read(self.f.backlog_path))
        res = self.f.cancel_job(jid, "dropped")
        self.assertTrue(res["stopped"])
        job = self.f.board.get(jid)
        self.assertEqual((job["status"], job["stage"]), ("cancelled", "cancelled"))
        self.assertEqual(self.f.backlog_next(), "Add a multiply function to calc")   # can be run again
        self.assertIn("already cancelled", self.f.cancel_job(jid)["note"])
        self.assertEqual(status_report.build(self.f)["stuck_on"], [])           # a cancelled job is not "stuck"

    def test_a_queued_request_can_be_amended_and_cancelled_before_it_starts(self):
        e1, _ = self.f.submit_request(self.repo, "First", VERIFY)
        res = self.f.amend_job(e1["id"], "but only for integers")
        self.assertIsNone(res["job"])
        req = self.f.queue.snapshot()[0][0]
        self.assertIn("Amendment 1: but only for integers", req["feature"])
        self.f.amend_job(e1["id"], "and negative numbers too")
        with self.assertRaises(FactoryError) as ctx:
            self.f.amend_job(e1["id"], "a third change")
        self.assertIn("amend.max_per_job", str(ctx.exception))
        self.f.cancel_job(e1["id"], "not needed")
        self.assertEqual((self.f.queue.snapshot()[0][0]["status"], self.f.queue.waiting()), ("cancelled", 0))
        with self.assertRaises(FactoryError):
            self.f.cancel_job(e1["id"])                                         # already gone
        with self.assertRaises(FactoryError):
            self.f.amend_job("q-999", "x")
        self.assertEqual(self.stub.calls, [])

    def test_cancelled_job_ends_its_queue_request_as_cancelled(self):
        entry, _ = self.f.submit_request(self.repo, "Add a multiply function to calc", VERIFY)
        self.stub.hooks["builder"] = lambda: self.f.cancel_job(self.current_job(), "stop")
        ran = self.f.work_queue(poll_seconds=0.05)
        self.assertEqual([j["status"] for j in ran], ["cancelled"])
        self.assertEqual(self.f.queue.snapshot()[0][0]["status"], "cancelled")
        self.assertEqual(self.f.queue.counts()["cancelled"], 1)

    # -- status history: a row per report
    def test_every_report_adds_a_row_with_tokens_cost_and_station(self):
        self.f.registry.cfg["models"]["m"].update(price_input_per_million=1.0, price_output_per_million=2.0)
        self.stub.security_mode = "none"
        job = self.f.run_feature(self.repo, "Add a multiply function to calc", verify=VERIFY)
        self.assertEqual(job["stage"], "merged", job["reason"])
        rows = status_report.read_history(status_report.history_path(self.f))
        self.assertGreaterEqual(len(rows), 2)                                   # one when the run started, one when it stopped
        first, last = rows[0], rows[-1]
        self.assertLessEqual(first["tokens"], last["tokens"])                  # the total only ever grows during a run
        self.assertEqual(last["station"], "done")
        self.assertEqual(last["tokens"], job["usage"]["prompt_tokens"] + job["usage"]["completion_tokens"])
        self.assertGreater(last["tokens"], 0)
        self.assertGreater(last["cost_usd"], 0)
        self.assertEqual((last["estimated_calls"], last["calls"]), (job["usage"]["calls"], job["usage"]["calls"]))  # stub reports no usage
        self.assertEqual([r["t"] for r in rows], sorted(r["t"] for r in rows))
        self.assertIn("done", status_report.render_history(rows))

    # -- ticket intake from the dashboard (core/dashboard_server.py)
    def start_dashboard(self, worker=False):
        srv = DashboardServer(self.f, port=0, with_worker=worker, extra_repos=[self.repo])
        srv.start()
        self.addCleanup(srv.stop)
        return srv

    @staticmethod
    def call(srv, method, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=30)
        c.request(method, path, body=body, headers=headers or {})
        r = c.getresponse()
        data = r.read()
        c.close()
        return r.status, data

    def post_ticket(self, srv, payload, token=True, **headers):
        h = {"Content-Type": "application/json"}
        if token:
            h["X-Factory-Token"] = json.loads(self.call(srv, "GET", "/api/config")[1])["token"]
        h.update(headers)
        status, data = self.call(srv, "POST", "/api/tickets", json.dumps(payload) if not isinstance(payload, bytes) else payload, h)
        return status, json.loads(data)

    def test_ticket_form_queues_a_request_with_title_description_and_acceptance_notes(self):
        srv = self.start_dashboard()
        cfg = json.loads(self.call(srv, "GET", "/api/config")[1])
        self.assertEqual(cfg["repos"], [os.path.abspath(self.repo)])
        status, res = self.post_ticket(srv, {"title": "Add multiply to calc", "description": "Used by the report page.",
                                             "acceptance": "multiply(3, 4) is 12\nmultiply(0, 5) is 0", "repo": self.repo,
                                             "verify": VERIFY[0]})
        self.assertEqual(status, 201, res)
        self.assertEqual((res["id"], res["position"]), ("q-001", 1))
        req = self.f.queue.snapshot()[0][0]
        self.assertEqual((req["status"], req["verify"]), ("queued", VERIFY))
        self.assertTrue(req["feature"].startswith("Add multiply to calc\n\nUsed by the report page."))
        self.assertIn("multiply(0, 5) is 0", req["feature"])
        self.assertIn("spec must cover each", req["feature"])
        self.assertEqual(self.stub.calls, [])                                    # no worker: nothing started, only queued

    def test_ticket_form_refuses_bad_input_with_a_reason(self):
        srv = self.start_dashboard()
        cases = [({"title": "ab", "repo": self.repo}, "title"),
                 ({"title": "A fine title", "repo": ""}, "repository"),
                 ({"title": "A fine title", "repo": self.tmp}, "not a git repository"),
                 ({"title": "A fine title", "repo": os.path.join(self.tmp, "nowhere")}, "not a git repository"),
                 ({"title": "A fine title", "description": "x" * 7000, "repo": self.repo}, "too long"),
                 ({"title": 5, "repo": self.repo}, "must be text")]
        for payload, word in cases:
            status, res = self.post_ticket(srv, payload)
            self.assertEqual(status, 400, payload)
            self.assertIn(word, res["error"])
        status, res = self.post_ticket(srv, b"{not json")
        self.assertEqual(status, 400)
        status, res = self.post_ticket(srv, b"x" * 50000)
        self.assertEqual(status, 413)
        self.assertEqual(self.f.queue.counts()["queued"], 0)                    # nothing was queued by any of them

    def test_ticket_form_is_not_open_to_other_pages_or_other_hosts(self):
        srv = self.start_dashboard()
        good = {"title": "Add multiply to calc", "repo": self.repo}
        self.assertEqual(self.post_ticket(srv, good, token=False)[0], 403)                          # no token
        self.assertEqual(self.post_ticket(srv, good, token=False, **{"X-Factory-Token": "guess"})[0], 403)
        self.assertEqual(self.post_ticket(srv, good, Origin="http://evil.example")[0], 403)         # another site's page
        self.assertEqual(self.post_ticket(srv, good, **{"Content-Type": "text/plain"})[0], 415)     # a "simple" cross-site form post
        self.assertEqual(self.post_ticket(srv, good, Host="evil.example")[0], 403)                  # DNS rebinding
        status, _ = self.call(srv, "GET", "/api/config", headers={"Host": "evil.example"})
        self.assertEqual(status, 403)                                                                # the token is not handed out either
        self.assertEqual(self.f.queue.counts()["queued"], 0)
        self.assertEqual(self.post_ticket(srv, good)[0], 201)                                       # the real page works

    def test_dashboard_server_serves_only_what_the_dashboard_reads(self):
        srv = self.start_dashboard()
        write(os.path.join(self.f.jobs_dir, "001-x", "spec.md"), "the spec")
        write(os.path.join(self.f.jobs_dir, "001-x", ".lock"), "123")
        write(os.path.join(self.tmp, "secret.txt"), "do not serve")
        shutil.copy(os.path.join(ROOT, "factory", "dashboard.html"), self.f.fdir)
        self.assertEqual(self.call(srv, "GET", "/")[0], 200)
        self.assertIn(b"New ticket", self.call(srv, "GET", "/dashboard.html")[1])
        self.assertEqual(self.call(srv, "GET", "/board.json")[0], 200)
        self.assertEqual(json.loads(self.call(srv, "GET", "/queue.json")[1]), {"requests": []})   # nothing queued yet: empty, not an error
        self.assertEqual(self.call(srv, "GET", "/status-history.jsonl")[0], 404)
        self.assertEqual(self.call(srv, "GET", "/jobs/001-x/spec.md")[1], b"the spec")
        for path in ("/jobs/001-x/.lock", "/jobs/001-x/../../secret.txt", "/jobs/%2e%2e/%2e%2e/secret.txt", "/../secret.txt",
                     "/factory.py", "/api/tickets", "/jobs/001-x", "/jobs/001-x/nothing.md"):
            self.assertEqual(self.call(srv, "GET", path)[0], 404, path)

    def test_dashboard_worker_runs_a_submitted_ticket_to_delivery(self):
        self.stub.security_mode = "none"
        srv = self.start_dashboard(worker=True)
        status, res = self.post_ticket(srv, {"title": "Add a multiply function to calc", "repo": self.repo, "verify": VERIFY[0]})
        self.assertEqual((status, res["worker"]), (201, True))
        deadline = time.time() + 240
        while time.time() < deadline and self.f.queue.snapshot()[0][0]["status"] not in ("done", "failed", "needs-human"):
            time.sleep(0.5)
        req = self.f.queue.snapshot()[0][0]
        self.assertEqual(req["status"], "done", req)
        self.assertEqual(self.f.board.get(req["job"])["stage"], "merged")
        self.assertIn("multiply", read(os.path.join(self.repo, "calc.py")))

    def test_ticket_text_puts_the_title_first(self):
        self.assertEqual(ticket_feature(" Title ", "", ""), "Title")
        self.assertEqual(ticket_feature("T", "Body", "a\nb"), "T\n\nBody\n\nAcceptance notes from the ticket (the spec must cover each of these):\na\nb")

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
