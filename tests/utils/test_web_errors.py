import logging

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import BaseModel
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from utils.web.exception_handler import register_exception_handlers


pytestmark = pytest.mark.http


class Submission(BaseModel):
    image_id: int


def test_invalid_submission_points_to_the_field_without_returning_input():
    app = FastAPI()
    register_exception_handlers(app)

    @app.post('/submit')
    def submit(value: Submission):
        return value

    response = TestClient(app).post('/submit', json={'image_id': 'sensitive input'})

    assert response.status_code == 422
    assert response.json() == {
        'code': 422,
        'message': '请填写整数',
        'data': {'error_code': 'INVALID_FIELD', 'field': 'image_id'},
    }


@pytest.mark.parametrize('error', [RuntimeError, SQLAlchemyError, lambda message: HTTPException(500, message)])
def test_internal_errors_log_diagnostics_with_the_public_reference(error, caplog, monkeypatch):
    monkeypatch.setenv('DEBUG', 'false')
    app = FastAPI()
    register_exception_handlers(app)

    @app.get('/tasks/{request_id}')
    def task(request_id: str):
        raise error('internal /private/model-image traceback')

    with caplog.at_level(logging.ERROR):
        response = TestClient(app, raise_server_exceptions=False).get('/tasks/operation-42?token=omit')

    assert response.status_code == 500
    body = response.json()
    assert body['message'] == '系统出现故障，请联系开发人员'
    assert body['data']['error_code'] == 'INTERNAL_ERROR'
    assert body['data']['trace_id'] in caplog.text
    assert 'operation-42' in caplog.text
    assert '/private/model-image' in caplog.text
    assert 'token=omit' not in caplog.text
    assert '/private/model-image' not in response.text


def test_expired_login_preserves_authentication_headers_and_explains_next_action():
    app = FastAPI()
    register_exception_handlers(app)

    @app.get('/protected')
    def protected():
        raise HTTPException(401, 'token expired', headers={'WWW-Authenticate': 'Bearer'})

    response = TestClient(app).get('/protected')

    assert response.status_code == 401
    assert response.headers['www-authenticate'] == 'Bearer'
    assert response.json() == {
        'code': 401,
        'message': '请重新登录后继续操作',
        'data': {'error_code': 'AUTH_REQUIRED'},
    }


def test_asyncpg_username_conflict_points_to_the_profile_field():
    app = FastAPI()
    register_exception_handlers(app)

    class PostgresViolation(Exception):
        constraint_name = 'user_info_username_key'

    class AdapterError(Exception):
        sqlstate = '23505'

    @app.put('/profile')
    def update_profile():
        adapter = AdapterError('duplicate key: unsupported diagnostic')
        adapter.__cause__ = PostgresViolation()
        raise IntegrityError('update user_info', {}, adapter)

    response = TestClient(app).put('/profile')

    assert response.status_code == 409
    assert response.json() == {
        'code': 409, 'message': '用户名已存在，请换一个用户名',
        'data': {'error_code': 'DATA_CONFLICT', 'field': 'username'},
    }
