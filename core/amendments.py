"""Changing a request after the job has started: amendments and cancellation.

An amendment is written to jobs/<id>/amendments.json by `factory amend` (any process, any time). It is NOT applied at
once: the running job picks it up at the next stage boundary (between two agents, never in the middle of one), so no agent
is ever handed a requirement that changes under it. A cancel request (jobs/<id>/cancel.json) is looked at more often: before
every model call, so a cancelled job stops within one step.

Amendments are grouped in batches: everything recorded before a stage boundary is applied together, as one spec revision.
State of each item: pending -> (batch assigned) -> applied, or not_applied if the job was delivered first.
No AI vendor or model is involved here; this is plain bookkeeping behind a cross-process lock.
"""
import json
import os
import time

from .filelock import FileLock


class AmendError(Exception):
    pass


def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


class Amendments:
    def __init__(self, path):
        self.path = path
        self.lock = FileLock(path + ".lock")

    # -- storage (callers hold the lock) -------------------------------------------------------------------------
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
            except PermissionError:  # a reader may briefly hold the file on Windows
                time.sleep(0.05)
        os.replace(tmp, self.path)

    # -- operations ---------------------------------------------------------------------------------------------
    def items(self):
        with self.lock:
            return self._load()["items"]

    def add(self, text, max_items, kind="change"):
        """Record an amendment. Refused when the job already used its `max_items` amendments.
        kind "answer" (a person's answer to one of the factory's questions) is not a change of mind and does not use up that budget."""
        text = (text or "").strip()
        if not text:
            raise AmendError("an amendment needs text: say what should change")
        with self.lock:
            data = self._load()
            if kind == "change" and sum(i.get("kind", "change") == "change" for i in data["items"]) >= int(max_items):
                raise AmendError("this job already used its %d amendment(s) (amend.max_per_job in runtime.yaml). A change this large "
                                 "is better as a new request: cancel this job and submit the combined requirement" % int(max_items))
            item = {"n": len(data["items"]) + 1, "text": text, "at": _now(), "batch": None, "status": "pending",
                    "applied_at": None, "note": "", "kind": kind}
            data["items"].append(item)
            self._save(data)
            return dict(item)

    def unapplied(self):
        """Items recorded but not applied yet (a half-applied batch included)."""
        return [i for i in self.items() if i["status"] == "pending"]

    def claim_batch(self):
        """-> (batch number, items) for the batch to apply now: the one left half-done by a crash, else every pending item as a new batch."""
        with self.lock:
            data = self._load()
            open_items = [i for i in data["items"] if i["status"] == "pending"]
            if not open_items:
                return None, []
            in_progress = [i["batch"] for i in open_items if i["batch"]]
            if in_progress:
                batch = min(in_progress)
            else:
                batch = max([i["batch"] or 0 for i in data["items"]] or [0]) + 1
                for i in open_items:
                    i["batch"] = batch
                self._save(data)
            return batch, [dict(i) for i in open_items if i["batch"] == batch]

    def mark_applied(self, batch):
        with self.lock:
            data = self._load()
            for i in data["items"]:
                if i["batch"] == batch and i["status"] == "pending":
                    i.update(status="applied", applied_at=_now())
            self._save(data)

    def mark_not_applied(self, note):
        """The job finished (delivered) before these were picked up."""
        with self.lock:
            data = self._load()
            hit = [i for i in data["items"] if i["status"] == "pending"]
            for i in hit:
                i.update(status="not_applied", note=note)
            if hit:
                self._save(data)
            return len(hit)

    def in_force(self):
        """Amendments the agents must see: applied ones and the batch being applied right now."""
        return [i for i in self.items() if i["status"] == "applied" or (i["status"] == "pending" and i["batch"])]

    def summary(self):
        items = self.items()
        return {"applied": sum(i["status"] == "applied" for i in items), "pending": sum(i["status"] == "pending" for i in items),
                "not_applied": sum(i["status"] == "not_applied" for i in items)}


def render_for_agents(items):
    """The block added to every agent's task once amendments are in force."""
    if not items:
        return ""
    lines = ["", "Amendments to the original request (made after the job started; where they conflict with the request, the amendment wins):"]
    lines += ["- Amendment %d: %s" % (i["n"], " ".join(i["text"].split())) for i in items]
    return "\n".join(lines) + "\n"


# -- cancellation ---------------------------------------------------------------------------------------------------
def request_cancel(path, reason):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        json.dump({"requested_at": _now(), "reason": (reason or "").strip()}, f, indent=2)
        f.write("\n")


def cancel_requested(path):
    """-> the cancel request dict, or None."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {"reason": ""} if os.path.exists(path) else None
    return data if isinstance(data, dict) else {"reason": ""}
