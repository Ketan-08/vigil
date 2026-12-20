from __future__ import annotations

from pathlib import Path

import pytest

from vigil.config import ServiceCatalog, Settings
from vigil.evals import build_remote
from vigil.integrations.notify import LogNotifier, MultiNotifier
from vigil.pipeline.context import PipelineContext
from vigil.store import Store
from vigil.tools.telemetry import FixtureTelemetry

ROOT = Path(__file__).resolve().parents[1]
SCENARIOS = ROOT / "evals" / "scenarios"
SERVICE_SRC = ROOT / "demo" / "shop-service"


@pytest.fixture
def catalog() -> ServiceCatalog:
    return ServiceCatalog.load(ROOT / "config" / "services.yaml")


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(_env_file=None, llm_provider="mock", data_dir=str(tmp_path / "data"), dry_run=True,
                    max_fix_attempts=2, webhook_token="secret-token")


def make_remote(tmp_path: Path, scenario: str | None) -> Path:
    if scenario is None:
        return build_remote(SERVICE_SRC, "demo/shop-service", tmp_path / "remote", None, None,
                            "2026-12-01T10:00:00+00:00", None)
    d = SCENARIOS / scenario
    return build_remote(SERVICE_SRC, "demo/shop-service", tmp_path / "remote", d / "bug.patch",
                        (d / "commit_message.txt").read_text().strip(), "2026-12-18T09:40:00+00:00",
                        "2026-12-18T09:44:00+00:00")


@pytest.fixture
def make_ctx(tmp_path, settings, catalog):
    def factory(llm, scenario: str | None = None, fixture: str | None = None) -> PipelineContext:
        (tmp_path / "remote").mkdir(exist_ok=True)
        remote = make_remote(tmp_path, scenario)
        s = settings.model_copy(update={"git_clone_url_template": f"file://{remote}"})
        telemetry_path = SCENARIOS / (fixture or scenario or "") / "telemetry.json"
        return PipelineContext(
            settings=s, catalog=catalog, store=Store(":memory:"), llm=llm,
            notifier=MultiNotifier([LogNotifier()]),
            telemetry_factory=(lambda svc: FixtureTelemetry(svc, str(telemetry_path)))
            if telemetry_path.exists() else None,
        )
    return factory
