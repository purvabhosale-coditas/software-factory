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


def ids_of(text, prefix):
    """Ids such as AC-1, S-2, J-3 written at the start of a line (optionally after a bullet or bold marker)."""
    found = {m.group(1) for m in re.finditer(r"^\s*[-*|]?\s*\**\s*(%s-\d+)" % re.escape(prefix), text, re.M)}
    return sorted(found, key=lambda s: int(s.split("-")[1]))


def section(text, name):
    """Body of the '## name' section (up to the next heading of the same or a higher level), or ''."""
    m = re.search(r"^(#{1,4})\s*%s\b[^\n]*\n" % re.escape(name), text, re.I | re.M)
    if not m:
        return ""
    rest = text[m.end():]
    nxt = re.search(r"^#{1,%d}\s" % len(m.group(1)), rest, re.M)
    return rest[:nxt.start()] if nxt else rest


def user_facing_of(spec_text):
    return bool(re.search(r"^User-facing:\s*yes\s*$", spec_text or "", re.I | re.M))


def v_spec(text):
    errs = _headings(text, ["Goal", "Acceptance criteria", "Scenarios", "Regression risks", "Open questions"])
    if not re.search(r"^User-facing:\s*(yes|no)\s*$", text, re.I | re.M):
        errs.append("Add a line 'User-facing: yes' or 'User-facing: no'")
    if not re.search(r"^\s*[-*]?\s*\**AC-\d+", text, re.M):
        errs.append("Write acceptance criteria as 'AC-1: ...', 'AC-2: ...'")
    if user_facing_of(text):
        errs += _headings(text, ["Screens", "User journeys"])
        if not ids_of(section(text, "Screens"), "S"):
            errs.append("User-facing spec: list every new or changed screen under '## Screens' as 'S-1: /route (new|changed) - what the user sees'")
        if not ids_of(section(text, "User journeys"), "J"):
            errs.append("User-facing spec: write each user journey under '## User journeys' as 'J-1 (AC-1): numbered steps and the visible result'")
    return errs


def v_build(text):
    return _headings(text, ["Summary", "Files changed", "Validation", "Acceptance criteria"])


def v_testagent(text):
    return _headings(text, ["Summary", "Tests created", "Coverage", "Scenario coverage", "Execution results", "Gaps"])


# A line in a coverage section counts as naming a test when it mentions one: the word "test", a `file::test` reference
# or a source file / spec-file name. "per spec" or "see above" does not count.
_TEST_REF = re.compile(r"(?i)test|::|\w\.(py|js|jsx|ts|tsx|mjs|cjs|java|kt|go|rb|rs|cs|php|feature|json)\b|_spec\b")

# Scenario classes every test set must address (label, regex that starts the line in '## Scenario coverage').
SCENARIOS = [("positive", r"positive"), ("negative", r"negative"), ("boundary", r"boundar"), ("invalid input", r"invalid"),
             ("error handling", r"error"), ("empty values", r"empty"), ("null values", r"null"), ("duplicates", r"duplicate"),
             ("large inputs", r"large"), ("unexpected values", r"unexpected")]


def coverage_errors(report, spec_text):
    """Every AC id in the spec must be mapped to a named test under '## Coverage'."""
    cov = section(report, "Coverage")
    errs = []
    for ac in ids_of(spec_text or "", "AC"):
        lines = [l for l in cov.splitlines() if re.search(r"\b%s\b" % re.escape(ac), l)]
        if not any(_TEST_REF.search(l) for l in lines):
            errs.append("'## Coverage' maps no test to %s (one line per criterion, e.g. '%s -> tests/test_x.py::test_name')" % (ac, ac))
    return errs


def scenario_errors(report):
    """'## Scenario coverage' needs one line per scenario class: a named test, or 'N/A: <reason>'."""
    sec = section(report, "Scenario coverage")
    lines = [re.sub(r"^[\s>*|\-\d.)]*\**\s*", "", l) for l in sec.splitlines()]
    errs = []
    for label, rx in SCENARIOS:
        line = next((l for l in lines if re.match(r"(?i)(%s)" % rx, l)), None)
        if line is None:
            errs.append("'## Scenario coverage' has no line for '%s' (name the test, or write 'N/A: <reason>')" % label)
            continue
        na = re.search(r"(?i)\bn/?a\b", line)
        if na:
            if len(re.findall(r"[A-Za-z]{2,}", line[na.end():])) < 3:
                errs.append("'%s' is marked N/A without a reason of at least three words" % label)
        elif not _TEST_REF.search(line):
            errs.append("'%s' names no test (give the test, or write 'N/A: <reason>')" % label)
    return errs


def testagent_semantic_errors(report, spec_text):
    """Checks beyond the headings: AC to test mapping and the scenario checklist."""
    return coverage_errors(report, spec_text) + scenario_errors(report)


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
