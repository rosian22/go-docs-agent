"""Client for local servers (LM Studio, Ollama, vLLM), OpenAI and Anthropic.

Local servers and OpenAI speak the same API. Claude has its own, through Anthropic's SDK.

Every answer must be JSON that fits a schema. The server is asked to enforce the
schema while generating, and we validate again here because not every server does.
"""
import json
import re
import time
import urllib.error
import urllib.request

import jsonschema


class LLMUnavailable(Exception):
    """The server is down, busy or has no model loaded. The run can resume later."""


class LLMBadOutput(Exception):
    """The model answered, but not with usable JSON."""


class LLMMisconfigured(Exception):
    """Retrying cannot help: wrong model name, context too small, rejected request."""


class LLM:
    """Every call names its role, and the role decides server, key and model."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.accepted = {}  # (server, model, wanted effort) -> which way to limit thinking it accepts

    def _request(self, m, path, body=None, timeout=30):
        headers = {"Content-Type": "application/json", "User-Agent": "go-docs-agent"}
        if m.api_key:
            headers["Authorization"] = f"Bearer {m.api_key}"
        req = urllib.request.Request(m.base_url + path, json.dumps(body).encode() if body else None, headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            raise _http_error(e.code, e.read().decode(errors="replace")[:600]) from e
        except (OSError, json.JSONDecodeError) as e:
            raise LLMUnavailable(f"cannot reach the LLM server: {e}") from e

    def models(self, role) -> list:
        return [m["id"] for m in self._request(self.cfg.models[role], "/models").get("data", [])]

    def check_model(self, role):
        """Some servers silently answer with another model when the name is unknown."""
        m = self.cfg.models[role]
        if m.strict and m.name not in (names := self.models(role)):
            raise LLMMisconfigured(f"the model {m.name} of the {role} is not on the server '{m.provider}'. Available: {', '.join(names)}")

    def _openai(self, m, system, user, schema, name, effort, room):
        new_names = m.provider == "openai"
        body = {"model": m.name, "max_completion_tokens" if new_names else "max_tokens": room,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
                "response_format": {"type": "json_schema", "json_schema": {"name": re.sub(r"[^\w-]", "_", name)[:64], "strict": True, "schema": _with_types(schema) if new_names else schema}}}
        if m.temperature is not None:
            body["temperature"] = m.temperature
        if effort:
            body["reasoning_effort"] = effort
        r = self._request(m, "/chat/completions", body, timeout=m.timeout_seconds)
        u, choice = r.get("usage") or {}, (r.get("choices") or [{}])[0]
        message = choice.get("message") or {}
        finish = "refusal" if message.get("refusal") else choice.get("finish_reason")
        return message.get("content") or message.get("refusal") or "", {
            "tokens_in": u.get("prompt_tokens", 0), "tokens_out": u.get("completion_tokens", 0), "tokens_reasoning": (u.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0,
            "served_by": r.get("model", "") + (f" by {r['provider']}" if r.get("provider") else ""), "finish": finish, "cost": u.get("cost")}

    def _anthropic(self, m, system, user, schema, name, effort, room):
        import anthropic  # only needed, and only loaded, when a role uses Claude
        output = {"format": {"type": "json_schema", "schema": anthropic.transform_schema(schema)}}  # moves limits that the API does not enforce into the descriptions
        args = {"thinking": {"type": effort}} if effort in ("disabled", "between_tools") else {}
        if effort and not args:
            output["effort"] = effort
        try:
            client = anthropic.Anthropic(api_key=m.api_key, base_url=m.base_url, timeout=m.timeout_seconds)
            with client.messages.stream(model=m.name, max_tokens=room, system=system, messages=[{"role": "user", "content": user}], output_config=output, **args) as stream:
                r = stream.get_final_message()
        except anthropic.APIConnectionError as e:
            raise LLMUnavailable(f"cannot reach the LLM server: {e}") from e
        except anthropic.APIStatusError as e:
            raise _http_error(e.status_code, str(e)) from e
        u = r.usage
        return "".join(b.text for b in r.content if b.type == "text"), {
            "tokens_in": u.input_tokens + (u.cache_creation_input_tokens or 0) + (u.cache_read_input_tokens or 0), "tokens_out": u.output_tokens,
            "tokens_reasoning": u.output_tokens_details.thinking_tokens if u.output_tokens_details else 0,
            "served_by": r.model, "finish": "length" if r.stop_reason in ("max_tokens", "model_context_window_exceeded") else r.stop_reason}

    def ask(self, system: str, user: str, schema: dict, name: str, role: str = "writer", limit: int = 0):
        """Returns (answer, usage). usage is also attached to LLMBadOutput as .usage.

        limit is the longest sensible answer in tokens. Without it, a model that starts to repeat itself runs for minutes."""
        c, m = self.cfg, self.cfg.models[role]
        estimate = (len(system) + len(user)) // 3
        room = min(m.max_output_tokens, m.context_tokens - estimate)
        if room < 2000:
            raise LLMMisconfigured(f"prompt '{name}' needs about {estimate} tokens, which leaves too little of {m.provider.upper()}_CONTEXT_TOKENS={m.context_tokens} "
                                   "for the answer. Load the model with a larger context.")
        claude = m.provider == "anthropic"
        # Not every model can stop thinking. Try the ways to turn it off, then the least thinking, and remember what the model accepts.
        efforts = [m.effort] if m.effort != "none" else ["disabled", "between_tools", "low"] if claude else ["none", "low", ""]
        start = time.time()
        while True:
            at = self.accepted.setdefault((m.base_url, m.name, m.effort), 0)
            off = m.effort == "none" and efforts[at] in ("none", "disabled", "between_tools")
            try:
                text, usage = (self._anthropic if claude else self._openai)(m, system, user, schema, name, efforts[at], min(room, limit) if limit and off else room)  # thinking counts as output
                break
            except LLMMisconfigured as e:
                if "HTTP 400" not in str(e) or not re.search("thinking|reasoning|effort", str(e).lower()) or at + 1 == len(efforts):
                    raise
                self.accepted[(m.base_url, m.name, m.effort)] = at + 1
        usage |= {"duration": time.time() - start, "role": role, "provider": m.provider}
        if usage.get("cost") is None:  # OpenRouter reports what it charged, the others do not
            usage["cost"] = (usage["tokens_in"] * m.price_input + usage["tokens_out"] * m.price_output) / 1e6
        usage["reference_cost"] = (usage["tokens_in"] * c.reference_input + usage["tokens_out"] * c.reference_output) / 1e6
        try:
            if usage["finish"] == "length":
                raise LLMBadOutput(f"the answer was cut off at {usage['tokens_out']} tokens")
            if usage["finish"] in ("refusal", "content_filter"):
                raise LLMBadOutput(f"the model refused to answer: {text[:200]}")
            answer = json.loads(_strip_fence(text))
            jsonschema.validate(answer, schema)
            return answer, usage
        except json.JSONDecodeError as e:
            err = LLMBadOutput(f"not valid JSON: {e}; answer starts with {text[:120]!r}")
        except jsonschema.ValidationError as e:
            err = LLMBadOutput(f"JSON does not fit the schema at {list(e.absolute_path)}: {e.message[:200]}")
        except LLMBadOutput as e:
            err = e
        err.usage, err.text = usage, text
        raise err


def _http_error(code, text):
    """Waiting helps when the server is busy or still loads its model, but not when the account is out of money."""
    message, busy = f"HTTP {code} from the LLM server: {text}", re.search(r"\b(un)?load(ed|ing)?\b|overloaded", text.lower())
    paid = not re.search("insufficient_quota|spend limit|billing|credit balance", text.lower())
    return LLMUnavailable(message) if paid and (code in (200, 408, 409, 425, 429) or code >= 500 or busy) else LLMMisconfigured(message)


def _with_types(schema):
    """OpenAI wants a type next to every enum."""
    if isinstance(schema, list):
        return [_with_types(x) for x in schema]
    if not isinstance(schema, dict):
        return schema
    out = {k: _with_types(v) for k, v in schema.items()}
    if isinstance(schema.get("enum"), list) and "type" not in schema:
        out["type"] = sorted({"null" if v is None else "integer" if isinstance(v, int) else "string" for v in schema["enum"]})
    return out


def _strip_fence(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1].rsplit("```", 1)[0]
    return text
