import asyncio
from contextlib import contextmanager
import os
from pathlib import Path

import pytest

from crud.accounts.users import get_user_by_id
from services.image.errors import WorkflowConflictError, WorkflowNotFoundError
from tests.support.boundaries import CREATE_LEGACY_ATTACHMENTS
from tests.support.postgres import POSTGRES_MARKS


pytestmark = POSTGRES_MARKS


def test_legacy_boundary_replacement_does_not_invalidate_prepared_tiff(inference_env):
    from services.image.inputs import lock_inputs, prepare_inputs

    env = inference_env
    with env.connection.cursor() as cursor:
        cursor.execute(CREATE_LEGACY_ATTACHMENTS)
        cursor.execute(
            "INSERT INTO boundary_files (image_id,file_prefix,shp_path) VALUES (%s,'original','original/boundary.shp')",
            (env.image_id,),
        )

    async def submit():
        async with env.sessions() as db:
            prepared = await prepare_inputs(db, env.user.id, (env.image_id,))
            with env.connection.cursor() as cursor:
                cursor.execute(
                    "UPDATE boundary_files SET file_prefix='replacement',shp_path='replacement/boundary.shp' "
                    "WHERE image_id=%s",
                    (env.image_id,),
                )
            await get_user_by_id(db, env.user.id, lock=True)
            images = await lock_inputs(db, env.user.id, prepared)
            assert [image.id for image in images] == [env.image_id]

    asyncio.run(submit())


def _same_metadata_replacement(path):
    previous = path.stat()
    content = path.read_bytes()
    replacement = path.with_name(path.name + ".replacement")
    replacement.write_bytes(bytes([content[0] ^ 1]) + content[1:])
    os.utime(replacement, ns=(previous.st_atime_ns, previous.st_mtime_ns))
    assert replacement.stat().st_size == previous.st_size
    assert replacement.stat().st_mtime_ns == previous.st_mtime_ns
    return replacement


def test_prepared_source_reuses_verified_content_without_reading_bytes(inference_env, monkeypatch):
    from services.image.content import capture_content
    from services.image.inputs import prepare_inputs
    from utils.content_hash import resolve_stable_content_sha256

    env = inference_env
    version = "a" * 32
    mask = env.source.with_suffix(".tif.msk")
    mask.write_bytes(b"original mask")
    digest, identity = resolve_stable_content_sha256(env.source)
    verified = capture_content(env.source, digest, identity)

    async def prepare():
        from crud.image.records import get_image_by_id, update_image_fields

        async with env.sessions() as db:
            image = await get_image_by_id(db, env.image_id, env.user.id)
            await update_image_fields(db, image, verified.fields(version))
            await db.commit()
            with monkeypatch.context() as unchanged:
                unchanged.setattr(Path, "open", lambda *a, **kw: pytest.fail("可信原件仍读了文件字节"))
                (source,) = await prepare_inputs(db, env.user.id, (env.image_id,), include_mask=True)
            assert source.content_version == version
            assert source.sha256 == digest
            assert source.mask_sha256 == verified.mask_sha256
            assert source.raster_check_ms >= 0
            assert source.mask_check_ms >= 0

    asyncio.run(prepare())


@pytest.mark.parametrize("change", ["atomic-raster", "in-place-raster", "in-place-mask"])
def test_selected_version_detects_same_size_and_mtime_content_changes(inference_env, change):
    from crud.image.records import get_image_by_id, update_image_fields
    from services.image.content import capture_content
    from services.image.inputs import prepare_inputs
    from utils.content_hash import resolve_stable_content_sha256

    env = inference_env
    version = "a" * 32
    mask = env.source.with_suffix(".tif.msk")
    mask.write_bytes(b"original mask")
    digest, identity = resolve_stable_content_sha256(env.source)
    verified = capture_content(env.source, digest, identity)
    is_mask = change.endswith("mask")
    target = mask if is_mask else env.source

    async def prepare():
        async with env.sessions() as db:
            image = await get_image_by_id(db, env.image_id, env.user.id)
            await update_image_fields(db, image, verified.fields(version))
            await db.commit()
            previous = target.stat()
            replacement = _same_metadata_replacement(target)
            if change == "atomic-raster":
                replacement.replace(target)
            else:
                target.write_bytes(replacement.read_bytes())
                os.utime(target, ns=(previous.st_atime_ns, previous.st_mtime_ns))
                assert target.stat().st_ino == previous.st_ino
            assert target.stat().st_size == previous.st_size
            assert target.stat().st_mtime_ns == previous.st_mtime_ns

            with pytest.raises(WorkflowConflictError) as caught:
                await prepare_inputs(db, env.user.id, (env.image_id,), include_mask=True,
                                     expected_content_versions=(version,))
            assert caught.value.data["error_code"] == ("INPUT_MASK_CHANGED" if is_mask else "INPUT_CONTENT_CHANGED")

    asyncio.run(prepare())


@pytest.mark.parametrize("change", ["replace-raster", "delete-image", "delete-raster", "add-mask", "replace-mask"])
def test_task_input_is_revalidated_without_rereading_raster(inference_env, monkeypatch, change):
    from services.image.inputs import lock_inputs, prepare_inputs

    env = inference_env
    mask = env.source.with_suffix(".tif.msk")
    if change == "replace-mask":
        mask.write_bytes(b"original mask")

    def disallow_file_read(*args, **kwargs):
        pytest.fail("影像加锁后不应读取文件内容")

    async def submit():
        async with env.sessions() as db:
            prepared = await prepare_inputs(db, env.user.id, (env.image_id,), include_mask=True)
            if change == "delete-image":
                with env.connection.cursor() as cursor:
                    cursor.execute("DELETE FROM images WHERE id=%s", (env.image_id,))
            elif change == "delete-raster":
                env.source.unlink()
            elif change == "add-mask":
                mask.write_bytes(b"new mask")
            else:
                target = mask if change == "replace-mask" else env.source
                _same_metadata_replacement(target).replace(target)
            await get_user_by_id(db, env.user.id, lock=True)
            error = WorkflowNotFoundError if change == "delete-image" else WorkflowConflictError
            with monkeypatch.context() as locked:
                locked.setattr(Path, "open", disallow_file_read)
                with pytest.raises(error):
                    await lock_inputs(db, env.user.id, prepared)

    asyncio.run(submit())


def test_raster_replaced_during_hashing_is_rejected(inference_env, monkeypatch):
    from services.image.inputs import prepare_inputs

    env = inference_env
    replacement = _same_metadata_replacement(env.source)
    original_open = Path.open

    @contextmanager
    def replace_after_read(path, *args, **kwargs):
        with original_open(path, *args, **kwargs) as stream:
            yield stream
        if path == env.source:
            replacement.replace(path)

    monkeypatch.setattr(Path, "open", replace_after_read)

    async def submit():
        async with env.sessions() as db:
            with pytest.raises(WorkflowConflictError):
                await prepare_inputs(db, env.user.id, (env.image_id,))

    asyncio.run(submit())
