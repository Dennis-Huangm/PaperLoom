import threading
import time
from pathlib import Path

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from paperloom.config import AppConfig, load_config
from paperloom.runtime import process_settings
from paperloom.runtime.jobs.manager import LOW_MEMORY_PARALLEL
from paperloom.web import create_app
from tests.web.test_web import _full_settings_form, _write_config


@pytest.fixture
def unforced(monkeypatch):
    monkeypatch.delenv("PAPERLOOM_LOW_MEMORY", raising=False)
    process_settings.apply(AppConfig())
    yield monkeypatch
    process_settings.apply(AppConfig())


def _switch(client):
    return BeautifulSoup(client.get("/settings").text, "html.parser").select_one('input[name="low_memory"]')


def test_the_switch_turns_low_memory_mode_on_and_off_without_a_restart(tmp_path: Path, unforced) -> None:
    config_path = tmp_path / "config.yaml"
    _write_config(config_path)
    form = _full_settings_form()
    release = threading.Event()
    started: list[str] = []

    def work(name):
        def run():
            started.append(name)
            release.wait(5)
        return run

    with TestClient(create_app(config_path)) as client:
        jobs = client.app.state.jobs
        switch = _switch(client)
        assert not switch.has_attr("checked") and not switch.has_attr("disabled")
        assert jobs.limit is None

        response = client.post("/settings/config", data={**form, "low_memory": "true"}, follow_redirects=False)
        assert response.status_code == 303
        assert load_config(config_path).low_memory and process_settings.low_memory_mode()
        assert jobs.limit == LOW_MEMORY_PARALLEL
        assert _switch(client).has_attr("checked")
        try:
            submitted = [jobs.submit("report", str(i), work(str(i))) for i in range(LOW_MEMORY_PARALLEL + 1)]
            deadline = time.monotonic() + 5
            while len(started) < LOW_MEMORY_PARALLEL and time.monotonic() < deadline:
                time.sleep(.01)
            time.sleep(.05)
            assert len(started) == LOW_MEMORY_PARALLEL
            assert jobs.get(submitted[-1].id).status == "queued"

            # Turning the mode off starts the queued task at once.
            client.post("/settings/config", data=form, follow_redirects=False)
            assert not load_config(config_path).low_memory and not process_settings.low_memory_mode()
            assert jobs.limit is None
            deadline = time.monotonic() + 5
            while len(started) < LOW_MEMORY_PARALLEL + 1 and time.monotonic() < deadline:
                time.sleep(.01)
            assert len(started) == LOW_MEMORY_PARALLEL + 1
        finally:
            release.set()


def test_a_deployment_that_forces_low_memory_mode_locks_the_switch(tmp_path: Path, unforced) -> None:
    unforced.setenv("PAPERLOOM_LOW_MEMORY", "1")
    config_path = tmp_path / "config.yaml"
    _write_config(config_path)
    form = _full_settings_form()
    with TestClient(create_app(config_path)) as client:
        page = BeautifulSoup(client.get("/settings").text, "html.parser")
        switch = page.select_one('input[name="low_memory"]')
        assert switch.has_attr("checked") and switch.has_attr("disabled")
        assert "由服务器配置开启" in page.select_one("#low-memory").get_text()
        assert client.app.state.jobs.limit == LOW_MEMORY_PARALLEL

        # A disabled switch is not submitted; saving still leaves the mode on.
        client.post("/settings/config", data=form, follow_redirects=False)
        assert process_settings.low_memory_mode() and client.app.state.jobs.limit == LOW_MEMORY_PARALLEL

        # The saved choice is kept for when the deployment stops forcing the mode.
        client.post("/settings/config", data={**form, "low_memory": "true"}, follow_redirects=False)
        assert load_config(config_path).low_memory
        page = BeautifulSoup(client.get("/settings").text, "html.parser")
        assert page.select_one('input[type="hidden"][name="low_memory"]') is not None


def test_only_a_true_setting_turns_the_mode_on(tmp_path: Path, unforced) -> None:
    config_path = tmp_path / "config.yaml"
    config_path.write_text("low_memory: 'yes'\n", encoding="utf-8")
    assert load_config(config_path).low_memory is False
    config_path.write_text("low_memory: true\n", encoding="utf-8")
    assert load_config(config_path).low_memory is True
