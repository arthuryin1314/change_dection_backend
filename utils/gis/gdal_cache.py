from collections.abc import Iterator
from contextlib import contextmanager
from threading import Lock

import rasterio
from rasterio.env import get_gdal_config, set_gdal_config


GDAL_CACHE_BYTES = 128 * 1024 * 1024
_cache_lock = Lock()
_active_scopes = 0
_previous_cache: int


@contextmanager
def bounded_gdal_cache() -> Iterator[None]:
    """Share the GDAL block cache limit until the last raster operation exits."""
    global _active_scopes, _previous_cache

    # GDAL_CACHEMAX is process-wide even though a Rasterio Env is thread-local.
    # Install the limit before Env enters so overlapping worker threads save it.
    with _cache_lock:
        if _active_scopes == 0:
            _previous_cache = get_gdal_config("GDAL_CACHEMAX")
            set_gdal_config("GDAL_CACHEMAX", GDAL_CACHE_BYTES)
        _active_scopes += 1
    try:
        with rasterio.Env(GDAL_CACHEMAX=GDAL_CACHE_BYTES):
            yield
    finally:
        with _cache_lock:
            _active_scopes -= 1
            set_gdal_config("GDAL_CACHEMAX", GDAL_CACHE_BYTES if _active_scopes else _previous_cache)
