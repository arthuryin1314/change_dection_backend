"""Acceptance checks that must run in the Web backend's Torch-free environment."""

import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest


@pytest.mark.parametrize('module', [
    'main', 'services.inference.queue', 'services.binary_change.tasks', 'services.binary_change.results',
    'services.history.deletion', 'services.change.orchestration', 'services.image.lifecycle',
    'services.resource.recovery', 'services.identification.lifecycle',
    'services.model.registry', 'services.model.builds', 'services.inference.execution',
    'inference_worker.worker', 'model_worker.worker',
])
def test_independent_backend_modules_import_without_torch(module):
    environment = dict(os.environ)
    environment.setdefault("DATABASE_URL", "postgresql+asyncpg://user:pass@localhost/test")
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import importlib.util, os, sys\n"
            "if os.environ.get('RUN_POSTGRES_INTEGRATION') == '1':\n"
            "    from tests.support.postgres import require_isolated_postgres\n"
            "    require_isolated_postgres(os.environ)\n"
            "assert importlib.util.find_spec('torch') is None\n"
            "assert importlib.util.find_spec('torchvision') is None\n"
            f"module = importlib.import_module({module!r})\n"
            "if module.__name__.startswith('services.'):\n"
            "    routers = [name for name in sys.modules if name.startswith('router.')]\n"
            "    assert not routers, routers\n"
            "assert module.app.openapi()['paths'] if hasattr(module, 'app') else module",
        ],
        cwd=Path(__file__).resolve().parents[2],
        env=environment,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("script", [
    "model_worker_preflight", "verify_model_release", "verify_torch_free_backend", "build_opencd_runtime",
])
def test_platform_cli_help_from_outside_repository(script, tmp_path):
    path = Path(__file__).resolve().parents[2] / "scripts" / f"{script}.py"
    result = subprocess.run(
        [sys.executable, "-I", "-X", "utf8", str(path), "--help"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode == 0, result.stderr
    assert "usage:" in result.stdout


@pytest.mark.http
def test_login_works_with_the_clean_environment_dependencies(monkeypatch):
    import bcrypt
    from fastapi.testclient import TestClient
    from unittest.mock import AsyncMock
    from main import app
    from config.db_config import get_db
    from crud.accounts import users
    from models.users import User
    from utils.security import jwt_utils

    user = User(
        id=7, username="environment-test", phone="13800000000",
        password=bcrypt.hashpw(b"ticket54-password", bcrypt.gensalt()).decode("ascii"),
        is_admin=False, phone_verified_at=None, phone_binding_version=1, token_version=3,
    )

    async def database():
        yield SimpleNamespace(commit=AsyncMock())

    monkeypatch.setitem(app.dependency_overrides, get_db, database)
    monkeypatch.setattr(users, "get_user_by_telNum", AsyncMock(return_value=user))
    monkeypatch.setattr(users, "get_user_by_id", AsyncMock(return_value=user))
    monkeypatch.setattr(jwt_utils, "_get_jwt_settings", lambda: ("x" * 32, "HS256", 24))
    client = TestClient(app)
    response = client.post(
        "/api/users/login", json={"telNum": user.phone, "password": "ticket54-password"}
    )
    assert response.status_code == 200
    token = response.json()["data"]["token"]
    assert jwt_utils.verify_access_token(token) == {"user_id": 7, "token_version": 3}
    denied = client.post(
        "/api/users/login", json={"telNum": user.phone, "password": "wrong-password"}
    )
    assert denied.status_code == 400
