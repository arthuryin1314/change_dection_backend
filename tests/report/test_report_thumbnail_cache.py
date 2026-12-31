from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from threading import Barrier, Event

import numpy as np
import pytest
import rasterio
from rasterio.transform import from_origin

from models.images import Image
from services.image.report_sources import (
    original_thumbnail_version_keys, prepare_original_thumbnail, read_original_thumbnail, report_original,
)
from utils.report import thumbnail_cache


def test_same_owner_and_version_build_once_and_repairs_a_damaged_thumbnail(tmp_path):
    cache = thumbnail_cache.ThumbnailCache(tmp_path, user_id=7)
    other_account = thumbnail_cache.ThumbnailCache(tmp_path, user_id=8)
    callers = Barrier(6, timeout=5)
    release = Event()
    started = Event()
    calls = []

    def build():
        calls.append("built")
        started.set()
        assert release.wait(5)
        return b"one verified thumbnail"

    def read():
        callers.wait()
        return cache.render("original", 15, "a" * 64, build)

    with ThreadPoolExecutor(max_workers=6) as pool:
        pending = [pool.submit(read) for _ in range(6)]
        assert started.wait(5)
        release.set()
        assert [future.result(timeout=5) for future in pending] == [b"one verified thumbnail"] * 6
    assert calls == ["built"]

    assert other_account.render("original", 15, "a" * 64, build) == b"one verified thumbnail"
    path = thumbnail_cache.cache_scope(tmp_path, 7, "original", 15) / ("a" * 64 + ".thumbnail")
    path.write_bytes(b"damaged")
    assert cache.prepare("original", 15, "a" * 64, build)
    assert calls == ["built"] * 3


def test_cleanup_waits_for_active_shared_thumbnail_and_skips_preparing_a_removed_owner(tmp_path):
    cache = thumbnail_cache.ThumbnailCache(tmp_path, user_id=7)
    scope = thumbnail_cache.cache_scope(tmp_path, 7, "classification", "abc")
    started = Event()
    release = Event()

    def build():
        started.set()
        assert release.wait(5)
        return b"classified"

    with ThreadPoolExecutor(max_workers=1) as pool:
        preparing = pool.submit(cache.prepare, "classification", "abc", "b" * 64, build)
        assert started.wait(5)
        with thumbnail_cache.thumbnail_cleanup_lock(scope) as available:
            assert not available
        release.set()
        assert preparing.result(timeout=5)

    with thumbnail_cache.thumbnail_cleanup_lock(scope) as available:
        assert available
        assert not cache.prepare("classification", "abc", "b" * 64, build)


def test_colour_original_shares_between_report_types_and_grayscale_stays_binary(tmp_path):
    cache = thumbnail_cache.ThumbnailCache(tmp_path / "cache", user_id=7)
    for image_id, bands in ((15, 3), (16, 1)):
        path = tmp_path / f"{image_id}.tif"
        with rasterio.open(path, "w", driver="GTiff", width=4, height=4, count=bands,
                           dtype="uint8", transform=from_origin(0, 4, 1, 1)) as dataset:
            dataset.write(np.arange(bands * 16, dtype="uint8").reshape(bands, 4, 4))
        digest = sha256(path.read_bytes()).hexdigest()
        image = Image(id=image_id, user_id=7, img_path=str(path), content_sha256=digest)
        prepared_key = prepare_original_thumbnail(image, cache)
        assert prepared_key in original_thumbnail_version_keys(digest, None)
        source = report_original(image, str(path), digest, None, image_id=image_id)
        binary = read_original_thumbnail(source, None, allow_grayscale=True, thumbnail_cache=cache)
        scope = thumbnail_cache.cache_scope(cache.root, 7, "original", image_id)
        entries = {item.name: item.stat().st_mtime_ns for item in scope.iterdir()}
        assert list(entries) == [f"{prepared_key}.thumbnail"]
        if bands == 3:
            classification = read_original_thumbnail(source, None, thumbnail_cache=cache)
            assert classification == binary
        else:
            with pytest.raises(ValueError, match="少于三个波段"):
                read_original_thumbnail(source, None, thumbnail_cache=cache)
        assert {item.name: item.stat().st_mtime_ns for item in scope.iterdir()} == entries
