"""Material facts are usable without the web presentation adapter."""
from paperloom.utils import write_json
from tests.versions.test_version_sync import tracked_report


def test_material_snapshot_reads_sync_records_without_web_fields(tmp_path):
    from paperloom.versions.version_catalog import tracking_snapshot
    from paperloom.web.web_catalog import version_tracking_data

    tracked_report(tmp_path)
    write_json(tmp_path / 'version-state-test.json', {'checked_at': '2026-10-01T00:00:00+00:00', 'items': {
        '2501.00001': {'arxiv_id': '2501.00001', 'title': 'Paper', 'latest_version': 3}}})
    folder = tmp_path / 'papers/test/2501.00001'
    # Records written before Zotero was removed may still list its export step.
    write_json(folder / 'sync.json', {'arxiv_id': '2501.00001', 'last_target': 3, 'operations': {
        '3': {'status': 'partial', 'options': {'report': True, 'zotero': True}, 'steps': {
            'download': {'status': 'succeeded'},
            'report': {'status': 'failed', 'error': 'model offline'},
            'zotero': {'status': 'failed', 'error': 'Zotero offline'}}}}})
    item = tracking_snapshot(tmp_path, 'test')['items'][0]
    assert item['report_version'] == 1 and item['latest_version'] == 3
    assert item['sync_status'] == 'partial'
    assert item['sync_report_path'] == folder / 'index.html'
    assert [step['name'] for step in item['sync_steps']] == ['download', 'report']
    assert 'sync_url' not in item and 'label' not in item['sync_steps'][0]

    displayed = version_tracking_data(tmp_path, 'test')['items'][0]
    assert displayed['sync_url'] == '/artifacts/papers/test/2501.00001/index.html'
    assert displayed['sync_status'] == '部分完成，可重试'
    assert [step['label'] for step in displayed['sync_steps']] == ['元数据与 PDF', '阅读报告']
