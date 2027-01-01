import os
from pathlib import Path

from dotenv import dotenv_values, find_dotenv
import pytest

from tests.support.postgres import require_isolated_postgres


pytest_plugins = (
    "tests.support.accounts",
    "tests.support.comparison_downloads",
    "tests.support.formal_packages",
    "tests.support.inference",
    "tests.support.model_catalog",
)


POSTGRES_VERIFIED = pytest.StashKey[bool]()


def pytest_sessionstart(session):
    if os.environ.get("RUN_POSTGRES_INTEGRATION") == "1":
        environment = dict(os.environ)
        root = Path(__file__).resolve().parents[1]
        # main and the JWT helper can load .env after session start.
        dotenv_files = {
            find_dotenv(), find_dotenv(usecwd=True), str(root / ".env"),
            str(root / "utils" / ".env"), str(root / "utils" / "security" / ".env"),
        }
        for path in dotenv_files - {""}:
            values = dotenv_values(path, interpolate=False)
            for key in ("PGHOSTADDR", "PGSERVICE"):
                if value := values.get(key):
                    environment.setdefault(key, value)
        try:
            require_isolated_postgres(environment)
        except RuntimeError as error:
            raise pytest.UsageError(str(error)) from None
        session.config.stash[POSTGRES_VERIFIED] = True
    else:
        # Imports may load the application's .env. Keep both values explicit
        # so an offline test run cannot enable PostgreSQL or pick up its DSN.
        os.environ["RUN_POSTGRES_INTEGRATION"] = "0"
        os.environ["DATABASE_URL"] = "postgresql+asyncpg://offline:offline@127.0.0.1:1/offline"

    # These defaults must be present before collecting tests that import the image routes.
    os.environ.setdefault("GEOSERVER_URL", "http://example.com/geoserver")
    os.environ.setdefault("GEOSERVER_USER", "admin")
    os.environ.setdefault("GEOSERVER_PASSWORD", "geoserver")
    os.environ.setdefault("GEOSERVER_WORKSPACE", "ws")


@pytest.fixture(scope="session")
def isolated_postgres(pytestconfig):
    if not pytestconfig.stash.get(POSTGRES_VERIFIED, False):
        pytest.skip("需要脚本创建的隔离 PostgreSQL/PostGIS 验收库")
