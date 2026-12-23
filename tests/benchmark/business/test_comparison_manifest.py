import json

import pytest

from tests.benchmark.business.comparison_manifest import load_comparison_manifest


ABC_SHA256 = 'ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad'
A_SHA256 = 'ca978112ca1bbdcafac231b39a23dc4da786eff8147c4e72b9807785afee48bb'
B_SHA256 = '3e23e8160039594a33894f6564e1b1348bbd7a0088d42c4acb73eeaed59c009d'


@pytest.fixture
def whole_run(tmp_path):
    index = tmp_path / 'index.html'
    index.write_bytes(b'abc')
    before = tmp_path / '2024.tif'
    before.write_bytes(b'a')
    after = tmp_path / '2025.tif'
    after.write_bytes(b'b')
    data = {
        'frontendDistIndexSha256': ABC_SHA256,
        'wholeTimeoutMs': 180000,
        'wholeInput': [
            {'path': str(before), 'sha256': A_SHA256, 'bytes': 1},
            {'path': str(after), 'sha256': B_SHA256, 'bytes': 1},
        ],
    }
    return tmp_path / 'manifest.json', index, before, after, data


def test_rejects_a_rebuilt_frontend_before_collecting(tmp_path):
    index = tmp_path / 'dist' / 'index.html'
    index.parent.mkdir()
    index.write_bytes(b'content from a different build')
    manifest = tmp_path / 'manifest.json'
    manifest.write_text(json.dumps({'frontendDistIndexSha256': ABC_SHA256, 'timeoutMs': 90000}), encoding='utf-8')

    with pytest.raises(ValueError, match='frontendDistIndexSha256'):
        load_comparison_manifest(manifest, index, timeout_ms=90000, whole_timeout_ms=180000, whole_images=None)


@pytest.mark.parametrize('given_timeout', [89999, 90000.0])
def test_rejects_an_inconsistent_timeout_for_selected_business(tmp_path, given_timeout):
    index = tmp_path / 'index.html'
    index.write_bytes(b'abc')
    manifest = tmp_path / 'manifest.json'
    manifest.write_text(json.dumps({'frontendDistIndexSha256': ABC_SHA256, 'timeoutMs': given_timeout}), encoding='utf-8')

    with pytest.raises(ValueError, match='timeoutMs'):
        load_comparison_manifest(manifest, index, timeout_ms=90000, whole_timeout_ms=180000, whole_images=None)


def test_rejects_swapped_before_and_after_images(whole_run):
    manifest, index, before, after, data = whole_run
    manifest.write_text(json.dumps(data), encoding='utf-8')

    with pytest.raises(ValueError, match=r'wholeInput\[0\]\.path'):
        load_comparison_manifest(manifest, index, timeout_ms=None, whole_timeout_ms=180000, whole_images=(after, before))


@pytest.mark.parametrize(('changed_content', 'field'), [(b'bb', 'bytes'), (b'c', 'sha256')])
def test_rejects_a_modified_image_even_at_the_expected_path(whole_run, changed_content, field):
    manifest, index, before, after, data = whole_run
    after.write_bytes(changed_content)
    manifest.write_text(json.dumps(data), encoding='utf-8')

    with pytest.raises(ValueError, match=rf'wholeInput\[1\]\.{field}'):
        load_comparison_manifest(manifest, index, timeout_ms=None, whole_timeout_ms=180000, whole_images=(before, after))


def test_binds_the_original_manifest_bytes_including_their_bom(whole_run):
    manifest, index, before, after, data = whole_run
    data['timeoutMs'] = 90000
    manifest.write_text(json.dumps(data, indent=2), encoding='utf-8-sig')

    assert load_comparison_manifest(
        manifest, index, timeout_ms=90000, whole_timeout_ms=180000, whole_images=(before, after),
    ) == manifest.read_bytes()


def test_whole_only_matches_whole_timeout_without_a_non_whole_timeout(whole_run):
    manifest, index, before, after, data = whole_run
    manifest.write_text(json.dumps(data), encoding='utf-8')

    with pytest.raises(ValueError, match='wholeTimeoutMs'):
        load_comparison_manifest(manifest, index, timeout_ms=None, whole_timeout_ms=180001, whole_images=(before, after))
    assert load_comparison_manifest(
        manifest, index, timeout_ms=None, whole_timeout_ms=180000, whole_images=(before, after),
    ) == manifest.read_bytes()
