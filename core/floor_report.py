"""Reporting to Factory Floor (the buildathon's live screen): small JSON messages over HTTP.

What is sent, following the organisers' reporting guide:
  pipeline      once at the start (and again after a failed send): the stage names, in order
  heartbeat     every 60 s while the factory process is alive, even when idle: stage, status, now, progress, tests,
                agents_active, human_interventions, links, usage (running totals per model)
  stage_change  at once when the stage or status changes (light: stage, status, now)
  human_intervention / artifact   when a person acts / a pull request is opened or work is merged
  done          ONLY when a person runs `factory finish` (or presses the dashboard button): your first `done` fixes your
                finish time, so it is never sent automatically.

Rules this code keeps:
  * Reporting can never hurt the factory: every error is caught, every call has a short timeout, sending happens on its own
    thread (never inside an agent's loop) and a failed or refused message is simply dropped, except `done`, which is retried.
  * The team token is read from the environment (FACTORY_REPORT_TOKEN) only. It is never written to a file, a log, the
    status files or the dashboard. The URL comes from FACTORY_REPORT_URL or `report.url` in runtime.yaml.
  * At most `report.max_per_minute` messages a minute (default 20; the server allows 30). Extra non-critical messages are dropped.
  * Numbers are the run's own. Tests are omitted when the runner prints no counts. Tokens are the backend's reported figures;
    estimates from text length are used only for a model whose backend reported nothing at all. `cost_usd` is sent only when
    every call of that model has a configured price (otherwise the server prices it); never a guess.
  * `human_interventions` counts what a person did after the first request: approve, send back, amend, an answer that is not
    "keep the default", resume and cancel. Submitting the ticket and "keep the default" do not count. It is a plain local log
    (factory/interventions.jsonl) so it can be checked.
  * Totals are "since the start": everything after the baseline set by `factory floor baseline` (rehearsal runs excluded).
"""
import json
import os
import queue
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque

from . import gitops, status_report, usage
from .filelock import FileLock

CANONICAL = ["discovery", "spec", "build", "test", "browser", "review", "approval", "deliver"]
STAGE_OF = {"queued": "discovery", "discovery": "discovery", "spec": "spec", "amending": "spec", "needs-answer": "spec",
            "implement": "build", "rework": "build", "test_execution": "test", "browser_check": "browser", "review": "review",
            "approval": "approval", "merging": "deliver", "opening-pr": "deliver", "merged": "deliver", "pr-opened": "deliver"}
VERB = {"discovery": "Studying the repository", "spec": "Writing the spec", "build": "Building and writing tests",
        "test": "Running the tests", "browser": "Checking it in a real browser", "review": "Reviewing the change",
        "approval": "Final approval", "deliver": "Delivering the change"}
DEFAULTS = {"enabled": "auto", "url": "", "token_env": "FACTORY_REPORT_TOKEN", "interval_seconds": 60, "timeout_seconds": 5,
            "max_per_minute": 20, "dry_run": False, "stage_names": {}}
CRITICAL = ("pipeline", "done", "human_intervention")


class FloorConfigError(Exception):
    pass


def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def _clip(text, n):
    return " ".join(str(text or "").split())[:n]


