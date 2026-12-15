"""All settings come from environment variables, which Docker loads from local.env."""
import os
from dataclasses import dataclass
from pathlib import Path


class ConfigError(Exception):
    pass


def _bool(v: str) -> bool:
    return v.strip().lower() in ("1", "true", "yes", "on")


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
    llm_base_url: str
    llm_model: str
    llm_api_key: str
    llm_strict_model: bool
    llm_reasoning_effort: str   # for the analyst and the writer
    judge_reasoning_effort: str
    llm_context_tokens: int
    llm_max_output_tokens: int
    llm_temperature: float
    llm_timeout_seconds: int
    price_input: float          # what the calls really cost, per 1M tokens
    price_output: float
    reference_name: str         # what the same tokens would cost elsewhere
    reference_input: float
    reference_output: float
    max_retries: int
    resume_delay_seconds: int
    data_dir: Path

    @property
    def secrets(self) -> tuple:
        return tuple(s for s in (self.github_token, self.llm_api_key) if s)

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
        missing = [k for k in ("TARGET_REPO", "LLM_BASE_URL", "LLM_MODEL") if not get(k)]
        if missing:
            raise ConfigError(f"missing in local.env: {', '.join(missing)} (see local.env.example)")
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
                llm_base_url=get("LLM_BASE_URL").rstrip("/"), llm_model=get("LLM_MODEL"), llm_api_key=get("LLM_API_KEY"),
                llm_strict_model=_bool(get("LLM_STRICT_MODEL", "true")), llm_reasoning_effort=get("LLM_REASONING_EFFORT"), judge_reasoning_effort=get("JUDGE_REASONING_EFFORT"),
                llm_context_tokens=int(get("LLM_CONTEXT_TOKENS", "32768")), llm_max_output_tokens=int(get("LLM_MAX_OUTPUT_TOKENS", "12000")),
                llm_temperature=float(get("LLM_TEMPERATURE", "0.1")), llm_timeout_seconds=int(get("LLM_TIMEOUT_SECONDS", "900")),
                price_input=float(get("LLM_PRICE_INPUT", "0")), price_output=float(get("LLM_PRICE_OUTPUT", "0")),
                reference_name=get("REFERENCE_PRICE_NAME", "cloud model"), reference_input=float(get("REFERENCE_PRICE_INPUT", "0")),
                reference_output=float(get("REFERENCE_PRICE_OUTPUT", "0")), max_retries=int(get("MAX_RETRIES", "2")),
                resume_delay_seconds=int(get("RESUME_DELAY_SECONDS", "60")), data_dir=Path(get("DATA_DIR", "/data")))
        except ValueError as e:
            raise ConfigError(f"bad number in local.env: {e}") from e
        if cfg.publish and cfg.target_repo.lower() in cfg.protected_repos:
            raise ConfigError(f"refusing to publish: TARGET_REPO {cfg.target_repo} is in PROTECTED_REPOS. Use your fork.")
        return cfg
