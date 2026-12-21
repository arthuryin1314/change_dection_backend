import os
from pathlib import Path
import subprocess
import sys
import textwrap

import pytest


ROOT = Path(__file__).resolve().parents[2]
TARGETS = ["tests", "tests/history/test_history_migration.py"]
DATABASE = "torch_free_check_0123456789abcdef0123456789abcdef"
RUN_ID = "00112233445566778899aabbccddeeff"
URL = f"postgresql+asyncpg://test:sentinel-password@test.invalid:5432/{DATABASE}"
BUSINESS_URL = "postgresql+asyncpg://test:sentinel-password@test.invalid:5432/business"
COLLECTION_PROBE = textwrap.dedent("""\
    import os
    import sys
    from unittest.mock import MagicMock
    import dotenv
    import psycopg2
    import pytest

    def connect(*args, **kwargs):
        physical_database = os.environ.get("GUARD_PROBE_DATABASE")
        if physical_database is None:
            pytest.exit("unexpected database connection", returncode=42)
        connection = MagicMock()
        cursor = connection.cursor.return_value.__enter__.return_value

        def execute(statement, *parameters):
            if not statement.lstrip().startswith("SELECT "):
                pytest.exit("unexpected database write", returncode=42)
            print("checked database identity", flush=True)

        cursor.execute.side_effect = execute
        cursor.fetchone.return_value = (physical_database, os.environ.get("GUARD_PROBE_MARKER"))
        return connection

    psycopg2.connect = connect

    routing_file = os.environ.get("GUARD_PROBE_DOTENV", "")
    read_dotenv = dotenv.dotenv_values
    dotenv.find_dotenv = lambda *args, **kwargs: routing_file
    dotenv.dotenv_values = lambda *args, **kwargs: read_dotenv(routing_file, interpolate=False) if routing_file else {}

    class Probe:
        def pytest_pycollect_makemodule(self):
            pytest.exit("test module collection reached", returncode=43)

    raise SystemExit(pytest.main([sys.argv[1], "--collect-only", "-p", "no:cacheprovider"], plugins=[Probe()]))
""")


@pytest.mark.parametrize("target", TARGETS)
@pytest.mark.parametrize(
    ("database_url", "isolated_url", "physical_database", "error"),
    [
        (None, None, None, "需要显式设置"),
        (None, URL, None, "需要显式设置"),
        (BUSINESS_URL, BUSINESS_URL, None, "不是本轮隔离验收库"),
        (URL + "?dbname=business", URL + "?dbname=business", None, "查询参数"),
        (URL.replace("test.invalid", "other.invalid"), URL, None, "目标不一致"),
        (BUSINESS_URL, URL, None, "目标不一致"),
        (URL, URL, "business", "实际连接目标"),
        (URL, URL, DATABASE, "实际连接目标"),
    ],
)
def test_pytest_refuses_unverified_postgres_before_collection(
    target, database_url, isolated_url, physical_database, error,
):
    environment = dict(
        os.environ,
        RUN_POSTGRES_INTEGRATION="1",
        POSTGRES_INTEGRATION_RUN_ID=RUN_ID,
        PYTHONUTF8="1",
        PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
    )
    for name, value in (
        ("DATABASE_URL", database_url),
        ("POSTGRES_INTEGRATION_DATABASE_URL", isolated_url),
        ("GUARD_PROBE_DATABASE", physical_database),
        ("GUARD_PROBE_MARKER", None),
    ):
        if value is None:
            environment.pop(name, None)
        else:
            environment[name] = value
    result = subprocess.run(
        [sys.executable, "-c", COLLECTION_PROBE, target], cwd=ROOT, env=environment,
        capture_output=True, text=True, encoding="utf-8", timeout=30,
    )
    assert result.returncode == pytest.ExitCode.USAGE_ERROR, result.stdout + result.stderr
    assert error in result.stderr
    assert "sentinel-password" not in result.stdout + result.stderr
    assert "test module collection reached" not in result.stdout + result.stderr
    assert "unexpected database" not in result.stdout + result.stderr
    assert ("checked database identity" in result.stdout) == (physical_database is not None)


@pytest.mark.parametrize(("name", "value"), [("PGHOSTADDR", "192.0.2.1"), ("PGSERVICE", "business")])
def test_pytest_refuses_postgres_routing_from_dotenv_before_collection(tmp_path, name, value):
    dotenv = tmp_path / "routing.env"
    dotenv.write_text(f"{name}={value}\n", encoding="utf-8")
    environment = dict(
        os.environ,
        RUN_POSTGRES_INTEGRATION="1",
        DATABASE_URL=URL,
        POSTGRES_INTEGRATION_DATABASE_URL=URL,
        POSTGRES_INTEGRATION_RUN_ID=RUN_ID,
        GUARD_PROBE_DOTENV=str(dotenv),
        PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
    )
    for key in ("PGHOSTADDR", "PGSERVICE", "GUARD_PROBE_DATABASE", "GUARD_PROBE_MARKER"):
        environment.pop(key, None)
    result = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", COLLECTION_PROBE, "tests/history/test_history_migration.py"],
        cwd=ROOT, env=environment, capture_output=True, text=True, encoding="utf-8", timeout=30,
    )
    assert result.returncode == pytest.ExitCode.USAGE_ERROR, result.stdout + result.stderr
    assert name in result.stderr
    assert "unexpected database connection" not in result.stdout + result.stderr


def test_daily_check_preserves_directory_passed_as_pytest_basetemp(tmp_path):
    existing = tmp_path / "existing"
    existing.mkdir()
    document = existing / "keep.txt"
    document.write_text("existing contents\n", encoding="utf-8")
    tests = tmp_path / "test_sample.py"
    tests.write_text("def test_uses_pytest_temp_path(tmp_path):\n    assert tmp_path.is_dir()\n", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-X", "utf8", "scripts/verify_torch_free_backend.py", "--level", "daily",
         str(tests), "-q", "--basetemp", str(existing)],
        cwd=ROOT, env=dict(os.environ, PYTEST_DISABLE_PLUGIN_AUTOLOAD="1"),
        capture_output=True, text=True, encoding="utf-8", timeout=30,
    )
    assert result.returncode == pytest.ExitCode.OK, result.stdout + result.stderr
    assert document.read_text(encoding="utf-8") == "existing contents\n"


def test_daily_check_reports_pytest_failure_and_inactive_levels(tmp_path):
    tests = tmp_path / "test_sample.py"
    tests.write_text(
        "import pytest\n\n"
        "def test_failure():\n    assert False, 'intentional failure'\n\n"
        "@pytest.mark.skip(reason='intentional skip')\n"
        "def test_skip():\n    pass\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [sys.executable, "-X", "utf8", "scripts/verify_torch_free_backend.py", "--level", "daily", str(tests), "-q"],
        cwd=ROOT, env=dict(os.environ, PYTEST_DISABLE_PLUGIN_AUTOLOAD="1"),
        capture_output=True, text=True, encoding="utf-8", timeout=30,
    )
    assert result.returncode == pytest.ExitCode.TESTS_FAILED, result.stdout + result.stderr
    assert "1 failed, 1 skipped" in result.stdout
    assert "intentional skip" in result.stdout
    assert "pytest：失败（退出码 1）" in result.stdout
    assert "隔离库准备：未执行（当前级别无需数据库）" in result.stdout
    assert "无 Torch Web 启停：未执行（当前级别不运行实际启停）" in result.stdout
