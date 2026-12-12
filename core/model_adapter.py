"""Model Adapter: one interface (`chat(messages) -> str`) over any model backend.

Providers
- openai_compatible: POST {endpoint}/chat/completions. vLLM, Ollama, llama.cpp,
  TGI, LM Studio and most hosted open-model gateways speak this protocol.
- command: run any executable. It receives {"messages": [...], "max_tokens": N,
  "temperature": T} as JSON on stdin and prints the reply text on stdout. This is
  the integration point for any inference interface not covered above.

Models are only ever referred to by alias; names, endpoints and keys come from
config/models.yaml and environment variables. Agents never see them.
"""
import json
import os
import random
import re
import shlex
import subprocess
import time
import urllib.error
import urllib.request


class ConfigError(Exception):
    pass


class ModelError(Exception):
    def __init__(self, message, retryable=False, retry_after=None):
        super().__init__(message)
        self.retryable = retryable
        self.retry_after = retry_after


_ENV = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^{}]*))?\}")
_THINK = re.compile(r"<think>.*?</think>", re.S | re.I)


def expand_env(value):
    if isinstance(value, str):
        for _ in range(5):  # innermost first, so ${A:-${B}} resolves
            new = _ENV.sub(lambda m: os.environ.get(m.group(1)) or (m.group(2) or ""), value)
            if new == value:
                break
            value = new
        return value
    if isinstance(value, dict):
        return {k: expand_env(v) for k, v in value.items()}
    if isinstance(value, list):
        return [expand_env(v) for v in value]
    return value


