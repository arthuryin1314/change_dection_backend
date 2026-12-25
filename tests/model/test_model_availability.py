from types import SimpleNamespace

import pytest

from services.model.availability import assess_version


@pytest.mark.parametrize("current,version_status,exact,assets_intact,state,actions,error_codes", [
    (7, "AVAILABLE", False, True, "CURRENT", ("new_task", "retry_original", "repair_original"), (None, None, None)),
    (8, "AVAILABLE", True, True, "RETAINED", ("retry_original", "repair_original"),
     ("MODEL_VERSION_NOT_CURRENT", None, None)),
    (None, "AVAILABLE", True, True, "RETAINED", ("retry_original", "repair_original"),
     ("MODEL_VERSION_NOT_CURRENT", None, None)),
    (8, "OFFLINE", True, True, "OFFLINE", (), ("MODEL_VERSION_OFFLINE",) * 3),
    (8, None, True, True, "MISSING", (), ("MODEL_VERSION_NOT_FOUND",) * 3),
    (None, None, False, True, "MISSING", (), ("MODEL_NO_CURRENT_VERSION",) * 3),
    (7, "AVAILABLE", False, False, "UNAVAILABLE", (), ("MODEL_VERSION_UNAVAILABLE",) * 3),
    (8, "AVAILABLE", True, False, "UNAVAILABLE", (), ("MODEL_VERSION_UNAVAILABLE",) * 3),
    (8, "VALIDATION_FAILED", True, True, "UNAVAILABLE", (), ("MODEL_VERSION_UNAVAILABLE",) * 3),
])
def test_model_decision_table(current, version_status, exact, assets_intact, state, actions, error_codes):
    model = SimpleNamespace(id=3, model_type="land-cover", production_version_id=current)
    version = None if version_status is None else SimpleNamespace(
        id=7, model_id=3, status=version_status, image_digest="image", package_sha256="package",
        storage_key="assets", manifest={"model_type": "land-cover"},
    )
    decision = assess_version(model, version, "land-cover", exact=exact, assets_intact=assets_intact)
    assert decision.status == state
    assert decision.allowed_actions == actions
    assert tuple(rejection.code if rejection else None for rejection in (
        decision.rejection_for("new_task"), decision.rejection_for("retry_original"),
        decision.rejection_for("repair_original"),
    )) == error_codes
