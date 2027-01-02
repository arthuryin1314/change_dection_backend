"""Load synthetic history and completed comparisons into the disposable DB."""

from datetime import datetime, timedelta, timezone
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from shutil import copytree
from typing import cast
from uuid import UUID

from sqlalchemy import text

from tests.benchmark.samples import build_zip_sample


HISTORY_GROUPS = {"same-version": "13900000034", "mixed-versions": "13900000035"}
HISTORY_ROWS = 100
REVISIONS = tuple(f"{number}.0.0" for number in range(1, 6))
CHANGE_REQUEST = str(UUID(int=34))


async def seed(db, artifact_root: Path, password: str, *, additional_change_owners: tuple[str, ...] = ()) -> dict:
    from models.change_results import ChangeRequest, ChangeResult
    from models.classification_results import ClassificationResult
    from models.system_models import SystemModel, SystemModelVersion
    from models.users import User
    from schemas.change.versions import CALCULATION_VERSION, GRID_POLICY_VERSION
    from schemas.model import classification as classification_contract
    from services.model.packages import parse_model_package
    from services.model.storage import get_model_asset_store
    from tests.support.model_package_fixtures import package_bytes, valid_manifest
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
    store = get_model_asset_store()
    for revision in REVISIONS:
        with parse_model_package(BytesIO(package_bytes(valid_manifest(version=revision)))) as package:
            versions.append(SystemModelVersion(
                model_id=model.id, version=revision, status="AVAILABLE", framework="pytorch",
                input_description="Synthetic history only", image_digest=f"fixture@sha256:{package.package_sha256}",
                code_config_sha256=package.code_config_sha256, weight_sha256=package.weight_sha256,
                package_sha256=package.package_sha256, manifest_sha256=package.manifest_sha256,
                dependency_sha256=package.dependency_sha256, manifest=package.manifest.model_dump(mode="json"),
                asset_index=[{"path": asset.path, "sha256": asset.sha256, "size": asset.size, "kind": asset.kind}
                             for asset in package.assets],
                storage_key=store.put(package.assets),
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

    records = [
        ChangeResult(
            request_id=str(UUID(int=34 + index)), user_id=users[group].id,
            calculation_version=CALCULATION_VERSION, grid_policy_version=GRID_POLICY_VERSION,
            status="SUCCEEDED", phase="SUCCEEDED", started_at=at, heartbeat_at=at,
            completed_at=at, calculated_at=at, lease_owner="baseline",
        )
        for index, group in enumerate(("same-version", *additional_change_owners))
    ]
    db.add_all(records)
    await db.flush()
    result_id = cast(int, records[0].id)
    metadata, matrix, sample = build_zip_sample(artifact_root, result_id)
    for change in records:
        if change.id != result_id:
            copytree(artifact_root / str(result_id), artifact_root / str(change.id))
        change.artifact_metadata = metadata
        change.matrix_m2 = matrix.matrix_m2
        db.add(ChangeRequest(
            request_id=change.request_id, user_id=change.user_id, change_result_id=change.id,
            request_fingerprint=sha256(change.request_id.encode()).hexdigest(),
        ))
    await db.commit()

    return {
        "change_result_id": result_id,
        "comparisons": [(change.request_id, change.id) for change in records],
        "zip_sample": sample,
        "postgres_version": await db.scalar(text("SHOW server_version")),
        "postgis_version": await db.scalar(text("SELECT postgis_lib_version()")),
    }
