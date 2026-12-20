import asyncio

import pytest

from models.classification_results import ClassificationResult
from services.identification.errors import IdentificationInvalidError
from services.inference.runtime import get_inference_runtime


def test_wait_releases_transaction_before_reading_completed_result():
    result_id = "queued-classification"

    class Database:
        transaction_open = False
        result = ClassificationResult(id=result_id, status="PROCESSING")

        async def get(self, model, identifier, *, populate_existing):
            assert model is ClassificationResult
            assert identifier == result_id and populate_existing
            assert not self.transaction_open
            self.transaction_open = True
            return self.result

        async def rollback(self):
            assert self.transaction_open
            self.transaction_open = False
            self.result = ClassificationResult(id=result_id, status="SUCCEEDED")

    result = asyncio.run(get_inference_runtime().wait(Database(), result_id, timeout_seconds=2))

    assert (result.id, result.status) == (result_id, "SUCCEEDED")


def test_wait_keeps_public_failure_message_for_legacy_result_without_detail():
    class Database:
        async def get(self, model, identifier, *, populate_existing):
            return ClassificationResult(id=identifier, status="FAILED", failure_detail=None)

    with pytest.raises(IdentificationInvalidError, match="^Unprocessable Entity$"):
        asyncio.run(get_inference_runtime().wait(Database(), "legacy-failed-classification"))
