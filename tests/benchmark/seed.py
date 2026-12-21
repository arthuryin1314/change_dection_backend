"""Load two synthetic history groups and one completed change into the disposable DB."""

from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from typing import cast
from uuid import UUID

from sqlalchemy import text

from tests.benchmark.samples import build_zip_sample


HISTORY_GROUPS = {"same-version": "13900000034", "mixed-versions": "13900000035"}
HISTORY_ROWS = 100
REVISIONS = tuple(f"{number}.0.0" for number in range(1, 6))
CHANGE_REQUEST = str(UUID(int=34))


async def seed(db, artifact_root: Path, password: str) -> dict:
    from models.change_results import ChangeRequest, ChangeResult
    from models.classification_results import ClassificationResult
    from models.system_models import SystemModel, SystemModelVersion
    from models.users import User
    from schemas.change.versions import CALCULATION_VERSION, GRID_POLICY_VERSION
    from schemas.model import classification as classification_contract
    from utils.security.passwords import get_password_hash

    at = datetime(2025, 1, 1, tzinfo=timezone.utc)
    hashed_password = get_password_hash(password)
    users = {
        group: User(username=f"baseline-{group}", phone=phone, password=hashed_password, is_admin=False)
        for group, phone in HISTORY_GROUPS.items()
    }
    model = SystemModel(model_type="land-cover", model_name="Synthetic land cover")
    db.add_all([*users.values(), model])
    await db.flush()

    versions = []
    for revision in REVISIONS:
        digest = sha256(revision.encode()).hexdigest()
        versions.append(SystemModelVersion(
            model_id=model.id, version=revision, status="AVAILABLE", framework="pytorch",
            input_description="Synthetic history only", code_config_sha256=digest, weight_sha256=digest,
            image_digest=f"fixture@sha256:{digest}", package_sha256=digest,
        ))
    db.add_all(versions)
    await db.flush()
    model.production_version_id = versions[0].id
    for group, user in users.items():
        for index in range(HISTORY_ROWS):
            version = versions[0 if group == "same-version" else index % len(versions)]
            digest = sha256(f"{group}/{index}".encode()).hexdigest()
            completed = at + timedelta(seconds=index)
            db.add(ClassificationResult(
                id=digest[:32], user_id=user.id, identity_sha256=digest,
                image_content_sha256=digest, weight_content_sha256=version.weight_sha256,
                source_snapshot={
                    "image": {"id": index + 1, "name": f"{group}-{index:03d}"},
                    "model": {"id": model.id, "name": model.model_name,
                              "version_id": version.id, "version": version.version},
                },
                inference_parameters=classification_contract.inference_parameters(),
                classification_scheme_version=classification_contract.CLASSIFICATION_SCHEME_VERSION,
                pipeline_version=classification_contract.PIPELINE_VERSION,
                grid_policy_version=classification_contract.GRID_POLICY_VERSION,
                status="SUCCEEDED", area_status="SUCCEEDED", class_area_m2=[0, 1, 2, 3, 4, 5],
                started_at=at, heartbeat_at=completed, completed_at=completed, lease_owner="baseline",
            ))

    change = ChangeResult(
        request_id=CHANGE_REQUEST, user_id=users["same-version"].id,
        calculation_version=CALCULATION_VERSION,
        grid_policy_version=GRID_POLICY_VERSION,
        status="SUCCEEDED", phase="SUCCEEDED", started_at=at, heartbeat_at=at,
        completed_at=at, calculated_at=at, lease_owner="baseline",
    )
    db.add(change)
    await db.flush()
    result_id = cast(int, change.id)
    metadata, matrix, sample = build_zip_sample(artifact_root, result_id)
    change.artifact_metadata = metadata
    change.matrix_m2 = matrix.matrix_m2
    db.add(ChangeRequest(
        request_id=CHANGE_REQUEST, user_id=change.user_id, change_result_id=result_id,
        request_fingerprint=sha256(CHANGE_REQUEST.encode()).hexdigest(),
    ))
    await db.commit()

    return {
        "change_result_id": result_id,
        "zip_sample": sample,
        "postgres_version": await db.scalar(text("SHOW server_version")),
        "postgis_version": await db.scalar(text("SELECT postgis_lib_version()")),
    }
