"""Read pass/fail counts out of a test runner's own output. Nothing is guessed: no recognised summary line -> None.

Recognised: unittest, pytest, jest, vitest, mocha, Maven (surefire). Other runners report only an exit code, and the
status report says so instead of inventing numbers.
"""
import re


def _i(x):
    return int(x) if x else 0


def _result(passed, failed, skipped=0):
    return {"passed": passed, "failed": failed, "skipped": skipped, "total": passed + failed + skipped}


def parse(output):
    text = output or ""
    # jest: "Tests:       1 failed, 2 skipped, 14 passed, 17 total"
    m = list(re.finditer(r"^\s*Tests:\s+(?:(\d+) failed,\s*)?(?:(\d+) skipped,\s*)?(?:(\d+) todo,\s*)?(?:(\d+) passed,\s*)?(\d+) total", text, re.M))
    if m:
        g = m[-1]
        return _result(_i(g.group(4)), _i(g.group(1)), _i(g.group(2)) + _i(g.group(3)))
    # vitest: "      Tests  2 failed | 14 passed | 1 skipped (17)"
    m = list(re.finditer(r"^\s*Tests\s+((?:\d+ \w+(?: \| )?)+)\s*\((\d+)\)", text, re.M))
    if m:
        parts = dict((k, int(n)) for n, k in re.findall(r"(\d+) (\w+)", m[-1].group(1)))
        return _result(parts.get("passed", 0), parts.get("failed", 0), parts.get("skipped", 0) + parts.get("todo", 0))
    # Maven surefire summary (the last "Tests run:" line that has no "Time elapsed")
    m = [x for x in re.finditer(r"Tests run:\s*(\d+),\s*Failures:\s*(\d+),\s*Errors:\s*(\d+),\s*Skipped:\s*(\d+)(?!.*Time elapsed)", text)]
    if m:
        t, f, e, s = (int(v) for v in m[-1].groups())
        return _result(t - f - e - s, f + e, s)
    # pytest: "=== 2 failed, 14 passed, 1 skipped in 0.31s ===" (also the quiet form without "=")
    for line in reversed(text.splitlines()):
        if re.search(r"\bin\s+[\d.]+s\b", line) and re.search(r"\b\d+\s+(passed|failed|error)", line):
            n = {k: 0 for k in ("passed", "failed", "error", "errors", "skipped", "xfailed", "xpassed")}
            for count, word in re.findall(r"(\d+)\s+(passed|failed|errors?|skipped|xfailed|xpassed)", line):
                n[word] += int(count)
            return _result(n["passed"] + n["xpassed"], n["failed"] + n["error"] + n["errors"], n["skipped"] + n["xfailed"])
    # unittest: "Ran 16 tests in 0.004s" then "OK" or "FAILED (failures=2, errors=1, skipped=1)"
    m = list(re.finditer(r"^Ran (\d+) tests? in [\d.]+s", text, re.M))
    if m:
        total = int(m[-1].group(1))
        tail = text[m[-1].end():]
        bad = re.search(r"FAILED \(([^)]*)\)", tail)
        failed = skipped = 0
        if bad:
            kv = dict((k, int(v)) for k, v in re.findall(r"(\w+)=(\d+)", bad.group(1)))
            failed, skipped = kv.get("failures", 0) + kv.get("errors", 0), kv.get("skipped", 0)
        else:
            ok = re.search(r"^OK(?: \(([^)]*)\))?", tail, re.M)
            if not ok:
                return None
            skipped = int(dict((k, int(v)) for k, v in re.findall(r"(\w+)=(\d+)", ok.group(1) or "")).get("skipped", 0))
        return _result(max(0, total - failed - skipped), failed, skipped)
    # mocha: "  14 passing (30ms)" / "  2 failing" / "  1 pending"
    p = re.findall(r"^\s*(\d+) passing", text, re.M)
    if p:
        f = re.findall(r"^\s*(\d+) failing", text, re.M)
        s = re.findall(r"^\s*(\d+) pending", text, re.M)
        return _result(int(p[-1]), int(f[-1]) if f else 0, int(s[-1]) if s else 0)
    return None


def combine(rows):
    """Sum the counts of several commands. -> {'passed','total'} or None when no command reported counts."""
    got = [r for r in rows if r]
    if not got:
        return None
    return {"passed": sum(r["passed"] for r in got), "failed": sum(r["failed"] for r in got),
            "skipped": sum(r.get("skipped", 0) for r in got), "total": sum(r["total"] for r in got)}
