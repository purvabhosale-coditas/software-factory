"""`factory dashboard`: serves factory/dashboard.html and takes new tickets from it.

The plain dashboard is a static, read-only page. This server adds the writes a person needs to work with the factory, and
nothing else:
  * POST /api/tickets turns a form (title, description, acceptance notes, repository, optional verify command) into a queued
    request, exactly like `factory submit`.
  * GET /api/questions lists what the factory is asking a human (open spec questions, and jobs that need a decision);
    POST /api/answers answers a spec question; POST /api/jobs/<id>/<approve|rework|resume|amend|cancel> answers a decision.
    Each does exactly what the CLI command of the same name does (see README), and nothing the CLI cannot do.
Unless started with --no-worker it also runs a worker thread, so a submitted ticket starts as soon as the concurrency limit
allows, and the run is the normal pipeline (spec, build, tests, reviews, pull request). An action that continues a job
(approve, resume, an answer that unblocks it) runs on its own thread in this process.

Safety, because a page that can start work is a page that can be abused:
  * it listens on 127.0.0.1 only; the Host header must match (blocks DNS-rebinding), and a cross-site Origin is refused;
  * the write needs a random token that this server hands only to its own page (GET /api/config), and a JSON content type,
    which a browser will not send cross-site without a pre-flight this server never grants (no CORS headers are set);
  * only files the dashboard needs are served (board, status, history, queue, job reports), never outside factory/;
  * the repository must be an existing git repository, and sizes are capped.
It is a convenience for one person on their own machine, not an internet-facing service: it has no user accounts.
"""
import hmac
import json
import mimetypes
import os
import re
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import gitops

MAX_BODY = 40000
ACTION_WAIT = 2.0   # seconds an action may take before the page is told it carries on in the background
LIMITS = {"title": 120, "description": 6000, "acceptance": 3000, "verify": 300}
STATIC = {"dashboard.html", "board.json", "status.json", "status.md", "status-history.jsonl", "queue.json", "backlog.md",
          "floor-status.json"}
TYPES = {".html": "text/html; charset=utf-8", ".json": "application/json", ".jsonl": "text/plain; charset=utf-8",
         ".md": "text/plain; charset=utf-8", ".txt": "text/plain; charset=utf-8", ".log": "text/plain; charset=utf-8"}


class TicketError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def ticket_feature(title, description="", acceptance=""):
    """The request text the agents receive: title first, then the description and the ticket's own acceptance notes."""
    parts = [title.strip()]
    if description.strip():
        parts.append(description.strip())
    if acceptance.strip():
        parts.append("Acceptance notes from the ticket (the spec must cover each of these):\n" + acceptance.strip())
    return "\n\n".join(parts)


def clean_ticket(data):
    """Validate the form. -> (feature text, repo path, verify list). Raises TicketError."""
    if not isinstance(data, dict):
        raise TicketError("send a JSON object")
    fields = {}
    for key in ("title", "description", "acceptance", "verify", "repo"):
        value = data.get(key, "")
        if value is None:
            value = ""
        if not isinstance(value, str):
            raise TicketError("'%s' must be text" % key)
        fields[key] = value.strip()
        if key in LIMITS and len(fields[key]) > LIMITS[key]:
            raise TicketError("'%s' is too long (%d characters at most)" % (key, LIMITS[key]))
    if len(fields["title"]) < 3:
        raise TicketError("give the ticket a title (at least 3 characters)")
    if not fields["repo"]:
        raise TicketError("choose the repository this ticket is for")
    path = os.path.abspath(os.path.expanduser(fields["repo"]))
    if not os.path.isdir(path) or not gitops.is_repo(path):
        raise TicketError("'%s' is not a git repository on this machine" % fields["repo"])
    verify = [ln.strip() for ln in fields["verify"].splitlines() if ln.strip()]
    return ticket_feature(fields["title"], fields["description"], fields["acceptance"]), gitops.toplevel(path), verify


