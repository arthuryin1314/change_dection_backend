import asyncio
from unittest.mock import AsyncMock

import pytest

from models.classification_results import ClassificationResult
from models.personal_tasks import PersonalTaskAttempt
from services.identification.errors import IdentificationInvalidError
from services.inference import queue


def test_wait_releases_transaction_before_reading_completed_result(monkeypatch):
    result_id = "queued-classification"
    monkeypatch.setattr(queue, "find_identification_attempt", AsyncMock(side_effect=[
        PersonalTaskAttempt(status="PROCESSING"), PersonalTaskAttempt(status="SUCCEEDED"),
    ]))

    class Database:
        transaction_open = False
        result = ClassificationResult(id=result_id, user_id=7, status="PROCESSING")

        async def get(self, model, identifier, *, populate_existing):
            assert model is ClassificationResult
            assert identifier == result_id and populate_existing
            assert not self.transaction_open
            self.transaction_open = True
            return self.result

        async def rollback(self):
            assert self.transaction_open
            self.transaction_open = False
            self.result = ClassificationResult(id=result_id, user_id=7, status="SUCCEEDED")

    result = asyncio.run(queue.get_inference_runtime().wait(Database(), result_id, timeout_seconds=2))

    assert (result.id, result.status) == (result_id, "SUCCEEDED")


def test_wait_keeps_public_failure_message_for_legacy_result_without_detail(monkeypatch):
    monkeypatch.setattr(queue, "find_identification_attempt", AsyncMock(return_value=None))

    class Database:
        async def get(self, model, identifier, *, populate_existing):
            return ClassificationResult(id=identifier, user_id=7, status="FAILED", failure_detail=None)

    with pytest.raises(IdentificationInvalidError, match="^Unprocessable Entity$"):
        asyncio.run(queue.get_inference_runtime().wait(Database(), "legacy-failed-classification"))
