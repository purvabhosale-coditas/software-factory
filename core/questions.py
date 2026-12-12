"""Questions the factory has for a human.

Two sources, both shown on the dashboard's "Needs you" panel and through `factory questions`:

  * Spec questions. The Spec Writer is told to put anything unclear under "## Open questions" with the safest default it
    assumed. The Orchestrator reads that section (plain text parsing, no model) and records each line as a question:
    jobs/<id>/questions.json. By default the job carries on with the stated assumption and the question stays open for
    you to answer; with `questions.mode: ask` the job stops after the spec until every question is answered.
  * Decisions. A job that needs a human (escalated review, failed approval, a pull request that could not be opened...)
    is not a stored question: its reason is the question, and the dashboard offers the actions (approve, send back with a
    note, resume, amend, cancel).

An answer that differs from the default becomes an amendment (core/amendments.py), so it is applied at a stage boundary,
the spec is revised and only the delta is redone. An answer of "keep the default" changes nothing. No AI vendor or model
is involved here.
"""
import json
import os
import re
import time

from .filelock import FileLock
from .validators import section

MAX_QUESTIONS = 10
MAX_TEXT = 600
_BULLET = re.compile(r"^\s*(?:[-*+]|\d+[.)]|Q\d+[:.)])\s+(.*)$", re.I)
_NONE = re.compile(r"^(none|n/?a|no open questions?|no questions?|nothing|not applicable)\b[.!\s]*$", re.I)
_DEFAULTS = (re.compile(r"(?:safest default|default|assumption|assumed)\s*(?:is|:|-|—|–)\s*(.+)$", re.I),
             re.compile(r"\bassuming\s+(.+)$", re.I))


def default_of(text):
    """The assumption the Spec Writer stated ('Default: UTC', 'Assuming UTC'), or None. The last statement wins."""
    best = None
    for rx in _DEFAULTS:
        for m in rx.finditer(text):
            if best is None or m.start() > best.start():
                best = m
    return best.group(1).strip(" .")[:200] if best else None


def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def _norm(text):
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def parse_open_questions(spec_text):
    """-> [(question text, default or None)] from the spec's '## Open questions' section. 'None' and empty sections give []."""
    body = section(spec_text or "", "Open questions")
    items, cur = [], None
    for raw in body.splitlines():
        if not raw.strip():
            cur = None
            continue
        m = _BULLET.match(raw)
        if m:
            items.append(m.group(1).strip())
            cur = len(items) - 1
        elif raw[:1] in (" ", "\t") and cur is not None:
            items[cur] += " " + raw.strip()
        else:
            items.append(raw.strip())
            cur = len(items) - 1
    out, seen = [], set()
    for text in items:
        text = re.sub(r"\*\*|__|`", "", text).strip()
        key = _norm(text)
        if not key or _NONE.match(text.strip(" .")) or key in seen:
            continue
        seen.add(key)
        text = text[:MAX_TEXT]
        out.append((text, default_of(text)))
    return out[:MAX_QUESTIONS]


class Questions:
    def __init__(self, path):
        self.path = path
        self.lock = FileLock(path + ".lock")

    def _load(self):
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            data = {}
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            data = {"items": []}
        return data

    def _save(self, data):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = "%s.%d.tmp" % (self.path, os.getpid())
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            json.dump(data, f, indent=2)
            f.write("\n")
        for _ in range(50):
            try:
                os.replace(tmp, self.path)
                return
            except PermissionError:
                time.sleep(0.05)
        os.replace(tmp, self.path)

    def items(self):
        with self.lock:
            return self._load()["items"]

    def get(self, qid):
        return next((i for i in self.items() if i["id"] == qid), None)

    def add_many(self, found, blocking, source="spec"):
        """Record questions not asked before (same text, ignoring case and punctuation). -> the new items."""
        with self.lock:
            data = self._load()
            known = {_norm(i["text"]) for i in data["items"]}
            new = []
            for text, default in found:
                if _norm(text) in known:
                    continue
                known.add(_norm(text))
                item = {"id": "Q-%d" % (len(data["items"]) + 1), "text": text, "default": default, "source": source,
                        "blocking": bool(blocking), "status": "open", "answer": None, "asked_at": _now(), "answered_at": None,
                        "amendment": None}
                data["items"].append(item)
                new.append(dict(item))
            if new:
                self._save(data)
            return new

    def resolve(self, qid, answer=None, amendment=None):
        """Mark a question answered (`answer` text, maybe with the amendment number it became) or kept at its default."""
        with self.lock:
            data = self._load()
            item = next((i for i in data["items"] if i["id"] == qid), None)
            if item is None:
                raise KeyError(qid)
            if item["status"] != "open":
                return dict(item)
            item.update(status="answered" if answer else "kept_default", answer=answer or None, amendment=amendment, answered_at=_now())
            self._save(data)
            return dict(item)

    def open(self):
        return [i for i in self.items() if i["status"] == "open"]

    def open_blocking(self):
        return [i for i in self.open() if i["blocking"]]

    def summary(self):
        items = self.items()
        return {"open": sum(i["status"] == "open" for i in items), "answered": sum(i["status"] != "open" for i in items)}