# -- settings ------------------------------------------------------------------------------------------------------------
def settings(runtime, env=None):
    """-> dict. `error` is set (and reporting off) for a bad configuration; it never raises, so a typo cannot stop the factory."""
    env = os.environ if env is None else env
    cfg = dict(DEFAULTS)
    cfg.update(runtime.get("report") or {})
    out = {"error": "", "token": "", "mode": "off"}
    try:
        url = str(env.get("FACTORY_REPORT_URL") or cfg.get("url") or "").strip()
        if url:
            p = urllib.parse.urlparse(url)
            if p.scheme not in ("http", "https") or not p.netloc:
                raise FloorConfigError("report.url / FACTORY_REPORT_URL must be an http(s) address, like http://SERVER:8787/v1/events")
        out["url"] = url
        out["host"] = urllib.parse.urlparse(url).netloc if url else ""
        out["token"] = str(env.get(str(cfg["token_env"]), "") or "").strip()
        out["interval_seconds"] = min(60, max(10, int(cfg["interval_seconds"])))
        out["timeout_seconds"] = min(10.0, max(1.0, float(cfg["timeout_seconds"])))
        out["max_per_minute"] = min(28, max(1, int(cfg["max_per_minute"])))
        names = cfg.get("stage_names")
        names = names if isinstance(names, dict) else {}   # "{}" or empty means: keep the default names
        stages = [_clip(names.get(c) or c, 200) for c in CANONICAL]   # an empty name means the default
        if any(not s or len(s) > 30 for s in stages) or len({s.lower() for s in stages}) != len(stages):
            raise FloorConfigError("report.stage_names must give every stage a different name of 1 to 30 characters")
        out["stages"], out["names"] = stages, dict(zip(CANONICAL, stages))
        dry = cfg.get("dry_run") is True or str(cfg.get("dry_run")).lower() in ("true", "1", "yes") or \
            str(env.get("FACTORY_REPORT_DRY_RUN", "")).lower() in ("1", "true", "yes")
        flag = str(cfg.get("enabled")).strip().lower()
        if flag in ("false", "0", "no", "off"):
            out["mode"] = "off"
        elif dry:
            out["mode"] = "dry-run"
        elif url and out["token"]:
            out["mode"] = "live"
        elif flag in ("true", "1", "yes", "on"):
            raise FloorConfigError("reporting is on but the address or the token is missing: set FACTORY_REPORT_URL and %s" % cfg["token_env"])
    except (FloorConfigError, ValueError, TypeError) as e:
        out["error"], out["mode"] = str(e), "off"
        out.setdefault("stages", list(CANONICAL))
        out.setdefault("names", {c: c for c in CANONICAL})
        out.setdefault("interval_seconds", 60)
        out.setdefault("timeout_seconds", 5.0)
        out.setdefault("max_per_minute", 20)
        out.setdefault("url", "")
        out.setdefault("host", "")
    return out


# -- baseline and the intervention log -----------------------------------------------------------------------------------
def baseline(fdir):
    """ISO time before which nothing counts (set by `factory floor baseline`), or ''."""
    try:
        with open(os.path.join(fdir, "floor-baseline.json"), "r", encoding="utf-8") as fh:
            return str(json.load(fh).get("since") or "")
    except (OSError, ValueError, AttributeError):
        return ""


def set_baseline(fdir):
    since = _now()
    with open(os.path.join(fdir, "floor-baseline.json"), "w", encoding="utf-8", newline="\n") as fh:
        json.dump({"since": since}, fh)
    return since


