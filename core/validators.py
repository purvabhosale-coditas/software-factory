"""Output validators: an agent's report is accepted only if it has the required shape.
Each returns a list of error strings (empty = valid)."""
import re


def _first_line(text):
    for line in text.splitlines():
        if line.strip():
            return line.strip()
    return ""


def _headings(text, names):
    return ["Missing section '## %s'" % n for n in names
            if not re.search(r"^#{1,4}\s*%s\b" % re.escape(n), text, re.I | re.M)]


def verdict_of(text):
    m = re.fullmatch(r"VERDICT:\s*(PASS|CHANGES)", _first_line(text))
    return m.group(1) if m else None


def findings_of(text):
    """[(severity, title)] from '### [HIGH] title' headers."""
    return re.findall(r"^#{2,4}\s*\[(CRITICAL|HIGH|MEDIUM|LOW)\]\s*(.*)$", text, re.M)


def v_review(text):
    errs = []
    verdict = verdict_of(text)
    if not verdict:
        errs.append("First line must be exactly 'VERDICT: PASS' or 'VERDICT: CHANGES'")
    errs += _headings(text, ["Summary", "Findings", "Evidence inspected"])
    found = findings_of(text)
    if verdict == "CHANGES" and not found:
        errs.append("VERDICT: CHANGES needs at least one finding written as '### [SEVERITY] title'")
    if verdict == "PASS" and any(s in ("CRITICAL", "HIGH") for s, _ in found):
        errs.append("VERDICT: PASS cannot contain CRITICAL or HIGH findings")
    if not found and not re.search(r"no findings", text, re.I):
        errs.append("With no findings, state 'No findings.' under ## Findings")
    return errs


def v_decision(text):
    errs = []
    if _first_line(text) not in ("APPROVE", "ESCALATE"):
        errs.append("First line must be exactly 'APPROVE' or 'ESCALATE'")
    if len([l for l in text.splitlines() if l.strip()]) < 3:
        errs.append("Add a '## Reason' section with the evidence behind the decision")
    return errs


def v_profile(text):
    return _headings(text, ["Technology stack", "Architecture", "Conventions", "Commands", "Standards", "Uncertainties"])


def v_spec(text):
    errs = _headings(text, ["Goal", "Acceptance criteria", "Scenarios", "Regression risks", "Open questions"])
    if not re.search(r"^User-facing:\s*(yes|no)\s*$", text, re.I | re.M):
        errs.append("Add a line 'User-facing: yes' or 'User-facing: no'")
    if not re.search(r"^\s*[-*]?\s*\**AC-\d+", text, re.M):
        errs.append("Write acceptance criteria as 'AC-1: ...', 'AC-2: ...'")
    return errs


def v_build(text):
    return _headings(text, ["Summary", "Files changed", "Validation", "Acceptance criteria"])


def v_testagent(text):
    return _headings(text, ["Summary", "Tests created", "Coverage", "Execution results", "Gaps"])


VALIDATORS = {"review": v_review, "decision": v_decision, "profile": v_profile, "spec": v_spec,
              "build": v_build, "testagent": v_testagent}


def validate_file(path, kind):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError:
        return ["file was not written"]
    if not text.strip():
        return ["file is empty"]
    return VALIDATORS[kind](text)
