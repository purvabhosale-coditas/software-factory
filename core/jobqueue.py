"""A small, durable request queue shared by every factory process.

`factory submit` (or `factory run` when the factory is already at its concurrency limit) adds a request; any number of
`factory worker` processes take requests in order, but never more than `queue.max_concurrent` jobs run at once across all
of them. State lives in factory/queue.json, guarded by a cross-process file lock, so a request is claimed exactly once
and a crashed worker's request is put back (or marked interrupted if its job had already started).

Request states: queued -> running -> done | needs-human | failed | cancelled, or interrupted (the worker died after the job
started: `factory resume <job>` continues it and the request follows the job). A request that is still queued can be amended
(its text is edited) or cancelled (removed); once it runs, `factory amend|cancel` act on its job. No AI vendor or model is involved.
"""
import json
import os
import time

from .amendments import AmendError
from .filelock import FileLock, pid_alive

FINAL = ("done", "needs-human", "failed", "cancelled")
FROM_JOB = {"completed": "done", "needs-human": "needs-human", "failed": "failed", "cancelled": "cancelled"}


class QueueFull(Exception):
    pass


def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


class JobQueue:
    def __init__(self, path, board, job_running):
        """board: the orchestrator's Board. job_running(job_id) -> True while a live process is running that job."""
        self.path, self.board, self.job_running = path, board, job_running
        self.lock = FileLock(path + ".lock")

    # -- storage (callers hold the lock) ------------------------------------------------------------------------
    def _load(self):
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            data = {}
        if not isinstance(data, dict) or not isinstance(data.get("requests"), list):
            data = {"requests": []}
        return data

    def _save(self, data):
        tmp = self.path + ".tmp"
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            json.dump(data, f, indent=2)
            f.write("\n")
        for _ in range(50):
            try:
                os.replace(tmp, self.path)
                return
            except PermissionError:  # a reader (the dashboard) may briefly hold the file on Windows
                time.sleep(0.05)
        os.replace(tmp, self.path)

    def _sync(self, data):
        """Bring request states in line with reality (dead workers, jobs finished by someone else). -> changed?"""
        changed = False
        for e in data["requests"]:
            if e["status"] not in ("running", "interrupted"):
                continue
            job = self.board.get(e["job"]) if e.get("job") else None
            if job and job["status"] in FROM_JOB:
                e["status"], changed = FROM_JOB[job["status"]], True
                e["finished_at"] = e.get("finished_at") or _now()
                continue
            worker_alive = pid_alive(e.get("worker_pid"))
            if e["status"] == "running" and not worker_alive:
                if e.get("job") and not self.job_running(e["job"]):
                    e["status"], changed = "interrupted", True
                elif not e.get("job"):
                    e["status"], e["worker_pid"], changed = "queued", None, True  # never started: back in line
            elif e["status"] == "interrupted" and e.get("job") and self.job_running(e["job"]):
                e["status"], changed = "running", True  # someone ran `factory resume`
        return changed

    def _active(self, data):
        """Jobs running right now, whoever started them."""
        live = {j["id"] for j in self.board.read()["jobs"] if j["status"] == "in_progress" and self.job_running(j["id"])}
        starting = 0
        for e in data["requests"]:
            if e["status"] == "running" and pid_alive(e.get("worker_pid")):
                if e.get("job"):
                    live.add(e["job"])
                else:
                    starting += 1
        return len(live) + starting

    # -- operations ----------------------------------------------------------------------------------------------
    def snapshot(self):
        with self.lock:
            data = self._load()
            if self._sync(data):
                self._save(data)
            return data["requests"], self._active(data)

    def active_count(self):
        return self.snapshot()[1]

    def counts(self):
        reqs, active = self.snapshot()
        c = {s: 0 for s in ("queued", "running", "interrupted", "done", "needs-human", "failed", "cancelled")}
        for e in reqs:
            c[e["status"]] = c.get(e["status"], 0) + 1
        c["active_jobs"] = active
        return c

    def submit(self, repo, feature, verify, max_queued):
        with self.lock:
            data = self._load()
            self._sync(data)
            if sum(e["status"] == "queued" for e in data["requests"]) >= int(max_queued):
                raise QueueFull("the queue already holds %d waiting requests (queue.max_queued in runtime.yaml)" % int(max_queued))
            n = max([int(e["id"].split("-")[1]) for e in data["requests"] if e.get("id", "").startswith("q-")] or [0]) + 1
            entry = {"id": "q-%03d" % n, "repo": repo, "feature": feature, "verify": verify or None, "status": "queued",
                     "submitted_at": _now(), "worker_pid": None, "job": None, "started_at": None, "finished_at": None, "error": ""}
            data["requests"].append(entry)
            self._save(data)
            position = sum(e["status"] == "queued" for e in data["requests"])
            return dict(entry), position

    def claim(self, max_concurrent):
        """Take the oldest waiting request if fewer than `max_concurrent` jobs are running. -> request or None."""
        with self.lock:
            data = self._load()
            changed = self._sync(data)
            entry = None
            if self._active(data) < int(max_concurrent):
                entry = next((e for e in data["requests"] if e["status"] == "queued"), None)
                if entry:
                    entry.update(status="running", worker_pid=os.getpid(), started_at=_now())
                    changed = True
            if changed:
                self._save(data)
            return dict(entry) if entry else None

    def _update(self, qid, **fields):
        with self.lock:
            data = self._load()
            for e in data["requests"]:
                if e["id"] == qid:
                    e.update(fields)
            self._save(data)

    def amend(self, qid, text, max_amendments):
        """Edit a request that has not started: the amendment is appended to its text. -> the amendment as recorded."""
        text = (text or "").strip()
        if not text:
            raise AmendError("an amendment needs text: say what should change")
        with self.lock:
            data = self._load()
            self._sync(data)
            e = next((x for x in data["requests"] if x["id"] == qid), None)
            if e is None or e["status"] != "queued":
                raise AmendError("request %s is not waiting in the queue (%s)%s" % (
                    qid, e["status"] if e else "unknown", "; amend its job instead" if e and e.get("job") else ""))
            notes = e.setdefault("amendments", [])
            if len(notes) >= int(max_amendments):
                raise AmendError("request %s already holds %d amendment(s) (amend.max_per_job in runtime.yaml); cancel it and submit the "
                                 "combined requirement" % (qid, int(max_amendments)))
            notes.append(text)
            e["feature"] = "%s\n\nAmendment %d: %s" % (e["feature"], len(notes), text)
            self._save(data)
            return {"n": len(notes), "text": text}

    def cancel(self, qid, reason=""):
        """Remove a request that has not started."""
        with self.lock:
            data = self._load()
            self._sync(data)
            e = next((x for x in data["requests"] if x["id"] == qid), None)
            if e is None or e["status"] != "queued":
                raise AmendError("request %s is not waiting in the queue (%s)%s" % (
                    qid, e["status"] if e else "unknown", "; cancel its job instead" if e and e.get("job") else ""))
            e.update(status="cancelled", finished_at=_now(), error=(reason or "cancelled by a human")[:300])
            self._save(data)

    def attach_job(self, qid, jid):
        self._update(qid, job=jid)

    def finish(self, qid, status, error=""):
        self._update(qid, status=status, finished_at=_now(), error=(error or "")[:300])

    def waiting(self):
        return sum(e["status"] == "queued" for e in self.snapshot()[0])
