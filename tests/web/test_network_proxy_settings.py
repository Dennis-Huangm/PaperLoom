import os
from pathlib import Path

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from paperloom.config import load_config
from paperloom.runtime import network_proxy
from paperloom.web import create_app
from tests.web.test_web import _full_settings_form, _write_config

PROXY = "http://127.0.0.1:7890"


@pytest.fixture
def environment(monkeypatch):
    for name in network_proxy.PROXY_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(network_proxy, "_inherited", None)
    return monkeypatch


def test_settings_toggle_routes_new_requests_through_the_proxy(tmp_path: Path, environment) -> None:
    config_path = tmp_path / "config.yaml"
    _write_config(config_path)
    app = create_app(config_path)
    form = _full_settings_form()
    with TestClient(app) as client:
        page = BeautifulSoup(client.get("/settings").text, "html.parser")
        assert not page.select_one('input[name="proxy_enabled"]').has_attr("checked")
        assert page.select_one("#proxy .proxy-route")["data-route"] == "direct"
        assert page.select_one("#proxy .proxy-route").get_text(strip=True) == "直连"

        response = client.post("/settings/config", data={**form, "proxy_enabled": "true", "proxy_url": f" {PROXY}/ "},
                               follow_redirects=False)
        assert response.status_code == 303
        assert load_config(config_path).network.proxy_enabled
        assert load_config(config_path).network.proxy_url == PROXY
        assert os.environ["HTTPS_PROXY"] == os.environ["HTTP_PROXY"] == PROXY

        page = BeautifulSoup(client.get("/settings").text, "html.parser")
        assert page.select_one('input[name="proxy_enabled"]').has_attr("checked")
        assert page.select_one('input[name="proxy_url"]')["value"] == PROXY
        assert page.select_one('input[name="proxy_url"]').has_attr("required")
        assert page.select_one("#proxy")["data-enabled"] == "true"
        assert page.select_one("#proxy .proxy-route")["data-route"] == "proxy"
        assert PROXY in page.select_one("#proxy .proxy-route").get_text()

        saved = client.post("/settings/config", data={**form, "proxy_enabled": "true", "proxy_url": "SOCKS5H://127.0.0.1:7891/"},
                            headers={"Accept": "application/json"})
        assert saved.json()["network"] == {"proxy_enabled": True, "proxy_url": "socks5h://127.0.0.1:7891"}

        response = client.post("/settings/config", data={**form, "proxy_url": PROXY}, follow_redirects=False)
        assert response.status_code == 303
        assert not load_config(config_path).network.proxy_enabled
        assert load_config(config_path).network.proxy_url == PROXY
        assert "HTTPS_PROXY" not in os.environ


def test_saved_proxy_applies_when_the_service_starts(tmp_path: Path, environment) -> None:
    config_path = tmp_path / "config.yaml"
    _write_config(config_path)
    with config_path.open("a", encoding="utf-8") as handle:
        handle.write(f"network:\n  proxy_enabled: true\n  proxy_url: {PROXY}\n")

    create_app(config_path)

    assert os.environ["HTTPS_PROXY"] == PROXY


def test_environment_proxy_is_described_when_the_toggle_is_off(tmp_path: Path, environment) -> None:
    environment.setenv("HTTPS_PROXY", "http://env-proxy:8080")
    config_path = tmp_path / "config.yaml"
    _write_config(config_path)
    with TestClient(create_app(config_path)) as client:
        section = BeautifulSoup(client.get("/settings").text, "html.parser").select_one("#proxy")
    assert section.select_one(".proxy-route")["data-route"] == "environment"
    assert "环境变量" in section.get_text()
    assert "env-proxy" not in str(section)


@pytest.mark.parametrize("fields, message", [
    ({"proxy_enabled": "true", "proxy_url": ""}, "代理地址"),
    ({"proxy_enabled": "true", "proxy_url": "http://user:pw@proxy:1"}, "用户名或密码"),
    ({"proxy_url": "proxy:7890"}, "http://"),
])
def test_invalid_proxy_settings_are_rejected_without_saving(tmp_path: Path, environment, fields, message) -> None:
    config_path = tmp_path / "config.yaml"
    _write_config(config_path)
    original = config_path.read_bytes()
    with TestClient(create_app(config_path)) as client:
        response = client.post("/settings/config", data={**_full_settings_form(), **fields})
    assert response.status_code == 400
    assert message in response.json()["detail"]
    assert "pw@" not in response.json()["detail"]
    assert config_path.read_bytes() == original
    assert "HTTPS_PROXY" not in os.environ
