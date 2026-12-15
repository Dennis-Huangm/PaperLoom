"""Retired settings (removed integrations, the job-queue limit, figure DPI) stay readable."""
from dataclasses import asdict

import yaml

from paperloom.config import load_config
from paperloom.profiles.profiles import ProfileManager

RETIRED_CONFIG = {
    "output_dir": "run",
    "zotero": {"enabled": True, "collection_name": "PaperLoom"},
    "obsidian": {"enabled": True, "vault_path": "/vault"},
    "mobile_reports_host": "reports-host",
    "version_tracking": {"max_tracked": 12, "include_zotero": True},
    "version_sync": {"enabled": True, "report": True, "zotero": True, "obsidian": False},
    "jobs": {"max_parallel": 3},
    "pdf": {"max_pages": 40, "figure_dpi": 160},
}


def test_older_config_and_profile_load_without_retired_settings(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(RETIRED_CONFIG), encoding="utf-8")
    config = load_config(path)
    assert config.version_tracking.max_tracked == 12
    assert config.version_sync.enabled and config.version_sync.report
    snapshot = asdict(config)
    assert not {"zotero", "obsidian", "mobile_reports_host", "jobs"} & set(snapshot)
    assert "include_zotero" not in snapshot["version_tracking"]
    assert config.pdf.max_pages == 40 and "figure_dpi" not in snapshot["pdf"]
    assert not {"zotero", "obsidian"} & set(snapshot["version_sync"])

    profiles = ProfileManager(tmp_path)
    profiles.save({"id": "alpha", "name": "Alpha", "version_sync": {"enabled": True, "zotero": True}})
    profiles.activate("alpha")
    assert load_config(path).version_sync.enabled


def test_saved_task_snapshots_with_retired_settings_still_restore(tmp_path):
    from paperloom.runtime.jobs.job_requests import restore_config
    from paperloom.versions.version_batch import VersionSyncBatch

    path = tmp_path / "config.yaml"
    path.write_text("output_dir: run\n", encoding="utf-8")
    snapshot = {**asdict(load_config(path)), **RETIRED_CONFIG,
                "version_tracking": RETIRED_CONFIG["version_tracking"],
                "version_sync": RETIRED_CONFIG["version_sync"]}
    restored = restore_config({"version": 1, "kind": "weekly", "config": snapshot}, tmp_path / "run")
    assert restored.version_tracking.max_tracked == 12 and restored.pdf.max_pages == 40

    service = VersionSyncBatch(load_config(path), tmp_path)
    batch = service._snapshot_config({"config": snapshot})
    assert batch.version_sync.report is True


def test_saving_settings_drops_retired_sections(tmp_path):
    from paperloom.runtime.model_access.settings import save_config_settings

    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(RETIRED_CONFIG), encoding="utf-8")
    save_config_settings(path, {"timezone": "Asia/Shanghai"})
    saved = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert not {"zotero", "obsidian", "mobile_reports_host", "jobs"} & set(saved)
    assert saved["pdf"] == {"max_pages": 40}
    assert saved["version_tracking"] == {"max_tracked": 12}
    assert saved["version_sync"] == {"enabled": True, "report": True}
    assert saved["timezone"] == "Asia/Shanghai"
