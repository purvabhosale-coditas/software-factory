"""Token and cost accounting, written by the Orchestrator (never by an agent).

Every model call appends one line to jobs/<id>/usage.jsonl: role, model alias, prompt/completion tokens and whether
the numbers were `estimated`. Tokens are the backend's own `usage` figures when it reports them; otherwise they are
estimated from text length (about 4 characters per token) and flagged, never presented as measured.

Cost is tokens times the price configured for that model alias in config/models.yaml
(`price_input_per_million`, `price_output_per_million`, in USD). A model with no price configured makes the cost
unknown (None): it is never silently counted as free.
"""
import json
import os
import threading

_write_lock = threading.Lock()


def estimate_tokens(chars):
    return max(0, (int(chars) + 3) // 4)


def record(path, **fields):
    """Append one usage record. Safe to call from several threads and several processes (one write per line)."""
    line = json.dumps(fields, sort_keys=True) + "\n"
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with _write_lock:
        with open(path, "a", encoding="utf-8", newline="\n") as f:
            f.write(line)


def read(path):
    out = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if isinstance(rec, dict):
                    out.append(rec)
    except OSError:
        pass
    return out


def summarize(records, prices):
    """prices: {alias: (input_per_million, output_per_million) or None}.
    -> calls, tokens, how many calls were estimated, cost in USD (None when no priced call exists) and whether it is complete."""
    s = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "cache_read_tokens": 0, "estimated_calls": 0, "cost_usd": 0.0,
         "cost_complete": True}
    priced_any = False
    for r in records:
        p, c = int(r.get("prompt_tokens") or 0), int(r.get("completion_tokens") or 0)
        s["calls"] += 1
        s["prompt_tokens"] += p
        s["completion_tokens"] += c
        s["cache_read_tokens"] += int(r.get("cache_read_tokens") or 0)
        s["estimated_calls"] += 1 if r.get("estimated") else 0
        price = prices.get(r.get("alias"))
        if price is None:
            s["cost_complete"] = False
        else:
            priced_any = True
            s["cost_usd"] += p * price[0] / 1e6 + c * price[1] / 1e6
    s["cost_usd"] = round(s["cost_usd"], 4) if priced_any else None
    if not records:
        s["cost_usd"], s["cost_complete"] = 0.0, True
    return s


def merge(a, b):
    """Add two summaries (several jobs). A summary with no calls adds nothing, not even a known cost."""
    if not a["calls"]:
        return dict(b)
    if not b["calls"]:
        return dict(a)
    out = {k: a.get(k, 0) + b.get(k, 0) for k in ("calls", "prompt_tokens", "completion_tokens", "cache_read_tokens", "estimated_calls")}
    out["cost_complete"] = a["cost_complete"] and b["cost_complete"]
    if a["cost_usd"] is None and b["cost_usd"] is None:
        out["cost_usd"] = None
    else:
        out["cost_usd"] = round((a["cost_usd"] or 0.0) + (b["cost_usd"] or 0.0), 4)
    return out


def money(s):
    """Human text for a summary: '$0.84', '$0.84+ (some models unpriced)', or 'unpriced (12,300 tokens)'."""
    tokens = s["prompt_tokens"] + s["completion_tokens"]
    if s["cost_usd"] is None:
        return "unpriced (%s tokens)" % format(tokens, ",")
    text = "$%.2f%s so far" % (s["cost_usd"], "+" if not s["cost_complete"] else "")
    notes = (["some models unpriced"] if not s["cost_complete"] else []) + \
            (["%d of %d calls estimated from text length" % (s["estimated_calls"], s["calls"])] if s["estimated_calls"] else [])
    return text + (" (%s)" % "; ".join(notes) if notes else "")
