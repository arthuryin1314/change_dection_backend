import json
from zipfile import ZipFile

import fiona
from reportlab.pdfgen.canvas import Canvas


def test_downloads_keep_valid_files_and_each_failure_in_same_round(tmp_path):
    from tests.benchmark.imagery_browser import verify_downloads

    pdf = Canvas(str(tmp_path / 'good.pdf'))
    pdf.drawString(72, 720, 'Known report')
    pdf.save()
    with ZipFile(tmp_path / 'broken.zip', 'w') as archive:
        archive.writestr('wrong.tif', b'wrong')
    with fiona.open(tmp_path / 'vector.gpkg', 'w', driver='GPKG', crs='EPSG:4326',
                    schema={'geometry': 'Polygon', 'properties': {}}) as vector:
        vector.write({'geometry': {'type': 'Polygon', 'coordinates': [[(0, 0), (1, 0), (0, 1), (0, 0)]]},
                      'properties': {}})

    evidence = verify_downloads(tmp_path, {'good.pdf': 'Known report', 'missing.pdf': 'Other report',
                                          'broken.zip': None, 'vector.gpkg': None})

    assert evidence['good.pdf']['status'] == 'passed'
    assert evidence['missing.pdf']['status'] == 'missing'
    assert evidence['broken.zip']['status'] == 'failed'
    assert evidence['vector.gpkg']['status'] == 'passed'
    assert evidence['vector.gpkg']['features'] == 1


def test_overlap_keeps_each_browser_query_separate_from_http_probes(tmp_path):
    from tests.benchmark.imagery_browser import coactivity

    path = tmp_path / 'server.jsonl'
    task = '/api/change-results/00000000-0000-0000-0000-000000000026'
    reports = 'classification-pdf-close-reopen'
    path.write_text('\n'.join(json.dumps(dict(zip(('requestId', 'business', 'event', 'serverMonotonicNs', 'path'), row)))
                              for row in (
        ('pdf', reports, 'classification_pdf_original_read_started', 10, '/report.pdf'),
        ('hist1', 'history-during-pdf', 'request_received', 12, '/api/change-results/history/unified'),
        ('detail1', 'history-during-pdf', 'request_received', 12, '/api/change-results/history/1'),
        ('probe', 'task-progress-http-probe', 'request_received', 13, task),
        ('task1', 'task-progress-during-pdf', 'request_received', 14, task),
        ('pdf', reports, 'classification_pdf_layout_finished', 18, '/report.pdf'),
        ('detail2', 'history-during-pdf', 'request_received', 19, '/api/change-results/history/1'),
        ('task2', 'task-progress-during-pdf', 'request_received', 22, task),
    )), encoding='utf-8')

    evidence = coactivity(path)['overlap']

    assert [(row['requestId'], row['during_heavy_stage']) for row in evidence['history-during-pdf']] == [
        ('detail1', True), ('detail2', False),
    ]
    assert [(row['requestId'], row['during_heavy_stage']) for row in evidence['history-list-during-pdf']] == [('hist1', True)]
    assert [(row['requestId'], row['during_heavy_stage']) for row in evidence['task-progress-during-pdf']] == [
        ('task1', True), ('task2', False),
    ]


def test_group_requires_a_completed_layout_for_the_expected_result_of_each_account():
    from tests.benchmark.imagery_browser import report_group_evidence

    business = 'classification-pdf-ten'
    expected = {'u001': '/reports/one', 'u002': '/reports/two', 'u003': '/reports/three'}
    rows = []
    for account, path, start, end in [('u001', '/reports/one', 10, 25), ('u002', '/reports/two', 14, 28),
                                      ('u003', '/reports/wrong', 15, 23)]:
        common = {'account': account, 'path': path, 'business': business, 'requestId': f'request-{account}'}
        rows.append(common | {'event': 'classification_pdf_original_read_started', 'serverMonotonicNs': start})
        rows.append(common | {'event': 'classification_pdf_layout_finished', 'serverMonotonicNs': end, 'succeeded': True})

    group = report_group_evidence(rows, business, expected)

    assert group['max_concurrent_layout_windows'] == 2
    assert group['missing_or_unmatched_accounts'] == ['u003']
    assert set(group['windows']) == {'u001', 'u002'}


def test_async_group_counts_only_new_matching_report_operations():
    from tests.benchmark.imagery_browser import report_group_evidence

    business = 'binary-pdf-ten'
    expected = {
        account: {'source': 'binary_change', 'result_id': str(index), 'unit': 'ha'}
        for index, account in enumerate(('u001', 'u002', 'u003'), 1)
    }
    stages = [('binary_pdf_generation_started', 10), ('binary_pdf_layout_finished', 20)]
    rows = []
    for index, account in enumerate(expected, 1):
        common = {
            'business': business, 'account': account, 'path': '/api/exports/pdf', 'requestId': f'request-{account}',
            'reportId': index, 'reportSource': 'binary_change',
            'reportResultId': 'wrong-result' if index == 3 else str(index), 'reportUnit': 'ha',
        }
        if index != 2:
            rows.append(common | {'event': 'pdf_report_accepted', 'serverMonotonicNs': 5})
        rows.extend(common | {'event': stage, 'serverMonotonicNs': time, 'succeeded': True} for stage, time in stages)

    group = report_group_evidence(rows, business, expected)

    assert group['max_concurrent_layout_windows'] == 1
    assert group['missing_or_unmatched_accounts'] == ['u002', 'u003']
    assert set(group['windows']) == {'u001'}
