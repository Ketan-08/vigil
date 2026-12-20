"""Runtime configuration.

Two layers:
  * Settings  - secrets and knobs, read from environment variables (prefix VIGIL_) or a .env file.
  * ServiceCatalog - which repo, folder, test command and telemetry queries belong to each service,
    read from config/services.yaml. Alerts and tickets are mapped to a service through this catalog.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="VIGIL_", env_file=".env", extra="ignore")

    # --- LLM ---------------------------------------------------------------------------------
    llm_provider: Literal["anthropic", "openai", "mock"] = "anthropic"
    llm_model: str = "claude-sonnet-5-5"
    anthropic_api_key: str | None = None
    openai_api_key: str | None = None
    # Any OpenAI-compatible endpoint works (Ollama, vLLM, Groq, ...).
    openai_base_url: str | None = None
    llm_max_tokens: int = 4096
    # USD per million tokens, only used to report the cost of each run.
    price_input_per_mtok: float = 3.0
    price_output_per_mtok: float = 15.0

    # --- Agent budgets -------------------------------------------------------------------------
    max_investigation_steps: int = 25
    max_fix_steps: int = 30
    max_fix_attempts: int = 2
    min_confidence_to_fix: float = 0.6
    max_tool_output_chars: int = 12_000

    # --- Telemetry -------------------------------------------------------------------------------
    telemetry_mode: Literal["grafana", "fixture"] = "grafana"
    grafana_url: str = "http://localhost:3000"
    grafana_token: str | None = None
    # Alternative to a token for local demos: basic auth, e.g. admin / admin.
    grafana_user: str | None = None
    grafana_password: str | None = None
    loki_datasource_uid: str = "loki"
    prometheus_datasource_uid: str = "prometheus"
    fixture_path: str | None = None

    # --- Code / GitHub -----------------------------------------------------------------------------
    services_file: str = "config/services.yaml"
    github_token: str | None = None
    github_api_url: str = "https://api.github.com"
    # Override the clone URL template, e.g. for a local mirror in tests: "file:///repos/{repo}"
    git_clone_url_template: str = "https://x-access-token:{token}@github.com/{repo}.git"
    pr_draft: bool = True
    git_author_name: str = "Vigil Agent"
    git_author_email: str = "vigil-agent@users.noreply.github.com"
    # dry_run: do everything except push and open the PR; the PR body is written to the job result.
    dry_run: bool = False

    # --- Jira -------------------------------------------------------------------------------------------
    jira_base_url: str | None = None
    jira_email: str | None = None
    jira_api_token: str | None = None
    jira_trigger_label: str = "assigned-to-agent"
    jira_webhook_secret: str | None = None

    # --- Chat -------------------------------------------------------------------------------------------
    slack_bot_token: str | None = None
    slack_signing_secret: str | None = None
    slack_channel: str | None = None
    gchat_webhook_url: str | None = None
    # Audience Google signs Chat app events for (your project number or app URL). Unset = no check.
    gchat_audience: str | None = None

    # --- Webhook security ------------------------------------------------------------------------------
    # Shared token expected as ?token=... on alert webhooks (GoAlert and IRM do not sign requests).
    webhook_token: str | None = None
    # If set, Grafana Alerting webhooks must carry a valid HMAC-SHA256 signature.
    grafana_hmac_secret: str | None = None
    grafana_hmac_header: str = "X-Grafana-Alerting-Signature"

    # --- Runtime ------------------------------------------------------------------------------------------
    data_dir: str = ".vigil"
    worker_threads: int = 2
    log_level: str = "INFO"

    @property
    def db_path(self) -> Path:
        return Path(self.data_dir) / "vigil.db"

    @property
    def workspace_root(self) -> Path:
        return Path(self.data_dir) / "workspaces"


class ServiceTelemetry(BaseModel):
    loki_selector: str
    # Named PromQL queries the agent can ask for, e.g. error_rate, latency_p95.
    metrics: dict[str, str] = Field(default_factory=dict)
    dashboard_uid: str | None = None


class ServiceConfig(BaseModel):
    name: str = ""
    repo: str  # "owner/name"
    path: str = "."  # folder inside the repo that holds this service
    default_branch: str = "main"
    language: str = "python"
    test_command: str = "python -m pytest -q"
    telemetry: ServiceTelemetry
    # Other names alerting tools may use for this service (e.g. the GoAlert service name).
    aliases: list[str] = Field(default_factory=list)
    owners: list[str] = Field(default_factory=list)


class JiraRouting(BaseModel):
    default_service: str | None = None
    component_map: dict[str, str] = Field(default_factory=dict)


class ServiceCatalog(BaseModel):
    services: dict[str, ServiceConfig]
    jira: JiraRouting = Field(default_factory=JiraRouting)

    @classmethod
    def load(cls, path: str | Path) -> ServiceCatalog:
        data = yaml.safe_load(Path(path).read_text())
        catalog = cls.model_validate(data)
        for name, svc in catalog.services.items():
            svc.name = name
        return catalog

    def get(self, name: str | None) -> ServiceConfig | None:
        if not name:
            return None
        return self.services.get(name)

    def for_jira(self, components: list[str], labels: list[str]) -> ServiceConfig | None:
        # A label like "service:shop-service" wins, then a component mapping, then the default.
        for label in labels:
            if label.startswith("service:"):
                svc = self.get(label.split(":", 1)[1])
                if svc:
                    return svc
        for comp in components:
            if comp in self.jira.component_map:
                return self.get(self.jira.component_map[comp])
        return self.get(self.jira.default_service)


@lru_cache
def get_settings() -> Settings:
    return Settings()
