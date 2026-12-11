"""Browser verification for user-facing features.

The Test Agent writes `browser-plan.json` from the spec (screens and user journeys). After the implementation is
merged, the Orchestrator calls `run()`: it starts the app from the repository's own run command, hands the plan to
`browser/runner.cjs` (Node + Playwright), then turns the raw measurements into findings with fixed severities. No
model is involved in running or judging the checks, so the result is the same whichever model wrote the plan.

What is measured, per screen: phone (390x844) and desktop (1440x900) screenshots, horizontal overflow, console
errors, uncaught page errors, failed or error-status network requests, accessibility violations (axe-core when the
repository has it, built-in checks otherwise), desktop keyboard-only navigation, and a style fingerprint compared
with existing screens. Per journey: every step of the spec's user journeys is really clicked/typed, on both viewports.

The result is one of: passed, failed, unavailable (Node, Playwright, a browser or the app itself could not run:
NEVER treated as a pass) or not_required (no user-facing change).
"""
import json
import os
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from urllib.parse import urlparse

from .execution import _inside, _kill_tree, check_command, clean_env, run_command
from .validators import ids_of, section

VIEWPORTS = [{"name": "phone", "width": 390, "height": 844, "mobile": True},
             {"name": "desktop", "width": 1440, "height": 900, "mobile": False}]
DEFAULTS = {"enabled": True, "start_timeout_seconds": 120, "run_timeout_seconds": 900, "step_timeout_ms": 8000,
            "node_command": "node", "runner": None}
TARGET_KEYS = ("role", "label", "placeholder", "testid", "text", "css")
# step action -> extra keys that must be present (in addition to a target where `needs_target`)
STEP_RULES = {
    "goto": {"keys": ("path",), "target": False},
    "click": {"keys": (), "target": True},
    "hover": {"keys": (), "target": True},
    "fill": {"keys": ("value",), "target": True},
    "select": {"keys": ("value",), "target": True},
    "check": {"keys": (), "target": True},
    "uncheck": {"keys": (), "target": True},
    "press": {"keys": ("key",), "target": False},
    "expect_visible": {"keys": (), "target": True},
    "expect_hidden": {"keys": (), "target": True},
    "expect_text": {"keys": ("text",), "target": False},
    "expect_value": {"keys": ("value",), "target": True},
    "expect_enabled": {"keys": (), "target": True},
    "expect_disabled": {"keys": (), "target": True},
    "expect_count": {"keys": ("value",), "target": True},
    "expect_url": {"keys": ("contains",), "target": False},
    "screenshot": {"keys": ("name",), "target": False},
}
BLOCKING = ("CRITICAL", "HIGH", "MEDIUM")
SEVERITY_ORDER = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "LOW": 3}


class BrowserUnavailable(Exception):
    """The browser check could not run (environment problem, not a verdict on the feature)."""


def settings(runtime):
    cfg = dict(DEFAULTS)
    cfg.update((runtime or {}).get("browser") or {})
    return cfg


# ---------------------------------------------------------------------------------------------- plan validation
def _step_errors(where, step):
    if not isinstance(step, dict):
        return ["%s: a step must be an object" % where]
    rule = STEP_RULES.get(step.get("do"))
    if rule is None:
        return ["%s: unknown action %r (valid: %s)" % (where, step.get("do"), ", ".join(sorted(STEP_RULES)))]
    errs = ["%s (%s): missing '%s'" % (where, step["do"], k) for k in rule["keys"] if step.get(k) in (None, "")]
    if rule["target"] and not any(step.get(k) not in (None, "") for k in TARGET_KEYS):
        errs.append("%s (%s): needs a target: one of %s" % (where, step["do"], ", ".join(TARGET_KEYS)))
    return errs