def known_repos(f, extra=()):
    """Repositories to offer in the form: those given on the command line, in runtime.yaml (intake.repos), and earlier jobs'."""
    seen, out = set(), []
    configured = (f.runtime.get("intake") or {}).get("repos") or []
    candidates = list(extra) + (configured if isinstance(configured, list) else [configured])
    for j in reversed(f.board.read()["jobs"]):
        try:
            candidates.append(f.meta(j["id"])["repository_path"])
        except Exception:  # noqa: BLE001  a job folder removed by hand
            pass
    for c in candidates:
        c = os.path.abspath(os.path.expanduser(str(c)))
        if c not in seen and os.path.isdir(c):
            seen.add(c)
            out.append(c)
    return out


def _static_target(f, url_path):
    """Map a URL path to a file the dashboard may read, or None."""
    name = url_path.lstrip("/") or "dashboard.html"
    if name in STATIC:
        return os.path.join(f.fdir, name)
    m = re.fullmatch(r"jobs/([^/\\]+)/(.+)", name)
    if not m or ".." in name.split("/") or "\\" in name:
        return None
    path = os.path.normpath(os.path.join(f.jobs_dir, m.group(1), *m.group(2).split("/")))
    inside = os.path.commonpath([os.path.abspath(f.jobs_dir), os.path.abspath(path)]) == os.path.abspath(f.jobs_dir)
    leaf = os.path.basename(path)
    if not inside or leaf.endswith((".lock", ".tmp")) or not os.path.isfile(path):
        return None
    return path


