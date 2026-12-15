"""Client for any OpenAI-compatible server (LM Studio, Ollama, vLLM, a cloud API).

Every answer must be JSON that fits a schema. The server is asked to enforce the
schema while generating, and we validate again here because not every server does.
"""
import json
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
    def __init__(self, cfg):
        self.cfg = cfg

    def _request(self, path, body=None, timeout=30):
        headers = {"Content-Type": "application/json", "User-Agent": "go-docs-agent"}
        if self.cfg.llm_api_key:
            headers["Authorization"] = f"Bearer {self.cfg.llm_api_key}"
        req = urllib.request.Request(self.cfg.llm_base_url + path, json.dumps(body).encode() if body else None, headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            text = e.read().decode(errors="replace")[:600]
            if e.code in (408, 409, 425, 429) or e.code >= 500 or "load" in text.lower():
                raise LLMUnavailable(f"HTTP {e.code} from the LLM server: {text}") from e
            raise LLMMisconfigured(f"HTTP {e.code} from the LLM server: {text}") from e
        except (OSError, json.JSONDecodeError) as e:
            raise LLMUnavailable(f"cannot reach the LLM server: {e}") from e

    def models(self) -> list:
        return [m["id"] for m in self._request("/models").get("data", [])]

    def check_model(self):
        """Some servers silently answer with another model when the name is unknown."""
        names = self.models()
        if self.cfg.llm_strict_model and self.cfg.llm_model not in names:
            raise LLMMisconfigured(f"LLM_MODEL={self.cfg.llm_model} is not on the server. Available: {', '.join(names)}")

    def ask(self, system: str, user: str, schema: dict, name: str, effort: str = "", limit: int = 0):
        """Returns (answer, usage). usage is also attached to LLMBadOutput as .usage.

        limit is the longest sensible answer in tokens. Without it, a model that starts to repeat itself runs for minutes."""
        c = self.cfg
        estimate = (len(system) + len(user)) // 3
        room = min(c.llm_max_output_tokens, c.llm_context_tokens - estimate)
        if room < 2000:
            raise LLMMisconfigured(f"prompt '{name}' needs about {estimate} tokens, which leaves too little of LLM_CONTEXT_TOKENS={c.llm_context_tokens} "
                                   "for the answer. Load the model with a larger context.")
        if limit and effort == "none":  # thinking counts as output, so no limit when it is on
            room = min(room, limit)
        body = {"model": c.llm_model, "temperature": c.llm_temperature, "max_tokens": room,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
                "response_format": {"type": "json_schema", "json_schema": {"name": name, "strict": True, "schema": schema}}}
        if effort:
            body["reasoning_effort"] = effort
        start = time.time()
        r = self._request("/chat/completions", body, timeout=c.llm_timeout_seconds)
        u = r.get("usage") or {}
        usage = {"duration": time.time() - start, "tokens_in": u.get("prompt_tokens", 0), "tokens_out": u.get("completion_tokens", 0),
                 "tokens_reasoning": (u.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0, "served_by": r.get("model", "")}
        usage["cost"] = (usage["tokens_in"] * c.price_input + usage["tokens_out"] * c.price_output) / 1e6
        usage["reference_cost"] = (usage["tokens_in"] * c.reference_input + usage["tokens_out"] * c.reference_output) / 1e6
        choices = r.get("choices") or [{}]
        text = (choices[0].get("message") or {}).get("content") or ""
        usage["finish"] = choices[0].get("finish_reason")
        try:
            if usage["finish"] == "length":
                raise LLMBadOutput(f"the answer was cut off at {usage['tokens_out']} tokens")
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


def _strip_fence(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1].rsplit("```", 1)[0]
    return text