def validate_plan(plan, spec_text=""):
    """Return a list of problems with a browser plan (empty = usable). `spec_text` adds spec-coverage checks."""
    if not isinstance(plan, dict):
        return ["the plan must be a JSON object"]
    errs = []
    services = plan.get("services")
    if services is not None:
        for i, s in enumerate(services if isinstance(services, list) else [services]):
            if not isinstance(s, dict) or not isinstance(s.get("command"), str) or not s["command"].strip():
                errs.append("services[%d] needs a 'command' string" % i)
            else:
                problem = check_command(s["command"])
                if problem:
                    errs.append("services[%d] command refused: %s" % (i, problem))
    screens = plan.get("screens")
    ids = {}
    if not isinstance(screens, list) or not screens:
        errs.append("'screens' must be a non-empty list")
        screens = []
    for i, s in enumerate(screens):
        where = "screens[%d]" % i
        if not isinstance(s, dict) or not s.get("id"):
            errs.append("%s needs an 'id'" % where)
            continue
        ids[s["id"]] = s
        if not isinstance(s.get("path"), str) or not s["path"].startswith("/"):
            errs.append("%s (%s): 'path' must start with '/'" % (where, s["id"]))
        for j, st in enumerate(s.get("steps") or []):
            errs += _step_errors("%s (%s) steps[%d]" % (where, s["id"], j), st)
    for s in ids.values():
        if s.get("changed", True) is False:
            continue
        ref = s.get("compare_with")
        if ref == "none":
            if len(re.findall(r"[A-Za-z]{2,}", str(s.get("compare_reason", "")))) < 3:
                errs.append("screen %s: 'compare_with: none' needs a 'compare_reason' of at least three words" % s["id"])
        elif ref not in ids or ids[ref].get("changed", True) is not False:
            errs.append("screen %s: 'compare_with' must be the id of an existing screen listed with \"changed\": false "
                        "(or \"none\" plus a 'compare_reason')" % s["id"])
    journeys = plan.get("journeys")
    jids = set()
    if not isinstance(journeys, list) or not journeys:
        errs.append("'journeys' must be a non-empty list")
        journeys = []
    for i, j in enumerate(journeys):
        where = "journeys[%d]" % i
        if not isinstance(j, dict) or not j.get("id"):
            errs.append("%s needs an 'id'" % where)
            continue
        jids.add(j["id"])
        steps = j.get("steps")
        if not isinstance(steps, list) or not steps:
            errs.append("%s (%s) needs at least one step" % (where, j["id"]))
            continue
        for k, st in enumerate(steps):
            errs += _step_errors("%s (%s) steps[%d]" % (where, j["id"], k), st)
    ignore = plan.get("ignore") or {}
    for kind in ("console", "requests"):
        for pat in ignore.get(kind) or []:
            try:
                re.compile(pat)
            except (re.error, TypeError):
                errs.append("ignore.%s: %r is not a valid regular expression" % (kind, pat))
    spec_screens = ids_of(section(spec_text or "", "Screens"), "S")
    spec_journeys = ids_of(section(spec_text or "", "User journeys"), "J")
    errs += ["spec screen %s has no entry in 'screens'" % s for s in spec_screens if s not in ids]
    errs += ["spec journey %s has no entry in 'journeys'" % j for j in spec_journeys if j not in jids]
    return errs[:14]


