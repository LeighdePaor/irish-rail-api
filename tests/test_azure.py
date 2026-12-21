"""Tests for Azure App Service defaults and the asgi.py entrypoint (no network)."""

import importlib
import sys
from pathlib import Path

import httpx

from irish_rail_api.config import AZURE_GTFS_DB_PATH, Settings

ROOT = Path(__file__).resolve().parent.parent


def test_azure_defaults_db_path_and_auto_seed(monkeypatch):
    monkeypatch.delenv("IRISH_RAIL_GTFS_DB_PATH", raising=False)
    monkeypatch.delenv("IRISH_RAIL_GTFS_AUTO_SEED", raising=False)
    monkeypatch.setenv("WEBSITE_SITE_NAME", "irish-rail-api")
    s = Settings.from_env()
    assert s.gtfs_db_path == AZURE_GTFS_DB_PATH == "/home/data/gtfs_irish_rail.sqlite"
    assert s.gtfs_auto_seed is True


def test_explicit_db_path_overrides_azure(monkeypatch):
    monkeypatch.setenv("WEBSITE_SITE_NAME", "irish-rail-api")
    monkeypatch.setenv("IRISH_RAIL_GTFS_DB_PATH", "/tmp/custom.sqlite")
    monkeypatch.setenv("IRISH_RAIL_GTFS_AUTO_SEED", "false")
    s = Settings.from_env()
    assert s.gtfs_db_path == "/tmp/custom.sqlite"
    assert s.gtfs_auto_seed is False


def test_local_defaults(monkeypatch):
    monkeypatch.delenv("WEBSITE_SITE_NAME", raising=False)
    monkeypatch.delenv("IRISH_RAIL_GTFS_DB_PATH", raising=False)
    monkeypatch.delenv("IRISH_RAIL_GTFS_AUTO_SEED", raising=False)
    s = Settings.from_env()
    assert s.gtfs_db_path == "data/gtfs_irish_rail.sqlite"
    assert s.gtfs_auto_seed is False


async def test_asgi_app_imports_and_serves_health(monkeypatch, tmp_path):
    monkeypatch.delenv("WEBSITE_SITE_NAME", raising=False)
    monkeypatch.setenv("IRISH_RAIL_GTFS_DB_PATH", str(tmp_path / "none.sqlite"))
    monkeypatch.delenv("NTA_GTFS_R_API_KEY", raising=False)
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    sys.modules.pop("asgi", None)
    asgi = importlib.import_module("asgi")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=asgi.app), base_url="http://test"
    ) as client:
        r = await client.get("/health")
    assert r.status_code == 200
    assert r.json()["version"] == "0.2.0"
