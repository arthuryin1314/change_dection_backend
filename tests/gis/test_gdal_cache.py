from concurrent.futures import ThreadPoolExecutor
from threading import Event

from rasterio import env
from rasterio.env import get_gdal_config, set_gdal_config

from utils.gis.gdal_cache import bounded_gdal_cache


def test_overlapping_gdal_scopes_keep_limit_until_last_exit(monkeypatch):
    second_entered = Event()
    first_exited = Event()
    caller_cache = 512 * 1024 * 1024
    previous_cache = get_gdal_config("GDAL_CACHEMAX")
    restored_values = []

    def observe_restore(key, value, **kwargs):
        if key == "GDAL_CACHEMAX":
            restored_values.append(value)
        return set_gdal_config(key, value, **kwargs)

    monkeypatch.setattr(env, "set_gdal_config", observe_restore)

    def cache_after_first_exit():
        with bounded_gdal_cache():
            second_entered.set()
            assert first_exited.wait(timeout=5)
            return get_gdal_config("GDAL_CACHEMAX")

    set_gdal_config("GDAL_CACHEMAX", caller_cache)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            try:
                with bounded_gdal_cache():
                    pending = pool.submit(cache_after_first_exit)
                    assert second_entered.wait(timeout=5)
                assert caller_cache not in restored_values
            finally:
                first_exited.set()
            assert pending.result(timeout=5) == 128 * 1024 * 1024
            assert get_gdal_config("GDAL_CACHEMAX") == caller_cache
    finally:
        set_gdal_config("GDAL_CACHEMAX", previous_cache)
