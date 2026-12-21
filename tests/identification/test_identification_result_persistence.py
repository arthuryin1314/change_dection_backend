from pathlib import Path

from sqlalchemy import CheckConstraint, UniqueConstraint

from models.classification_results import ClassificationResult


def test_result_identity_has_one_database_uniqueness_authority():
    constraints = [
        constraint
        for constraint in ClassificationResult.__table__.constraints
        if isinstance(constraint, UniqueConstraint)
    ]

    assert len(constraints) == 1
    assert constraints[0].name == "uq_classification_results_user_identity"
    assert [column.name for column in constraints[0].columns] == [
        "user_id",
        "identity_sha256",
    ]


def test_source_foreign_keys_do_not_delete_content_results():
    image_fk = next(iter(ClassificationResult.source_image_id.property.columns)).foreign_keys
    model_fk = next(iter(ClassificationResult.source_model_id.property.columns)).foreign_keys

    assert {foreign_key.ondelete for foreign_key in image_fk} == {"SET NULL"}
    assert {foreign_key.ondelete for foreign_key in model_fk} == {"SET NULL"}


def test_area_columns_and_migration_share_the_same_storage_contract():
    columns = ClassificationResult.__table__.columns
    assert columns.class_area_m2.type.__class__.__name__ == "JSON"
    assert columns.area_status.nullable is False
    assert columns.area_completed_at.nullable is True
    assert columns.area_failure_detail.nullable is True

    constraints = {
        constraint.name: str(constraint.sqltext)
        for constraint in ClassificationResult.__table__.constraints
        if isinstance(constraint, CheckConstraint)
    }
    assert "NOT_COMPUTED" in constraints["ck_classification_results_area_status"]
    assert "SUCCEEDED" in constraints["ck_classification_results_area_status"]
    assert "FAILED" in constraints["ck_classification_results_area_status"]

    migration = Path("migrations/002_classification_result_areas.sql").read_text(
        encoding="utf-8"
    )
    for column_name in (
        "class_area_m2",
        "area_status",
        "area_completed_at",
        "area_failure_detail",
    ):
        assert column_name in migration
    assert "conrelid = 'classification_results'::regclass" in migration
