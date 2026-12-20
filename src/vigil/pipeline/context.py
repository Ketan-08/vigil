"""Everything a pipeline needs, bundled so tests and evals can swap any piece (LLM, telemetry, GitHub...)."""

from __future__ import annotations

import re
import shutil
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from vigil.config import ServiceCatalog, ServiceConfig, Settings
from vigil.integrations.github import GitHub
from vigil.integrations.jira_client import Jira
from vigil.integrations.notify import MultiNotifier
from vigil.llm.base import LLMClient
from vigil.store import Store
from vigil.tools.code import Workspace
from vigil.tools.telemetry import TelemetryBackend, build_telemetry


@dataclass
class PipelineContext:
    settings: Settings
    catalog: ServiceCatalog
    store: Store
    llm: LLMClient
    notifier: MultiNotifier
    github: GitHub | None = None
    jira: Jira | None = None
    telemetry_factory: Callable[[ServiceConfig], TelemetryBackend] | None = None
    workspace_factory: Callable[[ServiceConfig, int, bool], Workspace] | None = None
    extra: dict = field(default_factory=dict)

    def telemetry(self, service: ServiceConfig) -> TelemetryBackend:
        if self.telemetry_factory:
            return self.telemetry_factory(service)
        return build_telemetry(service, self.settings)

    def workspace(self, service: ServiceConfig, job_id: int, reuse: bool = False) -> Workspace:
        if self.workspace_factory:
            return self.workspace_factory(service, job_id, reuse)
        dest = self.settings.workspace_root / f"job-{job_id}"
        if reuse and (dest / ".git").exists():
            return Workspace(dest, service)
        url = self.settings.git_clone_url_template.format(token=self.settings.github_token or "", repo=service.repo)
        return Workspace.clone(url, dest, service.default_branch, service,
                               self.settings.git_author_name, self.settings.git_author_email)

    def cleanup_workspace(self, job_id: int) -> None:
        dest = self.settings.workspace_root / f"job-{job_id}"
        shutil.rmtree(dest, ignore_errors=True)


def slugify(text: str, limit: int = 40) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:limit].rstrip("-") or "change"


def short_cost(usage, settings: Settings) -> str:
    return (f"{usage.llm_calls} LLM calls, {usage.tool_calls} tool calls, "
            f"{usage.input_tokens + usage.output_tokens:,} tokens "
            f"(~${usage.cost_usd(settings.price_input_per_mtok, settings.price_output_per_mtok)})")


def publish_branch(ctx: PipelineContext, ws: Workspace, branch: str, message: str) -> None:
    ws.git("checkout", "-q", "-b", branch)
    ws.git("add", "-A")
    ws.git("commit", "-q", "-m", message)
    if not ctx.settings.dry_run:
        ws.git("push", "-q", "origin", branch)


def keep_tail(text: str, lines: int = 40) -> str:
    return "\n".join(text.strip().splitlines()[-lines:])


def ensure_path(p: str | Path) -> Path:
    path = Path(p)
    path.parent.mkdir(parents=True, exist_ok=True)
    return path