def record_intervention(fdir, kind, job, detail=""):
    """Append one human action to factory/interventions.jsonl. Safe across processes."""
    path = os.path.join(fdir, "interventions.jsonl")
    row = json.dumps({"ts": _now(), "kind": kind, "job": job, "detail": _clip(detail, 200)}) + "\n"
    with FileLock(path + ".lock"):
        with open(path, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(row)


def interventions_total(fdir):
    since, n = baseline(fdir), 0
    try:
        with open(os.path.join(fdir, "interventions.jsonl"), "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict) and str(row.get("ts", "")) >= since:
                    n += 1
    except OSError:
        pass
    return n


# -- what to say ------------------------------------------------------------------------------------------------------------
def public_repo_url(raw):
    """A browsable https address for a git remote, with any credentials removed. None if it cannot be made safely."""
    raw = (raw or "").strip()
    m = re.match(r"^[\w.-]+@([\w.-]+):(.+?)(?:\.git)?/?$", raw)
    if m:
        return "https://%s/%s" % (m.group(1), m.group(2))
    p = urllib.parse.urlparse(raw)
    if p.scheme in ("http", "https") and p.hostname:
        host = p.hostname + (":%d" % p.port if p.port else "")
        return "%s://%s%s" % (p.scheme, host, re.sub(r"\.git/?$", "", p.path or ""))
    return None


def _primary(f, jobs, running):
    waiting = [j for j in jobs if j["status"] == "needs-human"]
    broken = [j for j in jobs if j["status"] in ("failed", "interrupted") or (j["status"] == "in_progress" and j["id"] not in running)]
    for group in (list(running.values()), waiting, broken):
        if group:
            return max(group, key=lambda j: j.get("updated_at", "")), group is waiting, group is broken
    return (jobs[-1] if jobs else None), False, False


def derive(f, cfg, jobs, last_stage="", finished=None):
    """-> (stage display name, status, now line). Cheap: reads the board and the job locks only."""
    running = {j["id"]: j for j in jobs if j["status"] == "in_progress" and f.job_running(j["id"])}
    primary, waiting, broken = _primary(f, jobs, running)
    canon = STAGE_OF.get(primary["stage"]) if primary else None
    canon = canon or (last_stage if last_stage in CANONICAL else "discovery")
    title = _clip((primary or {}).get("feature", "").split("\n")[0], 80)
    if running:
        agents = [r for j in running.values() for r, s in (j.get("agents") or {}).items() if s == "running"]
        now = "%s: %s%s" % (VERB[canon], title, " (%s)" % ", ".join(sorted(set(agents))) if agents else "")
        status = "working"
    elif primary and waiting:
        status, now = "waiting_on_human", "Waiting for a person on %s: %s" % (primary["id"], _clip(primary.get("reason") or "needs a decision", 120))
    elif primary and broken:
        status, now = "blocked", "Blocked, %s: %s" % (primary["id"], _clip(primary.get("reason") or primary["status"], 120))
    elif finished:
        status, now = "done", _clip(finished.get("message") or "Finished", 200)
    else:
        queued = f.queue.counts().get("queued", 0)
        status = "waiting_on_human"
        now = "%d request(s) queued and no worker is running" % queued if queued else "Waiting for the next ticket"
    return cfg["names"][canon], status, _clip(now, 200), canon


def usage_block(f, since=""):
    """Running totals per model id, since the baseline. Tokens: the backend's reported figures; estimates only for a model whose
    backend reported nothing. cost_usd: only when every call of that model has a configured price."""
    prices = f.registry.prices()
    per = {}
    calls = 0
    for j in f.board.read()["jobs"]:
        for r in usage.read(f.jf(j["id"], "usage.jsonl")):
            if str(r.get("ts", "")) < since:
                continue
            calls += 1
            bucket = per.setdefault(f.registry.model_id(r.get("alias")), {"reported": [], "estimated": []})
            bucket["estimated" if r.get("estimated") else "reported"].append(r)
    by_model = []
    for model, b in sorted(per.items()):
        s = usage.summarize(b["reported"] or b["estimated"], prices)
        entry = {"model": model, "input_tokens": s["prompt_tokens"], "output_tokens": s["completion_tokens"]}
        if s["cache_read_tokens"]:
            entry["cache_read_tokens"] = s["cache_read_tokens"]
        if s["cost_usd"] is not None and s["cost_complete"] and s["calls"]:
            entry["cost_usd"] = s["cost_usd"]
        by_model.append(entry)
    return {"llm_calls": calls, "by_model": by_model}


def progress_block(f, jobs, since=""):
    items = status_report._backlog(f.backlog_path)
    if items:
        return {"done": sum(1 for d, _, _ in items if d), "total": len(items)}
    mine = [j for j in jobs if str(j.get("created_at", "")) >= since and j["status"] != "cancelled"]
    total = len(mine) + f.queue.counts().get("queued", 0)
    return {"done": sum(j["status"] == "completed" for j in mine), "total": total} if total else None


def build_message(f, cfg, rep, kind="heartbeat", last_stage="", finished=None, repo_urls=None, extra=None):
    """The full message for `kind`. `rep` is a status_report.build() result (tests, commits, queue)."""
    jobs = f.board.read()["jobs"]
    since = baseline(f.fdir)
    stage, status, now, canon = derive(f, cfg, jobs, last_stage, finished)
    msg = {"type": kind, "stage": stage, "status": status, "now": now}
    prog = progress_block(f, jobs, since)
    if prog:
        msg["progress"] = prog
    t = (rep or {}).get("tests") or {}
    if t.get("state") == "counts":
        msg["tests"] = {"passed": int(t["passing"]), "failed": int(t["failed"])}
    msg["agents_active"] = sum(1 for j in jobs if j["status"] == "in_progress" for s in (j.get("agents") or {}).values() if s == "running")
    msg["human_interventions"] = interventions_total(f.fdir)
    links = _links(f, jobs, cfg, repo_urls if repo_urls is not None else {})
    if links:
        msg["links"] = links
    msg["usage"] = usage_block(f, since)
    msg.update(extra or {})
    return msg, canon


def _links(f, jobs, cfg, cache):
    """repo only: the remote of the newest job's repository, credentials removed. (A pull request goes in an `artifact` message.)"""
    for j in reversed(jobs):
        try:
            repo = f.meta(j["id"])["repository_path"]
        except Exception:  # noqa: BLE001  a job folder removed by hand
            continue
        if repo not in cache:
            remote = (f.runtime.get("delivery") or {}).get("remote") or "origin"
            try:
                cache[repo] = public_repo_url(gitops.remote_url(repo, remote))
            except Exception:  # noqa: BLE001
                cache[repo] = None
        return {"repo": cache[repo]} if cache[repo] else {}
    return {}


# -- the reporter ---------------------------------------------------------------------------------------------------------------
class FloorReporter:
    def __init__(self, f):
        self.f = f
        self.q = queue.Queue(maxsize=100)
        self.stop_event = threading.Event()
        self.thread = None
        self.busy = False                      # the sender thread holds a message it has not finished with
        self.guard = threading.Lock()          # one send at a time
        self.sent_times = deque()
        self.need_pipeline = True
        self.blocked_until = 0.0
        self.last_stage = ""                   # canonical name of the last stage seen, kept while a job is stopped
        self.last_sent = ("", "")              # (stage, status) the server last accepted
        self.queued_state = ("", "")           # (stage, status) of the last stage_change queued
        self.repo_urls = {}
        self.state = {"sent": 0, "dropped": 0, "last_ok": None, "last_http": None, "last_error": "", "problems": []}

    # settings are read at each use, so a token exported after start-up (or a changed runtime.yaml entry) is picked up
    def cfg(self):
        return settings(self.f.runtime)

    def active(self):
        return self.cfg()["mode"] in ("live", "dry-run")

    def finished(self):
        try:
            with open(os.path.join(self.f.fdir, "finished.json"), "r", encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return None

    # -- public, never raising ----------------------------------------------------------------------------------------
    def beat(self, rep):
        """Called by the factory's heartbeat thread once a report is written: queue a full heartbeat."""
        try:
            cfg = self.cfg()
            if cfg["mode"] not in ("live", "dry-run"):
                self._write_status(cfg)
                return
            self._ensure_thread()
            fin = self.finished()
            if fin and any(j["status"] == "in_progress" for j in self.f.board.read()["jobs"]):
                self._clear_finished()          # work started again after `finish`: the screen goes back to working (as the guide says)
                fin = None
            msg, canon = build_message(self.f, cfg, rep, "heartbeat", self.last_stage, fin, self.repo_urls)
            self.last_stage = canon
            self._enqueue(msg)
        except Exception as e:  # noqa: BLE001
            self._note_error("could not build the heartbeat: %s" % e)

    def event(self, kind, message="", **fields):
        """human_intervention or artifact: sent as soon as possible."""
        try:
            if not self.active():
                return
            self._ensure_thread()
            msg = {"type": kind}
            if message:
                msg["message"] = _clip(message, 300)
            if kind == "human_intervention":
                msg["human_interventions"] = interventions_total(self.f.fdir)
            msg.update(fields)
            self._enqueue(msg)
        except Exception as e:  # noqa: BLE001
            self._note_error("could not queue %s: %s" % (kind, e))

    def changed(self):
        """The board moved (stage or status). Work out where the factory is now, and if that differs from what was last queued,
        queue a stage_change. Cheap (the board and the job locks) and never blocks: the sender thread does the network part."""
        try:
            cfg = self.cfg()
            if cfg["mode"] not in ("live", "dry-run"):
                return
            self._ensure_thread()
            stage, status, now, canon = derive(self.f, cfg, self.f.board.read()["jobs"], self.last_stage, self.finished())
            self.last_stage = canon
            if (stage, status) == self.queued_state:
                return
            self.queued_state = (stage, status)
            self._enqueue({"type": "stage_change", "stage": stage, "status": status, "now": now})
        except Exception as e:  # noqa: BLE001
            self._note_error("could not note a stage change: %s" % e)

    def finish(self, message=""):
        """Send `done` (compulsory at the end, your first one fixes the finish time). Retries. -> {"sent", "http", "error", "message"}."""
        cfg = self.cfg()
        if cfg["mode"] == "off":
            return {"sent": False, "http": None, "message": "",
                    "error": cfg["error"] or "reporting is not configured: set FACTORY_REPORT_URL and FACTORY_REPORT_TOKEN"}
        rep = None
        try:
            rep = status_report.build(self.f)
        except Exception:  # noqa: BLE001
            pass
        fin = {"at": _now(), "message": _clip(message, 200) or self._default_done_message(rep)}
        try:
            msg, _ = build_message(self.f, cfg, rep, "done", self.last_stage, fin, self.repo_urls, extra={"message": fin["message"], "status": "done"})
        except Exception as e:  # noqa: BLE001
            msg = {"type": "done", "message": fin["message"]}
            self._note_error("done: could not add the numbers (%s); sending the bare message" % e)
        result = {"sent": False, "http": None, "error": "", "message": fin["message"]}
        for attempt in range(3):
            code, _, err = self._deliver(msg, critical=True)
            result["http"], result["error"] = code, err
            if code == 202:
                result["sent"] = True
                break
            if code in (400, 401):      # retrying will not help: the person has to fix the message or the token
                break
            time.sleep(2)
        if result["sent"]:
            with open(os.path.join(self.f.fdir, "finished.json"), "w", encoding="utf-8", newline="\n") as fh:
                json.dump(fin, fh)
            self._write_status(cfg)
        return result

    def _default_done_message(self, rep):
        jobs = [j for j in self.f.board.read()["jobs"] if j["status"] != "cancelled"]
        done = sum(j["status"] == "completed" for j in jobs)
        t = (rep or {}).get("tests") or {}
        tests = ", %d/%d tests passing" % (t["passing"], t["total"]) if t.get("state") == "counts" else ""
        return "%d of %d tasks delivered%s" % (done, len(jobs), tests)

    def _clear_finished(self):
        try:
            os.remove(os.path.join(self.f.fdir, "finished.json"))
        except OSError:
            pass

    def preview(self, rep=None):
        """The messages that would be sent right now, without sending anything. -> [message]. The token is never part of them."""
        cfg = self.cfg()
        rep = rep or status_report.build(self.f)
        beat, canon = build_message(self.f, cfg, rep, "heartbeat", self.last_stage, self.finished(), self.repo_urls)
        return [{"type": "pipeline", "stages": cfg["stages"], "stage": beat["stage"]}, beat]

    # -- internals --------------------------------------------------------------------------------------------------------
    def _enqueue(self, msg):
        try:
            self.q.put_nowait(msg)
        except queue.Full:
            if msg["type"] in CRITICAL:        # make room for a message that must not be lost
                try:
                    self.q.get_nowait()
                    self.q.task_done()
                    self.state["dropped"] += 1
                    self.q.put_nowait(msg)
                    return
                except (queue.Empty, queue.Full):
                    pass
            self.state["dropped"] += 1

    def _ensure_thread(self):
        if self.thread is None or not self.thread.is_alive():
            self.stop_event.clear()
            self.thread = threading.Thread(target=self._run, name="floor-report", daemon=True)
            self.thread.start()

    def drain(self, timeout=8):
        """Wait (a few seconds at most) until everything queued has been sent, so a short-lived process does not exit with
        its last message unsent. -> True if the queue emptied."""
        if self.thread is None or not self.thread.is_alive():
            return True
        end = time.time() + timeout
        while time.time() < end:
            if self.q.unfinished_tasks == 0 and not self.busy and not self.guard.locked():
                return True
            time.sleep(0.1)
        return False

    def stop(self):
        self.stop_event.set()
        t = self.thread
        if t is not None:
            t.join(timeout=8)

    def _run(self):
        while not self.stop_event.is_set():
            got = False
            try:
                try:
                    msg = self.q.get(timeout=1.0)
                    got = True
                except queue.Empty:
                    msg = None
                if msg is not None:
                    self.busy = True
                    self._deliver(msg)
            except Exception as e:  # noqa: BLE001  nothing may kill the reporter
                self._note_error("reporter loop: %s" % e)
                self.stop_event.wait(2)
            finally:
                self.busy = False
                if got:
                    self.q.task_done()   # lets drain() know this message is finished with, not merely taken off the queue

    def _slot(self, cfg, critical):
        """Wait for (critical) or refuse (otherwise) when the per-minute budget or a 429 back-off says so."""
        while True:
            t = time.time()
            while self.sent_times and t - self.sent_times[0] > 60:
                self.sent_times.popleft()
            if t >= self.blocked_until and len(self.sent_times) < cfg["max_per_minute"]:
                self.sent_times.append(t)
                return True
            if not critical:
                return False
            time.sleep(min(2.0, max(0.2, self.blocked_until - t) if t < self.blocked_until else 1.0))

    def _deliver(self, msg, critical=None):
        """Send one message (with a `pipeline` first if one is owed). -> (http status or None, reply dict or None, error text)."""
        critical = msg["type"] in CRITICAL if critical is None else critical
        with self.guard:
            cfg = self.cfg()
            if cfg["mode"] == "off":
                return None, None, cfg["error"] or "reporting is off"
            if self.need_pipeline and msg["type"] != "pipeline":
                first = {"type": "pipeline", "stages": cfg["stages"], "stage": msg.get("stage") or cfg["stages"][0]}
                code, _, _ = self._post_one(cfg, first, True)
                if code != 202 and not critical:
                    return code, None, "pipeline not accepted yet"
            return self._post_one(cfg, msg, critical)

    def _post_one(self, cfg, msg, critical):
        if not self._slot(cfg, critical):
            self.state["dropped"] += 1
            return None, None, "over the per-minute budget"
        if cfg["mode"] == "dry-run":
            with open(os.path.join(self.f.fdir, "floor-dryrun.jsonl"), "a", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps({"at": _now(), "message": msg}) + "\n")
            return self._record(cfg, msg, 202, {"dry_run": True}, "")
        body = json.dumps(msg).encode("utf-8")
        if len(body) > 30000:          # the server takes 32 KB
            msg = {k: v for k, v in msg.items() if k != "usage"}
            body = json.dumps(msg).encode("utf-8")
        req = urllib.request.Request(cfg["url"], data=body, method="POST",
                                     headers={"Content-Type": "application/json", "Authorization": "Bearer " + cfg["token"]})
        try:
            with urllib.request.urlopen(req, timeout=cfg["timeout_seconds"]) as resp:
                return self._record(cfg, msg, resp.status, self._json(resp.read()), "")
        except urllib.error.HTTPError as e:
            reply = self._json(e.read())
            err = "HTTP %d" % e.code
            if e.code == 429:
                self.blocked_until = time.time() + 30
            return self._record(cfg, msg, e.code, reply, err)
        except Exception as e:  # noqa: BLE001  URLError, timeouts, resets: whatever it is, the factory goes on
            self.need_pipeline = True
            return self._record(cfg, msg, None, None, "cannot reach Factory Floor: %s" % e.__class__.__name__)

    @staticmethod
    def _json(raw):
        try:
            data = json.loads((raw or b"")[:20000].decode("utf-8", "replace"))
            return data if isinstance(data, dict) else {}
        except ValueError:
            return {}

    def _record(self, cfg, msg, code, reply, err):
        st = self.state
        st["last_http"] = code
        if code == 202:
            st["sent"] += 1
            st["last_ok"], st["last_error"], st["problems"] = _now(), "", []
            if msg["type"] == "pipeline":
                self.need_pipeline = False
            if "stage" in msg and "status" in msg:
                self.last_sent = (msg["stage"], msg["status"])
        else:
            if code == 401:
                err = "the team token was rejected (HTTP 401): check %s" % "FACTORY_REPORT_TOKEN"
            elif code == 400:
                st["problems"] = [str(p)[:200] for p in (reply or {}).get("problems", [])][:5]
                err = "Factory Floor refused a %s message (HTTP 400): %s" % (msg["type"], "; ".join(st["problems"]) or "no reason given")
                if msg["type"] == "pipeline":
                    self.need_pipeline = True
            elif code is not None and code >= 500:
                self.need_pipeline = True
            if err != st["last_error"]:
                self.f.log("floor report: %s" % err)
            st["last_error"] = err
        self._write_status(cfg)
        return code, reply, err

    def _note_error(self, text):
        if text != self.state["last_error"]:
            self.f.log("floor report: %s" % text)
        self.state["last_error"] = text

    def _write_status(self, cfg):
        """factory/floor-status.json: whether reporting works, for the dashboard. No token, no full address, only the host."""
        try:
            fin = self.finished()
            data = dict(self.state, mode=cfg["mode"], host=cfg.get("host", ""), config_error=cfg["error"], stage=self.last_sent[0],
                        status=self.last_sent[1], updated_at=_now(), interventions=interventions_total(self.f.fdir),
                        finished=fin.get("message") if fin else None, interval_seconds=cfg["interval_seconds"])
            tmp = os.path.join(self.f.fdir, "floor-status.json.%d.tmp" % os.getpid())
            with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
                json.dump(data, fh, indent=2)
            os.replace(tmp, os.path.join(self.f.fdir, "floor-status.json"))
        except OSError:
            pass