class ModelAdapter:
    def __init__(self, alias, cfg):
        self.alias = alias
        self.provider = cfg.get("provider") or "openai_compatible"
        self.endpoint = (cfg.get("endpoint") or "").rstrip("/")
        self.model = cfg.get("model") or ""
        key_env = cfg.get("api_key_env")
        self.api_key = os.environ.get(key_env, "") if key_env else ""
        self.command = cfg.get("command") or ""
        self.context_window = int(cfg.get("context_window") or 8192)
        self.max_output_tokens = int(cfg.get("max_output_tokens") or 2048)
        self.temperature = float(cfg.get("temperature") if cfg.get("temperature") is not None else 0.2)
        self.timeout = float(cfg.get("timeout_seconds") or 120)
        self.retries = int(cfg.get("retries") if cfg.get("retries") is not None else 3)
        self.backoff = float(cfg.get("retry_backoff_seconds") or 2)
        self.extra_body = cfg.get("extra_body") or {}
        self._validate()

    def _validate(self):
        if self.provider == "openai_compatible":
            if not self.endpoint or not self.model:
                raise ConfigError(
                    "model '%s': endpoint and model must be set (see config/models.yaml and the "
                    "FACTORY_* environment variables)" % self.alias)
        elif self.provider == "command":
            if not self.command:
                raise ConfigError("model '%s': provider 'command' needs a 'command'" % self.alias)
        else:
            raise ConfigError("model '%s': unknown provider '%s'" % (self.alias, self.provider))

    def input_budget_chars(self):
        """Rough prompt budget (about 3.2 characters per token, conservative)."""
        return max(3000, int((self.context_window - self.max_output_tokens - 256) * 3.2))

    def _redact(self, text):
        return text.replace(self.api_key, "***") if self.api_key else text

    def chat(self, messages):
        return self.chat_ex(messages)[0]

    def chat_ex(self, messages):
        """-> (reply text, usage). usage = {prompt_tokens, completion_tokens, estimated}: the backend's own figures when it
        reports them, else an estimate from text length, flagged `estimated`. Failed attempts are not counted."""
        attempt = 0
        while True:
            try:
                return self._once(messages)
            except ModelError as e:
                if not e.retryable or attempt >= self.retries:
                    raise
                delay = e.retry_after if e.retry_after is not None else self.backoff * (2 ** attempt)
                time.sleep(min(60.0, delay) + random.random() * 0.25)
                attempt += 1

    def _once(self, messages):
        text, reported = self._http(messages) if self.provider == "openai_compatible" else (self._command(messages), None)
        text = _THINK.sub("", text).strip()
        if not text:
            raise ModelError("model returned an empty response", retryable=True)
        if reported:
            usage = {"prompt_tokens": reported[0], "completion_tokens": reported[1], "estimated": False}
            if len(reported) > 2 and reported[2] > 0:  # prompt tokens the backend served from its cache (only when it says so)
                usage["cache_read_tokens"] = reported[2]
        else:
            usage = {"prompt_tokens": (sum(len(m.get("content") or "") for m in messages) + 3) // 4,
                     "completion_tokens": (len(text) + 3) // 4, "estimated": True}
        return text, usage

    def _http(self, messages):
        body = {"model": self.model, "messages": messages,
                "temperature": self.temperature, "max_tokens": self.max_output_tokens}
        body.update(self.extra_body)
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = "Bearer " + self.api_key
        req = urllib.request.Request(self.endpoint + "/chat/completions",
                                     data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            detail = self._redact(e.read().decode("utf-8", "replace")[:300])
            retry_after = None
            try:
                retry_after = float(e.headers.get("Retry-After"))
            except (TypeError, ValueError):
                pass
            retryable = e.code in (408, 409, 425, 429) or e.code >= 500
            raise ModelError("HTTP %s from model '%s': %s" % (e.code, self.alias, detail), retryable, retry_after)
        except OSError as e:  # URLError, timeouts, connection resets
            raise ModelError("cannot reach model '%s': %s" % (self.alias, self._redact(str(e))), retryable=True)
        try:
            data = json.loads(raw)
            content = data["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError):
            raise ModelError("malformed response from model '%s'" % self.alias, retryable=True)
        if not isinstance(content, str):
            raise ModelError("model '%s' returned non-text content" % self.alias, retryable=True)
        reported = None
        u = data.get("usage") if isinstance(data, dict) else None
        if isinstance(u, dict) and isinstance(u.get("prompt_tokens"), int) and isinstance(u.get("completion_tokens"), int):
            reported = (u["prompt_tokens"], u["completion_tokens"])
            cached = _cached_tokens(u)
            if cached:
                reported += (cached,)
        return content, reported

    def _command(self, messages):
        payload = json.dumps({"messages": messages, "max_tokens": self.max_output_tokens,
                              "temperature": self.temperature})
        try:
            argv = shlex.split(self.command, posix=(os.name != "nt"))
            argv = [a[1:-1] if len(a) > 1 and a[0] == a[-1] == '"' else a for a in argv]  # non-posix split keeps quotes
            proc = subprocess.run(argv, input=payload,
                                  capture_output=True, text=True, timeout=self.timeout, errors="replace")
        except (OSError, subprocess.TimeoutExpired) as e:
            raise ModelError("model command failed: %s" % e, retryable=True)
        if proc.returncode != 0:
            raise ModelError("model command exited %s: %s" % (proc.returncode, proc.stderr[:300]), retryable=True)
        return proc.stdout


def _cached_tokens(u):
    """Prompt tokens served from the backend's cache, from whichever field the backend uses (0 if it reports none)."""
    details = u.get("prompt_tokens_details")
    candidates = [u.get("cache_read_input_tokens"), u.get("prompt_cache_hit_tokens"),
                  details.get("cached_tokens") if isinstance(details, dict) else None]
    return max([c for c in candidates if isinstance(c, int) and not isinstance(c, bool)] or [0])


class ModelRegistry:
    """Maps agent roles to model aliases and builds adapters lazily."""

    def __init__(self, cfg):
        self.cfg = expand_env(cfg or {})
        self._cache = {}

    def alias_for(self, role):
        entry = (self.cfg.get("agents") or {}).get(role)
        alias = entry.get("model") if isinstance(entry, dict) else entry
        if not alias:
            raise ConfigError("no model assigned to agent role '%s' in config/models.yaml" % role)
        return alias

    def adapter(self, role):
        alias = self.alias_for(role)
        if alias not in self._cache:
            conf = (self.cfg.get("models") or {}).get(alias)
            if not conf:
                raise ConfigError("agent '%s' uses model alias '%s' which is not defined under models:" % (role, alias))
            self._cache[alias] = ModelAdapter(alias, conf)
        return self._cache[alias]

    def describe(self, role):
        """Safe-to-display summary (no endpoint, no key)."""
        try:
            alias = self.alias_for(role)
        except ConfigError:
            return {"alias": None, "model": None}
        conf = (self.cfg.get("models") or {}).get(alias) or {}
        return {"alias": alias, "model": conf.get("model") or conf.get("command") or None}

    def model_id(self, alias):
        """The model name behind an alias, as configured (what Factory Floor shows). Falls back to the alias."""
        conf = (self.cfg.get("models") or {}).get(alias) or {}
        return str(conf.get("model") or conf.get("command") or alias or "unknown")

    def prices(self):
        """{alias: (USD per million input tokens, USD per million output tokens)}; None for a model with no price set."""
        out = {}
        for alias, conf in (self.cfg.get("models") or {}).items():
            try:
                i, o = conf.get("price_input_per_million"), conf.get("price_output_per_million")
                out[alias] = (float(i), float(o)) if i not in (None, "") and o not in (None, "") else None
            except (TypeError, ValueError, AttributeError):
                out[alias] = None
        return out

    def check(self, roles):
        """Raise ConfigError early if any listed role can't be served."""
        for role in roles:
            self.adapter(role)
