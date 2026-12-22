"""Checks for Render Blueprint and optional NTA key handling (no network)."""

from pathlib import Path

from irish_rail_api.config import Settings

ROOT = Path(__file__).resolve().parent.parent


def test_empty_nta_key_treated_as_unset(monkeypatch):
    monkeypatch.setenv("NTA_GTFS_R_API_KEY", "   ")
    assert Settings.from_env().nta_gtfs_r_api_key is None
    monkeypatch.setenv("NTA_GTFS_R_API_KEY", "")
    assert Settings.from_env().nta_gtfs_r_api_key is None


def test_render_yaml_free_frankfurt_without_secrets():
    text = (ROOT / "render.yaml").read_text(encoding="utf-8")
    for needle in (
        "type: web",
        "runtime: python",
        "region: frankfurt",
        "plan: free",
        "startCommand: bash startup.sh",
        "healthCheckPath: /health",
        "scripts/refresh_gtfs_static.py",
        'value: "3.13.18"',
    ):
        assert needle in text
    assert "NTA_GTFS_R_API_KEY\n" not in text.split("envVars:")[1]
    assert "sync: false" not in text
