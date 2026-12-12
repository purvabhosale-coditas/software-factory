"""Runs one agent: a model-driven loop over a plain-text action protocol.

The same protocol works for every model, including ones with no native tool
calling: the model replies with one JSON action per turn, the runner executes it
through the Sandbox and feeds back the result. The run ends when the model calls
`finish` AND every required output file passes its validator (and the optional
post_check), or when the step/validation budget is exhausted.
"""
import json
import os
import re

from .model_adapter import ModelError
from .validators import validate_file

PROTOCOL = """## How you act
You work in a loop. Each turn reply with exactly ONE action: a JSON object in a ```json fenced block.
You then receive the result and act again. Actions (paths are relative to the workspace; prefix `@job/`
for files in the job folder):
- {"action":"list_dir","path":"."}
- {"action":"read_file","path":"src/app.py","start":1,"end":200}
- {"action":"search","pattern":"regex","path":".","glob":"*.py"}
- {"action":"write_file","path":"x","content":"..."}   For long or multi-line files omit "content" and put the text in a
  ```content fenced block immediately after the json block (no escaping needed).
- {"action":"replace_in_file","path":"x","old":"exact existing text","new":"replacement"}
- {"action":"run","command":"..."}
- {"action":"finish","summary":"one short paragraph"}
Never invent file contents, command results or evidence: read, run, then report what actually happened.
Call finish only after every required output file is written. Your output files are checked automatically."""


def parse_action(reply):
    """Extract the action dict (and optional ```content block) from a model reply, or None."""
    candidates = []
    m = re.search(r"```json\s*\n(.*?)\n\s*```", reply, re.S)
    if m:
        candidates.append(m.group(1))
    candidates += _balanced_objects(reply)
    for cand in candidates:
        try:
            data = json.loads(cand.strip())
        except ValueError:
            continue
        if isinstance(data, dict) and isinstance(data.get("action"), str):
            cm = re.search(r"```content[^\n]*\n", reply)
            if cm and "content" not in data:
                body = reply[cm.end():]
                end = body.rfind("```")
                data["content"] = (body[:end] if end != -1 else body).rstrip("\n")
            return data
    return None


def _balanced_objects(text):
    out, depth, start, in_str, esc = [], 0, None, False, False
    for i, ch in enumerate(text):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"' and depth:
            in_str = True
        elif ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}" and depth:
            depth -= 1
            if depth == 0:
                out.append(text[start:i + 1])
    return out


def fit_messages(messages, budget_chars):
    """Drop the oldest action/observation pairs until the conversation fits the model's context."""
    def size(ms):
        return sum(len(m["content"]) for m in ms)
    msgs = list(messages)
    dropped = False
    while size(msgs) > budget_chars and len(msgs) > 4:
        del msgs[2:4]  # oldest assistant/user pair; keeps system, task and strict alternation
        dropped = True
    if dropped:
        msgs[1] = {"role": "user", "content": msgs[1]["content"] + "\n\n[Earlier steps were omitted to fit the "
                                              "context window. Re-read files you need; your earlier writes are on disk.]"}
    if size(msgs) > budget_chars:  # still too big: trim the longest message (on a copy)
        i = max(range(1, len(msgs)), key=lambda k: len(msgs[k]["content"]))
        msgs[i] = dict(msgs[i], content=msgs[i]["content"][:max(500, budget_chars // 3)] + "\n...[truncated]")
    return msgs


class AgentResult:
    def __init__(self, ok, summary="", error="", steps=0, cancelled=False):
        self.ok, self.summary, self.error, self.steps, self.cancelled = ok, summary, error, steps, cancelled


def run_agent(role, adapter, sandbox, system_prompt, task, outputs, max_steps=40, post_check=None,
              log_path=None, max_validation_rounds=3, max_strikes=5, on_usage=None, should_stop=None):
    """outputs: [(path_relative_to_job_dir, validator_kind)]. on_usage(usage_dict) is called after every model reply.
    should_stop() is asked before every model call; when it returns True the run ends at once with `cancelled` set."""
    perms = ["Job files you may write: %s" % (", ".join("@job/" + p for p in sandbox.policy.get("job_write", [])) or "none"),
             "Workspace writes: %s" % {"none": "not allowed", "any": "allowed (not .git, not protected test files)",
                                       "tests": "test files only"}[sandbox.policy.get("ws_write", "none")],
             "Running commands: %s" % ("allowed" if sandbox.policy.get("can_run") else "not allowed")]
    system = "ROLE: %s\n\n%s\n\n%s\n\n## Your permissions\n- %s" % (role, system_prompt, PROTOCOL, "\n- ".join(perms))
    messages = [{"role": "system", "content": system}, {"role": "user", "content": task}]
    if log_path:
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
    log = open(log_path, "a", encoding="utf-8") if log_path else None
    strikes = validation_rounds = 0

    def note(text):
        if log:
            log.write(text + "\n")
            log.flush()

    try:
        for step in range(1, max_steps + 1):
            if should_stop and should_stop():
                note("[step %d] stopped: the job was cancelled" % step)
                return AgentResult(False, error="job cancelled", steps=step - 1, cancelled=True)
            try:
                if on_usage and hasattr(adapter, "chat_ex"):
                    reply, used = adapter.chat_ex(fit_messages(messages, adapter.input_budget_chars()))
                    on_usage(used)
                else:
                    reply = adapter.chat(fit_messages(messages, adapter.input_budget_chars()))
            except ModelError as e:
                note("[model error] %s" % e)
                return AgentResult(False, error="model error: %s" % e, steps=step)
            messages.append({"role": "assistant", "content": reply})
            action = parse_action(reply)
            if action is None:
                strikes += 1
                note("[step %d] unparseable reply: %s" % (step, reply[:200].replace("\n", " ")))
                if strikes >= max_strikes:
                    return AgentResult(False, error="model produced %d unparseable replies in a row" % strikes, steps=step)
                messages.append({"role": "user", "content": "Your reply had no valid action. Reply with ONE JSON "
                                 "action in a ```json block, exactly as described in the protocol."})
                continue
            if action["action"] == "finish":
                errors = []
                for rel, kind in outputs:
                    errors += ["%s: %s" % ("@job/" + rel, e) for e in validate_file(os.path.join(sandbox.job_dir, rel), kind)]
                if not errors and post_check:
                    errors = post_check()
                if not errors:
                    note("[step %d] finished: %s" % (step, str(action.get("summary", ""))[:300]))
                    return AgentResult(True, summary=str(action.get("summary", "")), steps=step)
                validation_rounds += 1
                note("[step %d] output rejected: %s" % (step, "; ".join(errors)))
                if validation_rounds >= max_validation_rounds:
                    return AgentResult(False, error="output rejected %d times: %s" % (validation_rounds, "; ".join(errors)), steps=step)
                messages.append({"role": "user", "content": "Cannot finish yet. Fix these problems, then finish again:\n- " + "\n- ".join(errors)})
                continue
            strikes = 0
            observation = sandbox.execute(action)
            note("[step %d] %s %s\n    -> %s" % (step, action["action"], json.dumps({k: v for k, v in action.items() if k not in ("action", "content", "old", "new")})[:200],
                                                observation[:300].replace("\n", "\n       ")))
            messages.append({"role": "user", "content": "Result of %s:\n%s" % (action["action"], observation)})
        return AgentResult(False, error="step budget (%d) exhausted before finishing" % max_steps, steps=max_steps)
    finally:
        if log:
            log.close()
