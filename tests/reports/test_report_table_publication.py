"""Check preservation at the actual report publication boundary."""
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import Mock

import pytest

from paperloom.config import AppConfig
from paperloom.papers.models import Paper, ParsedPaper, VerifiedMetadata
from paperloom.reports.report_builder import PaperReportBuilder
from paperloom.reports.report_publication import GeneratedReport
from paperloom.reports.tables import ReportTables
from paperloom.utils import read_json


@pytest.mark.parametrize('stage', ['normal', 'outline', 'evidence'])
def test_pipeline_publishes_frozen_tables_or_preserves_them_after_failed_review(tmp_path, monkeypatch, stage):
    config = AppConfig(output_dir=str(tmp_path / 'run'), profile_id='alpha')
    config.obsidian.enabled = False
    note = '### Table 1: Scores\n| Model | Score |\n|---|---|\n| A | 91.2 |'
    catalogue = ReportTables.from_notes([note], [{'number':1}])
    draft = '# Paper\n\n## 关键结果\n\n[[表格:table-1]]'
    generated = GeneratedReport(catalogue.render(draft), catalogue, draft)
    clients = SimpleNamespace(
        llm=SimpleNamespace(enabled=True),
        reporter=SimpleNamespace(generate=Mock(return_value=generated)),
        verifier=SimpleNamespace(verify=Mock(return_value=VerifiedMetadata(title='Paper'))),
        arxiv=SimpleNamespace(download_pdf=lambda paper, target: target.write_bytes(b'fixture PDF')),
        parser=SimpleNamespace(parse=lambda *args: ParsedPaper('Sparse source', ['Sparse source'])),
        arxiv_html=SimpleNamespace(fetch=lambda *args: []))
    if stage == 'outline':
        import paperloom.reports.report_publication as module
        finalize = module.finalize_report_structure
        monkeypatch.setattr(module, 'finalize_report_structure',
                            lambda *args: finalize(*args).replace('91.2', '9.12'))
    if stage == 'evidence':
        import paperloom.reports.report_publication as module
        attach = module.attach_citations
        def damage_evidence(*args, **kwargs):
            report, evidence = attach(*args, **kwargs)
            return report.replace('91.2', '9.12'), evidence
        monkeypatch.setattr(module, 'attach_citations', damage_evidence)
    pipeline = PaperReportBuilder(config, tmp_path, clients=clients)
    paper = Paper.from_dict({'arxiv_id':'2502.19453', 'title':'Paper', 'version':1})
    artifact = pipeline.process_paper(paper, pipeline.output_root / '2026-10-02', False)
    assert '91.2' in artifact.report_path.read_text(encoding='utf-8')
    assert '9.12' not in artifact.report_path.read_text(encoding='utf-8')
    assert artifact.report_path.with_suffix('.html').is_file()
    folder = next(Path(config.output_dir).glob('*/reports/*'))
    assert ReportTables.from_dict(read_json(folder / 'tables.json')) == catalogue
    assert (folder / 'report-draft.md').read_text(encoding='utf-8') == draft
    assert not (folder / 'table-preservation.json').exists()
