"""Static checks for the load-test script and the Prometheus example (Req 24.4, 26.1)."""
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _load():
    spec = importlib.util.spec_from_file_location("load_test", ROOT / "scripts" / "load_test.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_percentile_nearest_rank():
    lt = _load()
    assert lt.percentile(list(range(1, 101)), 95) == 95
    assert lt.percentile([7], 95) == 7
    with pytest.raises(ValueError):
        lt.percentile([], 95)


def test_export_register_is_excluded_and_default_tools_are_read_only():
    lt = _load()
    assert "export_register" in lt.EXCLUDED_TOOLS
    assert "export_register" not in lt.DEFAULT_TOOLS
    assert lt.TARGET_P95_MS == 500.0
    body = json.loads(lt.build_call("get_user_context", 3))
    assert body["method"] == "tools/call" and body["params"]["name"] == "get_user_context"


def test_load_test_requires_token(monkeypatch):
    lt = _load()
    monkeypatch.delenv("MCP_ACCESS_TOKEN", raising=False)
    assert lt.main([]) == 2


def test_prometheus_example_targets_mcp_server_with_bearer():
    yaml = pytest.importorskip("yaml")
    cfg = yaml.safe_load((ROOT / "monitoring" / "prometheus.example.yml").read_text(encoding="utf-8"))
    job = cfg["scrape_configs"][0]
    assert job["static_configs"][0]["targets"] == ["mcp-server:8001"]
    assert job["metrics_path"] == "/metrics"
    assert job["authorization"]["type"] == "Bearer"
    assert "credentials_file" in job["authorization"]
