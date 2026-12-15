"""Serve a report of an inactive research direction for report-other-direction.cjs; no user data or services."""
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

import uvicorn
import yaml

from paperloom.utils import write_json
from paperloom.web import create_app

fixture_directory = TemporaryDirectory(prefix="paperloom-report-direction-")
root = Path(fixture_directory.name)
config = root / "config.yaml"
config.write_text("output_dir: run\nllm: {model: test-reader}\n", encoding="utf-8")
(root / "profiles").mkdir()
for profile_id in ("alpha", "beta"):
    (root / "profiles" / f"{profile_id}.yaml").write_text(yaml.safe_dump({
        "id": profile_id, "name": profile_id.title(), "description": profile_id,
        "source": {"keywords": [profile_id], "reference_papers": []},
        "discovery": {"interest_description": profile_id, "arxiv_categories": ["cs.AI"]},
        "ranking": {}}), encoding="utf-8")
# The report belongs to beta while alpha is the active direction.
(root / "profiles" / "active.txt").write_text("alpha", encoding="utf-8")
folder = root / "run" / "2026-10-05" / "reports" / "2401.12345v1"
folder.mkdir(parents=True)
write_json(folder / "metadata.json", {"profile_id": "beta", "profile_name": "Beta", "paper": {
    "arxiv_id": "2401.12345", "version": 1, "title": "Beta paper", "authors": [{"name": "A"}],
    "abstract": "x", "categories": ["cs.AI"], "primary_category": "cs.AI", "published": None,
    "updated": None, "abs_url": "", "pdf_url": ""}})
(folder / "report.md").write_text("# Beta paper\n\nReport text.\n", encoding="utf-8")
(folder / "report.html").write_text("<p>Beta paper</p>", encoding="utf-8")
os.environ.setdefault("LLM_API_KEY", "fixture")
uvicorn.run(create_app(config), host="127.0.0.1",
            port=int(os.environ.get("REPORT_DIRECTION_PORT", "8772")), log_level="warning")
