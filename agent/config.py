"""All settings come from environment variables, which Docker loads from local.env."""
import os
import re
from dataclasses import dataclass
from pathlib import Path


class ConfigError(Exception):
    pass


def _bool(v: str) -> bool:
    return v.strip().lower() in ("1", "true", "yes", "on")


ROLES = ("analyst", "writer", "judge")
# Cloud providers that only need a key and a model name in local.env.
CLOUD = {"openai": "https://api.openai.com/v1", "anthropic": "https://api.anthropic.com"}


@dataclass(frozen=True)
class Model:
    """Where one role sends its calls."""
    provider: str               # the name used in local.env: local, openai, anthropic or your own
    base_url: str
    name: str
    api_key: str
    strict: bool                # stop if the server does not list the model
    effort: str                 # thinking: none (or as little as the model allows), low, medium, high, or empty for the server's default
    context_tokens: int
    max_output_tokens: int
    temperature: float          # None: not sent, for models that refuse it
    timeout_seconds: int
    price_input: float          # what the calls really cost, per 1M tokens
    price_output: float


def load_model(get, role) -> Model:
    """A setting of the role wins over the setting of its provider: JUDGE_MODEL, then OPENAI_MODEL.

    LLM_BASE_URL, LLM_MODEL and so on are the older names of the LOCAL_ settings and still work."""
    role = role.upper()
    provider = (get(role + "_LLM") or get("LLM", "local")).lower()
    if not re.fullmatch(r"[a-z][a-z0-9_]*", provider) or provider in ROLES:
        raise ConfigError(f"{role}_LLM or LLM in local.env must be local, openai, anthropic or your own provider name, not '{provider}'")
    local, prefix = provider == "local", provider.upper()

    def pick(key, default="", shared=False):
        return get(f"{role}_{key}") or get(f"{prefix}_{key}") or (get("LLM_" + key) if local or shared else "") or default

    base_url = pick("BASE_URL", CLOUD.get(provider, ""))
    # A key belongs to one server. If the role has its own server, it needs its own key.
    key = get(role + "_API_KEY") if get(role + "_BASE_URL") else pick("API_KEY")
    if missing := [k for k, v in (("BASE_URL", base_url), ("MODEL", pick("MODEL")), ("API_KEY", key or provider not in CLOUD)) if not v]:
        raise ConfigError(f"missing in local.env: {', '.join(prefix + '_' + k for k in missing)}. The {role.lower()} uses the provider '{provider}' (see local.env.example)")
    temperature = pick("TEMPERATURE", "0.1" if local else "none")
    return Model(provider=provider, base_url=base_url.rstrip("/"), name=pick("MODEL"), api_key=key,
                 strict=_bool(pick("STRICT_MODEL", "true" if local else "false")), effort=pick("REASONING_EFFORT").lower(),
                 context_tokens=int(pick("CONTEXT_TOKENS", "32768" if local else "128000")), max_output_tokens=int(pick("MAX_OUTPUT_TOKENS", "12000", shared=True)),
                 temperature=None if temperature.lower() == "none" else float(temperature), timeout_seconds=int(pick("TIMEOUT_SECONDS", "900", shared=True)),
                 price_input=float(pick("PRICE_INPUT", "0")), price_output=float(pick("PRICE_OUTPUT", "0")))


@dataclass(frozen=True)
class Config:
    target_repo: str            # owner/name of YOUR fork
    target_ref: str
    source_repo: str            # the original repo, only ever read
    source_ref: str
    protected_repos: tuple      # repos the agent must never push to
    service_port_env: str
    publish: bool
    github_token: str
    git_author_name: str
    git_author_email: str
    analyst: Model
    writer: Model               # also writes the summary of the changes
    judge: Model
    api_keys: tuple             # every key in local.env, so that none reaches a log
    reference_name: str         # what the same tokens would cost elsewhere
    reference_input: float
    reference_output: float
    max_retries: int
    resume_delay_seconds: int
    data_dir: Path

    @property
    def secrets(self) -> tuple:
        return tuple(s for s in (self.github_token, *self.api_keys) if s)

    @property
    def models(self) -> dict:
        return {r: getattr(self, r) for r in ROLES}

    @property
    def models_text(self) -> str:
        """One name if every role uses the same model."""
        names = {r: m.name for r, m in self.models.items()}
        return self.writer.name if len({(m.base_url, m.name) for m in self.models.values()}) == 1 else ", ".join(f"{r}: {n}" for r, n in names.items())

    @staticmethod
    def url(repo) -> str:
        return repo if "://" in repo or repo.startswith("/") else f"https://github.com/{repo}.git"

    @property
    def clone_url(self) -> str:
        return self.url(self.target_repo)

    @property
    def watches_original(self) -> bool:
        return bool(self.source_repo) and self.source_repo.lower() != self.target_repo.lower()

    @staticmethod
    def load(env=None) -> "Config":
        env = os.environ if env is None else env
        get = lambda k, d="": (env.get(k) or d).strip()
        if not get("TARGET_REPO"):
            raise ConfigError("missing in local.env: TARGET_REPO (see local.env.example)")
        source, target = get("SOURCE_REPO"), get("TARGET_REPO")
        protected = {r.strip().lower() for r in get("PROTECTED_REPOS").split(",") if r.strip()}
        if source and source.lower() != target.lower():
            protected.add(source.lower())
        try:
            cfg = Config(
                target_repo=target, target_ref=get("TARGET_REF", "main"), source_repo=source, source_ref=get("SOURCE_REF", "main"),
                protected_repos=tuple(sorted(protected)),
                service_port_env=get("SERVICE_PORT_ENV", "PORT"), publish=_bool(get("PUBLISH", "false")),
                github_token=get("GITHUB_TOKEN"), git_author_name=get("GIT_AUTHOR_NAME", "go-docs-agent"),
                git_author_email=get("GIT_AUTHOR_EMAIL", "go-docs-agent@users.noreply.github.com"),
                **{r: load_model(get, r) for r in ROLES}, api_keys=tuple(sorted({v.strip() for k, v in env.items() if k.endswith("_API_KEY") and v.strip()})),
                reference_name=get("REFERENCE_PRICE_NAME", "cloud model"), reference_input=float(get("REFERENCE_PRICE_INPUT", "0")),
                reference_output=float(get("REFERENCE_PRICE_OUTPUT", "0")), max_retries=int(get("MAX_RETRIES", "2")),
                resume_delay_seconds=int(get("RESUME_DELAY_SECONDS", "60")), data_dir=Path(get("DATA_DIR", "/data")))
        except ValueError as e:
            raise ConfigError(f"bad number in local.env: {e}") from e
        if cfg.publish and cfg.target_repo.lower() in cfg.protected_repos:
            raise ConfigError(f"refusing to publish: TARGET_REPO {cfg.target_repo} is in PROTECTED_REPOS. Use your fork.")
        return cfg
