import json
from threading import Event
from types import SimpleNamespace

import pymupdf
import pytest

from paperloom.profiles.overview_downloads import OverviewDownloads
from paperloom.profiles.overview_evidence import writing_evidence
from paperloom.profiles.overview_layout import _grid
from paperloom.profiles.overview_review import apply_review, review_overview
from paperloom.runtime.jobs.task_runtime import TaskCancelled, TaskHooks, bind_task_hooks


def test_adaptation_and_control_survive_competing_generator_ablations():
    table = ("Table 3: Spatial Benchmarks.\n|Model|3DSRBench|Average|\n|---|---|---|\n"
             + "".join(f"|Competitor-{i}|55.3|72.3|\n" for i in range(40))
             + "|Method-7B (Ours)|57.5|82.3|\n|Base-7B|49.2|79.2|\n")
    generator = ("Table 6: Synthetic data generation ablation.\n|Model|Relevance|Pairs|\n"
                 "|---|---|---|\n|3B|0.89|17|\n|8B|0.90|14|\n")
    doc = ("[第 6 页]\nAll weights were trained for 2B, while for 7B we used LoRA.\n"
           "[第 7 页]\n" + table + "[第 12 页]\n" + generator)
    text = writing_evidence([{"text": doc, "terms": ["data generation", "ablation"]}], [],
                            {"description": "LoRA 微调 3B/8B"}, text_budget=660)[0]["text"]
    assert len(text) <= 660
    assert all(term in text for term in ("7B we used LoRA", "3DSRBench", "57.5|82.3", "49.2|79.2", "第 7 页"))


def test_baselines_before_divider_and_sparse_gain_after_last_row():
    def cell(x, y, width, value):
        return pymupdf.Rect(x, y, x + width, y + 6), value

    lines = [cell(0, 0, 20, "Model"), cell(70, 0, 60, "Left Right"),
             cell(0, 10, 20, "Baseline")]
    for y, name, first, second in [(20, "Random", "20.00", "30.00"), (30, "Plain", "60.76", "47.50"),
                                   (40, "Ours", "70.00", "71.50")]:
        lines.extend([cell(0, y, 20, name), cell(80, y, 10, first), cell(110, y, 10, second)])
    lines.extend([cell(0, 50, 20, "∆(abs) / ∆(%)"), cell(65, 50, 40, "↑9.24 / 15.21")])
    grid = _grid(lines, [], 28)
    assert grid.startswith("|Model|Left|Right|")
    assert "|Random|20.00|30.00|" in grid and "|Ours|70.00|71.50|" in grid
    assert grid.endswith("∆(abs) / ∆(%) ↑9.24 / 15.21")


def test_recheck_only_conflict_recover_subset_and_both_scores(tmp_path):
    draft = "在 Tiny 上提升 9.24 个百分点。这一结果有助于讨论迁移。[1]\n另一个任务结果 31.0。[1]"
    evidence = [{"number": 1, "arxiv_id": "p", "version": 3, "material": "fulltext"}]
    doc = ("[第 12 页]\nTable 2: Test-Tiny.\n|Model|Tuning|Overall|\n|---|---|---|\n"
           "|Plain|Yes|60.76|\n|Ours|No|70.00|\n∆(abs) / ∆(%) ↑9.24 / 15.21\n"
           "[第 13 页]\nAnother task scored 31.0.")
    calls = []

    def complete(request):
        payload = json.loads(request.user)
        calls.append(payload)
        if len(calls) == 1:
            reply = {"edits": [], "pending": [1], "issues": [{"line": 1, "kind": "评测集"}]}
        else:
            assert list(payload["正文"]) == ["1"] and "Test-Tiny" in payload["原文"]["1.1"]
            reply = {"edits": [{"line": 1, "source": "1.1", "old": "在 Tiny 上提升 9.24 个百分点",
                                "new": "在 Test-Tiny 上，Ours 得分 70.00，较 Plain 的 60.76 提升 9.24 个百分点"}]}
        return SimpleNamespace(text=json.dumps(reply), finish_reason="stop")

    for _ in range(2):
        fixed, report = review_overview(SimpleNamespace(complete=complete), draft, evidence, {("p", 3): doc},
                                        checkpoint_dir=tmp_path)
        assert "Test-Tiny" in fixed and "70.00" in fixed and "60.76" in fixed
        assert report["applied"] == [1] and not report["pending"]
        assert report["batches"][0]["rechecked"] == [1]
    assert len(calls) == 2