class DashboardServer:
    def __init__(self, f, host="127.0.0.1", port=8080, with_worker=True, extra_repos=()):
        self.f, self.with_worker, self.extra_repos = f, with_worker, list(extra_repos)
        self.token = secrets.token_urlsafe(24)
        self._stop = threading.Event()
        self._worker = None
        owner = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "FactoryDashboard"

            def log_message(self, *args):
                pass

            # -- helpers
            def _host_ok(self):
                host = (self.headers.get("Host") or "").lower()
                port = self.server.server_address[1]
                return host in ("127.0.0.1:%d" % port, "localhost:%d" % port)

            def _send(self, status, body, ctype):
                data = body if isinstance(body, bytes) else body.encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'")
                self.end_headers()
                self.wfile.write(data)

            def _json(self, status, obj):
                self._send(status, json.dumps(obj), "application/json")

            # -- routes
            def do_GET(self):
                if not self._host_ok():
                    return self._json(403, {"error": "unexpected Host header"})
                path = self.path.split("?")[0]
                if path == "/api/config":
                    return self._json(200, {"intake": True, "token": owner.token, "repos": known_repos(owner.f, owner.extra_repos),
                                            "worker": owner.with_worker, "limits": LIMITS})
                if path == "/api/questions":
                    try:
                        payload = {"questions": owner.f.open_questions(), "decisions": owner.f.pending_decisions(),
                                   "mode": owner.f.question_mode()}
                    except Exception as e:  # noqa: BLE001
                        return self._json(500, {"error": str(e)})
                    return self._json(200, payload)
                target = _static_target(owner.f, path)
                if not target:
                    return self._json(404, {"error": "not found"})
                try:
                    with open(target, "rb") as fh:
                        body = fh.read()
                except OSError:
                    if path == "/queue.json":  # no request has been queued yet: an empty queue, not an error in the browser's console
                        return self._json(200, {"requests": []})
                    return self._json(404, {"error": "not found"})
                self._send(200, body, TYPES.get(os.path.splitext(target)[1].lower()) or mimetypes.guess_type(target)[0] or "text/plain")

            def do_POST(self):
                path = self.path.split("?")[0]
                job_action = re.fullmatch(r"/api/jobs/(\d{3,}-[a-z0-9-]+|q-\d+)/(approve|rework|resume|amend|cancel)", path)
                if path == "/api/tickets":
                    run = self._ticket
                elif path == "/api/answers":
                    run = self._answer
                elif path == "/api/finish":
                    run = self._finish
                elif job_action:
                    def run():
                        return self._job_action(job_action.group(1), job_action.group(2))
                else:
                    return self._json(404, {"error": "not found"})
                try:
                    run()
                except TicketError as e:
                    self._json(e.status, {"error": str(e)})
                except Exception as e:  # noqa: BLE001  a bad request must never take the server down
                    owner.f.log("dashboard: %s failed: %s" % (path, e))
                    self._json(500, {"error": "could not do that: %s" % e})

            def _body(self):
                """Read the request body first (a refusal that leaves it unread can reset the connection before the client sees
                the reason). At most MAX_BODY bytes are kept; a larger body is drained up to 1 MB and then refused."""
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    length = -1
                if length <= 0:
                    return length, b""
                raw = self.rfile.read(min(length, MAX_BODY))
                rest = min(length - len(raw), 1000000)
                while rest > 0:
                    chunk = self.rfile.read(min(rest, 65536))
                    if not chunk:
                        break
                    rest -= len(chunk)
                return length, raw

            def _checked_json(self):
                """Every write goes through here: Host, Origin, token and content type are checked before the body is looked at."""
                length, raw = self._body()
                if not self._host_ok():
                    raise TicketError("unexpected Host header", 403)
                origin = self.headers.get("Origin")
                if origin and origin.lower() not in ("http://127.0.0.1:%d" % self.server.server_address[1], "http://localhost:%d" % self.server.server_address[1]):
                    raise TicketError("cross-site request refused", 403)
                if not hmac.compare_digest(self.headers.get("X-Factory-Token", ""), owner.token):
                    raise TicketError("missing or wrong token: reload the dashboard", 403)
                if not (self.headers.get("Content-Type") or "").lower().startswith("application/json"):
                    raise TicketError("send application/json", 415)
                if length <= 0 or length > MAX_BODY:
                    raise TicketError("the request is empty or too large", 413)
                try:
                    data = json.loads(raw.decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    raise TicketError("the body is not valid JSON")
                if not isinstance(data, dict):
                    raise TicketError("send a JSON object")
                return data

            def _text(self, data, key, limit=2000):
                value = data.get(key, "")
                if value is None:
                    value = ""
                if not isinstance(value, str):
                    raise TicketError("'%s' must be text" % key)
                if len(value) > limit:
                    raise TicketError("'%s' is too long (%d characters at most)" % (key, limit))
                return value.strip()

            def _answer(self):
                data = self._checked_json()
                job, qid, text = self._text(data, "job", 80), self._text(data, "id", 20), self._text(data, "answer")
                keep = data.get("use_default") is True
                if not re.fullmatch(r"Q-\d+", qid) or not job:
                    raise TicketError("say which job and which question (Q-1, Q-2 ...)")
                if not keep and not text:
                    raise TicketError("write an answer, or choose to keep the default")
                try:
                    res = owner.f.answer_question(job, qid, None if keep else text, run=False)
                    continuing = bool(res["needs_run"]) and owner._perform(lambda: owner.f.run_job(res["job"]["id"]), wait=False)
                except TicketError:
                    raise
                except Exception as e:  # noqa: BLE001  FactoryError: unknown job, already answered, job finished ...
                    raise TicketError(str(e), 409)
                owner.f.log("dashboard: %s of %s %s" % (qid, job, "kept at the default" if keep else "answered"))
                self._json(200, {"ok": True, "continuing": continuing,
                                 "note": res["note"] or ("the job continues now" if continuing else "recorded")})

            def _finish(self):
                """Report `done` to Factory Floor. A deliberate act: the first `done` fixes the finish time."""
                data = self._checked_json()
                if data.get("confirm") is not True:
                    raise TicketError("confirm that the run is finished", 400)
                message = self._text(data, "message", 200)
                try:
                    res = owner.f.finish_factory(message, force=data.get("force") is True)
                except Exception as e:  # noqa: BLE001  FactoryError: work is still open
                    raise TicketError(str(e), 409)
                owner.f.log("dashboard: finish %s" % ("sent" if res["sent"] else "not sent: " + str(res["error"])))
                self._json(200 if res["sent"] else 502, {"sent": res["sent"], "message": res["message"], "http": res["http"],
                                                         "error": res["error"] or None})

            def _job_action(self, ident, action):
                data = self._checked_json()
                note = self._text(data, "note")
                f = owner.f
                job = f.board.get(ident)
                if job is None and not ident.startswith("q-"):
                    raise TicketError("unknown job '%s'" % ident, 404)
                if action in ("rework", "amend") and not note:
                    raise TicketError("write what should change", 400)
                if action in ("approve", "rework", "resume"):
                    if job is None:
                        raise TicketError("%s is still waiting in the queue: only amend and cancel apply to it" % ident, 409)
                    if job["status"] in ("completed", "cancelled"):
                        raise TicketError("job %s is already %s" % (ident, job["status"]), 409)
                try:
                    if action == "cancel":
                        res = f.cancel_job(ident, note)
                        message, finished = res["note"] or "cancelled", True
                    elif action == "amend":
                        res = f.amend_job(ident, note, run=False)
                        started = bool(res.get("needs_run")) and owner._perform(lambda: f.run_job(res["job"]["id"]), wait=False)
                        finished = not started
                        message = "recorded; the job continues and applies it first" if started else (res["note"] or "recorded")
                    elif action == "approve":
                        finished = owner._perform(lambda: f.approve_job(ident))
                        message = "approved: validating and delivering" if not finished else "approved"
                    elif action == "rework":
                        finished = owner._perform(lambda: f.rework_job(ident, note))
                        message = "sent back to the Builder"
                    else:
                        finished = owner._perform(lambda: f.resume(ident))
                        message = "resumed"
                except TicketError:
                    raise
                except Exception as e:  # noqa: BLE001  FactoryError and friends carry a plain-words reason
                    raise TicketError(str(e), 409)
                f.log("dashboard: %s %s" % (action, ident))
                self._json(200, {"ok": True, "message": message, "finished": finished})

            def _ticket(self):
                data = self._checked_json()
                feature, repo, verify = clean_ticket(data)
                try:
                    entry, position = owner.f.submit_request(repo, feature, verify or None)
                except Exception as e:  # FactoryError, ConfigError ...: say why, in plain words
                    raise TicketError(str(e), 422)
                owner.f.log("dashboard: ticket %s queued for %s" % (entry["id"], repo))
                self._json(201, {"id": entry["id"], "position": position, "worker": owner.with_worker,
                                 "note": "queued" + ("" if owner.with_worker else "; start a worker to run it: python factory.py worker")})

        self.httpd = ThreadingHTTPServer((host, port), Handler)
        self.httpd.daemon_threads = True

    @property
    def port(self):
        return self.httpd.server_address[1]

    def _perform(self, fn, wait=True):
        """Run something that may take minutes (it continues a job) on its own thread. With `wait`, a failure in the first
        ACTION_WAIT seconds (a refusal, a missing prerequisite) is raised as a TicketError so the page can say why; otherwise
        the work carries on in the background. -> True if it finished (wait) or was started (no wait)."""
        box = {}

        def go():
            try:
                box["result"] = fn()
            except Exception as e:  # noqa: BLE001
                box["error"] = e
                self.f.log("dashboard: background action failed: %s" % e)
        t = threading.Thread(target=go, name="dashboard-action", daemon=True)
        t.start()
        if not wait:
            return True
        t.join(ACTION_WAIT)
        if "error" in box:
            raise TicketError(str(box["error"]), 409)
        return "result" in box

    def _work(self):
        """Run queued tickets for as long as the server lives; an unexpected error is logged and the loop carries on."""
        self.f.recover()
        while not self._stop.is_set():
            try:
                self.f.work_queue(watch=True, poll_seconds=2.0, stop=self._stop)
            except Exception as e:  # noqa: BLE001
                self.f.log("dashboard worker: %s (continuing)" % e)
                self._stop.wait(5)

    def start(self):
        threading.Thread(target=self.httpd.serve_forever, name="dashboard-http", daemon=True).start()
        self.f._heartbeat_start()   # this process stays up: Factory Floor gets a heartbeat every minute, idle or not
        self._reporting = True
        if self.with_worker:
            self._worker = threading.Thread(target=self._work, name="dashboard-worker", daemon=True)
            self._worker.start()

    def stop(self):
        self._stop.set()
        self.httpd.shutdown()
        self.httpd.server_close()
        if getattr(self, "_reporting", False):
            self._reporting = False
            self.f._heartbeat_stop()

    def serve_forever(self):
        self.start()
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            pass
        finally:
            self.stop()