def plan_file_errors(path, spec_text=""):
    """Errors for @job/browser-plan.json as a file (missing, not JSON, or invalid)."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            plan = json.load(f)
    except OSError:
        return ["@job/browser-plan.json is required for a user-facing feature (screens, journeys and how to start the app)"]
    except ValueError as e:
        return ["@job/browser-plan.json is not valid JSON: %s" % e]
    return ["browser-plan.json: " + e for e in validate_plan(plan, spec_text)]


# ---------------------------------------------------------------------------------------------- starting the app
def resolve_services(plan, facts):
    """Services to start: the plan's own, else the repository's declared run command (kind 'run')."""
    raw = plan.get("services")
    if isinstance(raw, dict):
        raw = [raw]
    if not raw:
        runs = [c for c in (facts or {}).get("commands", []) if c.get("kind") == "run"]
        runs = [c for c in runs if c.get("tool_available")] or runs
        preferred = [c for c in runs if re.search(r"front|web|client|ui|app", c.get("cwd", ""), re.I)]
        raw = [{"name": "app", "command": c["command"], "cwd": c.get("cwd", "."), "base": True} for c in (preferred or runs)[:1]]
    if not raw:
        raise BrowserUnavailable("no command to start the app: the plan has no 'services' and discovery found no run/dev/start script")
    out = []
    for i, s in enumerate(raw):
        out.append({"name": re.sub(r"[^A-Za-z0-9_-]", "", str(s.get("name") or "svc%d" % i)) or "svc%d" % i,
                    "command": s["command"], "cwd": s.get("cwd") or ".", "ready_url": s.get("ready_url"),
                    "base": bool(s.get("base"))})
    if not any(s["base"] for s in out):
        out[0]["base"] = True
    return out


_URL_IN_LOG = re.compile(r"https?://(?:localhost|127\.0\.0\.1|0\.0\.0\.0|\[::1\]):\d+[^\s\"']*")


def url_from_log(text):
    m = _URL_IN_LOG.search(re.sub(r"\x1b\[[0-9;]*m", "", text or ""))
    return m.group(0).replace("0.0.0.0", "127.0.0.1").rstrip("/.,;") if m else None


def _http_ok(url):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=3) as r:
            return r.status < 500
    except urllib.error.HTTPError as e:
        return e.code < 500
    except (urllib.error.URLError, OSError, ValueError):
        return False


def _tail(path, n=600):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read()[-n:].strip()
    except OSError:
        return ""


def _start(svc, workspace, out_dir):
    cwd = os.path.normpath(os.path.join(workspace, svc["cwd"]))
    if not _inside(cwd, workspace) or not os.path.isdir(cwd):
        raise BrowserUnavailable("service '%s': working directory '%s' is not inside the workspace" % (svc["name"], svc["cwd"]))
    problem = check_command(svc["command"])
    if problem:
        raise BrowserUnavailable("service '%s' command refused: %s" % (svc["name"], problem))
    log_path = os.path.join(out_dir, "service-%s.log" % svc["name"])
    logf = open(log_path, "wb")
    kw = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
    try:
        proc = subprocess.Popen(svc["command"], shell=True, cwd=cwd, env=clean_env({"BROWSER": "none"}),
                                stdin=subprocess.DEVNULL, stdout=logf, stderr=subprocess.STDOUT, **kw)
    except OSError as e:
        logf.close()
        raise BrowserUnavailable("service '%s' could not start: %s" % (svc["name"], e))
    return proc, logf, log_path, cwd


def _wait_ready(svc, proc, log_path, timeout):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            raise BrowserUnavailable("service '%s' exited with code %s before it was ready: %s" % (
                svc["name"], proc.returncode, _tail(log_path)))
        url = svc.get("ready_url") or url_from_log(_tail(log_path, 20000))
        if url and _http_ok(url):
            return url
        time.sleep(0.5)
    raise BrowserUnavailable("service '%s' was not reachable within %ss (last output: %s)" % (svc["name"], timeout, _tail(log_path, 300)))


# ---------------------------------------------------------------------------------------------- evaluation
def _finding(sev, cat, where, title, detail=""):
    return {"severity": sev, "category": cat, "where": where, "title": title, "detail": detail}


def _ignored(patterns, text):
    return any(re.search(p, text or "") for p in patterns)


def evaluate(results, plan):
    """Turn raw runner measurements into findings. Pure function: no I/O, no model."""
    ign = plan.get("ignore") or {}
    ign_console = [p for p in ign.get("console") or []]
    ign_req = [p for p in ign.get("requests") or []]
    found, seen, waived = [], set(), []

    def add(sev, cat, where, title, detail=""):
        key = (cat, where, title)
        if key not in seen:
            seen.add(key)
            found.append(_finding(sev, cat, where, title, detail))

    def runtime_issues(where, rec):
        for c in rec.get("console") or []:
            text = c.get("text", "")
            if text.startswith("Failed to load resource"):
                continue  # already reported as a failed request, with its URL
            if _ignored(ign_console, text):
                waived.append("console: " + text[:120])
            else:
                add("MEDIUM", "console", where, "Console error: " + text[:160], c.get("location", ""))
        for e in rec.get("page_errors") or []:
            if _ignored(ign_console, e):
                waived.append("page error: " + e[:120])
            else:
                add("HIGH", "console", where, "Uncaught page error: " + e[:160])
        for r in rec.get("failed_requests") or []:
            label = "%s %s" % (r.get("method", "GET"), r.get("url", ""))
            if _ignored(ign_req, label):
                waived.append("request: " + label[:120])
                continue
            status = r.get("status")
            if status is None:
                if "ERR_ABORTED" in str(r.get("failure")):
                    continue  # a navigation or a cancelled prefetch, not a failure
                add("MEDIUM", "network", where, "Request failed: " + label[:140], str(r.get("failure")))
            elif status >= 500:
                add("HIGH", "network", where, "Server error %d: %s" % (status, label[:140]))
            elif status in (401, 403) or (status == 404 and str(r.get("url", "")).split("?")[0].endswith("/favicon.ico")):
                add("LOW", "network", where, "HTTP %d (not blocking): %s" % (status, label[:140]))
            else:
                add("MEDIUM", "network", where, "HTTP %d: %s" % (status, label[:140]))

    expected = {(v["name"], s["id"]) for v in VIEWPORTS for s in plan.get("screens", [])}
    got = {(e["viewport"], e["id"]) for e in results.get("screens", [])}
    for vp, sid in sorted(expected - got):
        add("HIGH", "screenshot", "%s %s" % (vp, sid), "No result was produced for this screen")
    fingerprints = {}
    for e in results.get("screens", []):
        where = "%s %s (%s)" % (e["viewport"], e["id"], e.get("path", ""))
        if e.get("load_error"):
            add("HIGH", "load", where, "Screen did not load: " + str(e["load_error"])[:200])
        if not e.get("screenshot"):
            add("HIGH", "screenshot", where, "No screenshot was captured")
        if e.get("status") and e["status"] >= 400:
            add("HIGH", "load", where, "Page responded with HTTP %d" % e["status"])
        ov = e.get("overflow") or {}
        if e["viewport"] == "phone" and ov.get("viewportMeta") is False:
            add("MEDIUM", "responsive", where, "No <meta name=\"viewport\">: phones lay this page out ~980px wide and shrink it, "
                "so a 390px layout is never actually tested")
        if ov.get("horizontal"):
            offenders = ", ".join("%s (right edge %spx)" % (o["selector"], o["right"]) for o in ov.get("offenders", [])[:3])
            add("HIGH" if e["viewport"] == "phone" else "MEDIUM", "overflow", where,
                "Horizontal overflow: page is %spx wide in a %spx viewport" % (ov.get("scrollWidth"), ov.get("viewportWidth")), offenders)
        runtime_issues(where, e)
        for v in (e.get("a11y") or {}).get("violations", []):
            sev = {"critical": "HIGH", "serious": "HIGH", "moderate": "MEDIUM"}.get(v.get("impact"), "LOW")
            add(sev, "a11y", where, "%s: %s (%d element%s)" % (v.get("id"), v.get("help"), v.get("nodes", 0), "" if v.get("nodes") == 1 else "s"),
                "; ".join(v.get("targets") or []))
        kb = e.get("keyboard")
        if kb:
            if kb.get("unreachable"):
                add("HIGH", "keyboard", where, "Not reachable with the Tab key: " + ", ".join(kb["unreachable"][:5]))
            if kb.get("trap"):
                add("HIGH", "keyboard", where, "Keyboard trap: focus got stuck on " + str(kb.get("trap_on")))
            if kb.get("no_focus_indicator"):
                add("MEDIUM", "keyboard", where, "No visible focus indicator on: " + ", ".join(kb["no_focus_indicator"][:5]))
        if e.get("fingerprint"):
            fingerprints[e["id"]] = e["fingerprint"]
    for s in plan.get("screens", []):
        ref = s.get("compare_with")
        if s.get("changed", True) is False or ref in (None, "none") or s["id"] not in fingerprints or ref not in fingerprints:
            continue
        for part, props in fingerprints[s["id"]].items():
            base = (fingerprints[ref] or {}).get(part)
            if not props or not base:
                continue
            for prop, value in props.items():
                if base.get(prop) != value:
                    add("LOW", "consistency", "desktop %s vs %s" % (s["id"], ref),
                        "%s %s differs from the existing screen: %s vs %s" % (part, prop, value, base.get(prop)))
    expected_j = {(v["name"], j["id"]) for v in VIEWPORTS for j in plan.get("journeys", [])}
    got_j = {(e["viewport"], e["id"]) for e in results.get("journeys", [])}
    for vp, jid in sorted(expected_j - got_j):
        add("HIGH", "journey", "%s %s" % (vp, jid), "Journey was not run")
    for j in results.get("journeys", []):
        where = "%s journey %s" % (j["viewport"], j["id"])
        if not j.get("ok"):
            bad = next((s for s in j.get("steps", []) if not s.get("ok")), {})
            add("HIGH", "journey", where, "Journey failed at step %s (%s): %s" % (bad.get("i"), bad.get("do"), str(bad.get("error"))[:240]))
        runtime_issues(where, j)
    found.sort(key=lambda f: SEVERITY_ORDER[f["severity"]])
    return found, waived


# ---------------------------------------------------------------------------------------------- orchestration
def _unavailable(reason, extra=None):
    out = {"overall": "unavailable", "reason": reason, "findings": []}
    out.update(extra or {})
    return out


def run(plan_path, spec_text, workspace, out_dir, facts, cfg, log=print):
    """Run the whole browser check. Never raises: returns a result dict (see module docstring)."""
    os.makedirs(out_dir, exist_ok=True)
    errs = plan_file_errors(plan_path, spec_text)
    if errs:
        return {"overall": "failed", "reason": "the browser plan is missing or invalid",
                "findings": [_finding("HIGH", "plan", "browser-plan.json", e) for e in errs]}
    with open(plan_path, "r", encoding="utf-8") as f:
        plan = json.load(f)
    node = shutil.which(str(cfg.get("node_command") or "node"))
    if not node:
        return _unavailable("Node.js was not found (runtime.yaml browser.node_command = %r)" % cfg.get("node_command"))
    runner = cfg.get("runner") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "browser", "runner.cjs")
    procs, logs = [], []
    try:
        services = resolve_services(plan, facts)
        base_url, dirs = None, [workspace]
        for svc in services:
            log("browser check: starting %s: %s (in %s)" % (svc["name"], svc["command"], svc["cwd"]))
            proc, logf, log_path, cwd = _start(svc, workspace, out_dir)
            procs.append(proc)
            logs.append(logf)
            dirs.append(cwd)
            url = _wait_ready(svc, proc, log_path, int(cfg["start_timeout_seconds"]))
            if svc["base"] and base_url is None:
                p = urlparse(url)
                base_url = "%s://%s" % (p.scheme, p.netloc)
        config_path = os.path.join(out_dir, "runner-config.json")
        with open(config_path, "w", encoding="utf-8", newline="\n") as f:
            json.dump({"baseUrl": base_url, "outDir": out_dir, "viewports": VIEWPORTS, "screens": plan["screens"],
                       "journeys": plan["journeys"], "resolveFrom": list(dict.fromkeys(dirs)),
                       "stepTimeoutMs": int(cfg["step_timeout_ms"]), "navTimeoutMs": 30000}, f, indent=2)
        res_path = os.path.join(out_dir, "results.json")
        if os.path.exists(res_path):
            os.remove(res_path)
        log("browser check: running %s against %s" % (os.path.basename(runner), base_url))
        proc_res = run_command('"%s" "%s" "%s"' % (node, runner, config_path), workspace, int(cfg["run_timeout_seconds"]), clean_env())
        try:
            with open(res_path, "r", encoding="utf-8") as f:
                results = json.load(f)
        except (OSError, ValueError):
            return _unavailable("the browser runner produced no results (exit %s): %s" % (proc_res["exit_code"], proc_res["output"][-500:].strip()))
        if results.get("unavailable"):
            return _unavailable(results["unavailable"], {"base_url": base_url})
        findings, waived = evaluate(results, plan)
        blocking = [f for f in findings if f["severity"] in BLOCKING]
        return {"overall": "failed" if blocking else "passed", "reason": "", "base_url": base_url, "findings": findings,
                "waived": waived, "runner": results.get("runner", {}),
                "counts": {s: sum(1 for f in findings if f["severity"] == s) for s in SEVERITY_ORDER},
                "screenshots": sorted(e["screenshot"] for e in results.get("screens", []) if e.get("screenshot")),
                "screens_checked": len(results.get("screens", [])), "journeys_run": len(results.get("journeys", []))}
    except BrowserUnavailable as e:
        return _unavailable(str(e))
    finally:
        for p in procs:
            _kill_tree(p)
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass
        for f in logs:
            f.close()


def render_markdown(result, round_no):
    """Human/agent readable summary of one browser-check.json (the reviewers read this)."""
    overall = result.get("overall")
    lines = ["# Browser verification, round %d: %s\n" % (round_no, str(overall).upper())]
    if overall == "not_required":
        return lines[0] + "No user-facing change, so no browser check was required.\n"
    if result.get("reason"):
        lines.append("Reason: %s\n" % result["reason"])
    if overall == "unavailable":
        lines.append("This is NOT a pass. Nothing was verified in a browser; a human must check the user-facing change.\n")
    if result.get("runner"):
        r = result["runner"]
        lines.append("Runner: browser %s; accessibility engine %s. Viewports: phone 390x844, desktop 1440x900. "
                     "Screens checked: %s; journey runs: %s.\n" % (r.get("browser", "?"), r.get("a11y", "?"),
                                                                    result.get("screens_checked", 0), result.get("journeys_run", 0)))
    findings = result.get("findings") or []
    lines.append("## Findings\n")
    if not findings:
        lines.append("No findings.\n")
    for f in findings:
        lines.append("### [%s] %s\nWhere: %s (%s)\n%s\n" % (f["severity"], f["title"], f["where"], f["category"], f.get("detail") or ""))
    if result.get("waived"):
        lines.append("## Waived by the plan's ignore list\n" + "\n".join("- " + w for w in result["waived"][:20]) + "\n")
    if result.get("screenshots"):
        lines.append("## Screenshots (in round-%d/browser/)\n" % round_no + "\n".join("- " + s for s in result["screenshots"]) + "\n")
    lines.append("Limits: UX and design judgement from screenshots is not automated; contrast is measured from computed styles "
                 "(background images and gradients are not evaluated); apps that need a login or seed data are only covered if the "
                 "plan's journeys sign in without secrets.\n")
    return "\n".join(lines)


def consolidated_lines(result):
    """Findings the Builder must fix, in the same '### [SEV] title' shape as reviews."""
    out = []
    if result.get("overall") == "failed":
        for f in result.get("findings", []):
            if f["severity"] in BLOCKING:
                out.append("### [%s] Browser: %s\nWhere: %s\n%s\n" % (f["severity"], f["title"], f["where"], f.get("detail") or ""))
    return out