def test_reject_unknown_dataset_and_preserve_reason():
    line = "在 Bench 上提升 9.24 个百分点。[1]"
    reply = {"edits": [{"line": 1, "source": "1.1", "old": "Bench 上提升 9.24",
                        "new": "Bench-Other 上提升 9.24"}]}
    fixed, report = apply_review(line, {1: line}, {"1.1": "Bench-Tiny 9.24"}, reply)
    assert fixed == line and report["issues"] == [{"line": 1, "kind": "校验未通过"}]
    cached = {"edits": [], "pending": report["pending"], "issues": report["issues"]}
    assert apply_review(line, {1: line}, {}, cached) == (line, report)


def test_recheck_preserves_named_table_and_training_protocol_in_an_appendix():
    from paperloom.profiles.overview_review import _sources

    targets = {1: "Alpha 在表3报告了训练集，采用全参数训练，没有使用LoRA。[1]"}
    doc = ("Alpha training and setup. " * 30 + "\n[第 15 页]\nTable 3: Dataset counts.\n"
           "Year\nCount\nModel\nYES\nNO\nAlpha\n3M\nYES\nNO\n\n"
           "[第 27 页]\nAll models used full-parameter training without LoRA.")
    evidence = [{"number": 1, "arxiv_id": "p", "version": 3, "material": "fulltext"}]
    proof = _sources(targets, evidence, {("p", 3): doc})
    assert any("Table 3:" in snippet and "3M" in snippet for snippet in proof.values())
    assert any("第 27 页" in snippet and "without LoRA" in snippet for snippet in proof.values())
    assert sum(map(len, proof.values())) <= 6000


@pytest.mark.parametrize("version,complete,hit", [(2, True, True), (1, True, False), (2, False, False)])
def test_cache_requires_exact_revision_and_complete_download(tmp_path, version, complete, hit):
    root = tmp_path / ("a" * 32)
    source = dict(arxiv_id="2301.00001", version=version, material="fulltext")
    old = root / "materials" / "2301.00001v2" / "paper.pdf"
    old.parent.mkdir(parents=True)
    old.write_bytes(b"%PDF-" + b"x" * 11000 + (b"%%EOF" if complete else b""))
    (root / "metadata.json").write_text(json.dumps({"sources": [source]}))
    requests = []
    downloads = OverviewDownloads(tmp_path / "current", SimpleNamespace(download_version=lambda *a: requests.append(a)))
    try:
        pdf = downloads.obtain(dict(source, version=2))
        assert bool(requests) != hit
        if hit:
            assert pdf != old and pdf.read_bytes() == old.read_bytes()
            assert not pdf.samefile(old)
    finally:
        downloads.close()


def test_single_slow_download_does_not_block_next_pdf_or_duplicate_download(tmp_path):
    done = Event()
    calls = []

    def fetch(aid, version, path):
        calls.append(aid)
        if aid == "slow":
            assert done.wait(3)
        else:
            done.set()

    downloads = OverviewDownloads(tmp_path / "new", SimpleNamespace(download_version=fetch))
    slow, fast = (dict(arxiv_id=aid, version=1) for aid in ("slow", "fast"))
    try:
        for item in (slow, slow, fast):
            downloads.prepare(item)
        downloads.obtain(slow)
        downloads.obtain(fast)
        assert sorted(calls) == ["fast", "slow"]
        with bind_task_hooks(TaskHooks(lambda *_: None, lambda *_: None, lambda: True)):
            with pytest.raises(TaskCancelled):
                downloads.obtain(slow)
    finally:
        downloads.close()
