"""Disposable PostGIS data and controlled ZIP fault points for the #105 browser run."""

import asyncio
from contextlib import contextmanager, nullcontext, suppress
from datetime import datetime, timedelta, timezone
import json
from math import ceil, isfinite
import os
from pathlib import Path

import rasterio
from sqlalchemy import select

from tests.benchmark import seed as history
from tests.benchmark.server import __main__ as benchmark
from tests.benchmark.server.fixtures import SyntheticContainer, prepare_mapped_history, seed_accounts
from tests.support.postgres import require_isolated_postgres


start_benchmark = benchmark._serve


async def serve(directory, scratch, listener, events, args):
    require_isolated_postgres(os.environ)
    os.environ["CHANGE_ZIP_EXPORT_DIR"] = str(scratch / "zip")
    from config.db_config import AsyncSessionLocal
    from models.change_results import ChangeResult
    from models.change_zip_exports import ChangeZipExport
    from models.personal_tasks import PersonalTask
    from models.users import User
    from services.change.artifacts import VERIFICATION_VERSION
    from services.change.storage import artifact_root
    from services.exports import change_zip_artifacts, change_zip_requests
    from services.exports.change_zip_lifecycle import ChangeZipLifecycle

    owner = {}
    prepare = change_zip_artifacts.prepare
    progress = ChangeZipLifecycle._progress
    wrap = events.wrap

    async def seed(sessions, store, count, assets, images):
        accounts = await seed_accounts(sessions, store, count, assets, images)
        await prepare_mapped_history(sessions, store, assets, accounts[0])
        owner.update(accounts[0])
        async with sessions() as db:
            password = owner["password"]
            sample = await history.seed(db, scratch / "reference", password)
            source = await db.get(ChangeResult, sample["change_result_id"])
            target = await db.get(ChangeResult, owner["historyResultId"])
            source_path = scratch / "reference" / str(source.id)
            # Keep the actual task and comparison entries from A1, and load the D06 sample
            # as their saved output before the browser opens them.
            target_path = artifact_root() / str(target.id)
            for name in sample["zip_sample"]["files"]:
                (source_path / name).replace(target_path / name)
            target.artifact_metadata = source.artifact_metadata | {"verification_version": VERIFICATION_VERSION}
            target.matrix_m2 = source.matrix_m2
            with rasterio.open(target_path / "transition.tif") as raster:
                target.crs = raster.crs.to_string()
                target.transform = list(raster.transform)[:6]
                target.raster_width, target.raster_height = raster.width, raster.height
                target.bounds = list(raster.bounds)
            owner["classificationTaskId"] = await db.scalar(select(PersonalTask.id).where(
                PersonalTask.kind == "classification_change", PersonalTask.user_id == owner["id"],
            ))
            readers = []
            for group, phone in history.HISTORY_GROUPS.items():
                reader = await db.scalar(select(User).where(User.phone == phone))
                readers.append({"alias": group, "phone": phone, "password": password, "id": reader.id})
            await db.commit()
        benchmark._write_json(directory / "zip-sample.json", sample["zip_sample"])
        return [owner, *readers]

    @contextmanager
    def observe_prepare(export_id, source, callback):
        events.write("prepare_started", exportId=export_id)
        try:
            with prepare(export_id, source, callback) as staged:
                events.write("prepare_finished", exportId=export_id)
                yield staged
        except BaseException:
            events.write("prepare_failed", exportId=export_id)
            raise

    async def wait_for_release(name):
        while not (directory / name).exists() and not (directory / "stop").exists():
            await asyncio.sleep(0.025)

    async def observe_progress(lifecycle, export_id, percent):
        active = await progress(lifecycle, export_id, percent)
        if percent == 99 and (directory / "hold-prepare").exists():
            (directory / "preparation-held").touch()
            await wait_for_release("release-prepare")
        return active

    def observe_downloads(app):
        measured = wrap(app)

        async def observe(scope, receive, send):
            parts = scope.get("path", "").split("/")
            if (scope["type"] != "http" or parts[1:4] != ["api", "exports", "change-zip"]
                    or parts[5:7] != ["download", "file"] or not parts[4].isdigit()):
                await measured(scope, receive, send)
                return
            export_id = int(parts[4])
            hold = (directory / "hold-download").exists()
            hold_midstream = (directory / "hold-midstream").exists()
            status = None
            size = 0

            async def report(message):
                nonlocal status, size
                if message["type"] == "http.response.start":
                    status = message["status"]
                    if status == 200:
                        events.write("download_started", exportId=export_id, held=hold)
                        if hold:
                            (directory / "download-held").touch()
                            await wait_for_release("release-download")
                elif message["type"] == "http.response.body" and status == 200:
                    size += len(message.get("body", b""))
                    if hold_midstream and size and not (directory / "midstream-held").exists():
                        await send(message)
                        events.write("download_first_chunk", exportId=export_id, bytes=size)
                        (directory / "midstream-held").touch()
                        await wait_for_release("release-midstream")
                        return
                await send(message)

            try:
                await measured(scope, receive, report)
            finally:
                if status == 200:
                    events.write("download_finished", exportId=export_id, held=hold, bytes=size)

        return observe

    async def controls():
        command = directory / "command.json"
        while not (directory / "stop").exists():
            if command.exists():
                data = json.loads(command.read_text(encoding="utf-8"))
                command.unlink()
                async with AsyncSessionLocal.begin() as db:
                    row = await db.get(ChangeZipExport, data["id"])
                    if row is None or row.user_id != owner["id"]:
                        raise ValueError("ZIP does not belong to the isolated owner")
                    if data["action"] == "expire":
                        row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
                    elif data["action"] != "inspect":
                        raise ValueError("Unsupported ZIP fixture command")
                    count = len((await db.scalars(select(ChangeZipExport.id).where(
                        ChangeZipExport.result_id == row.result_id, ChangeZipExport.user_id == row.user_id,
                    ))).all())
                    response = {
                        "count": count, "expires": row.expires_at.isoformat() if row.expires_at else None,
                        "updated": row.updated_at.isoformat(), "status": row.status,
                        "activeDownload": change_zip_requests.delivery.downloading(row.id),
                    }
                benchmark._write_json(directory / "response.json", response)
            await asyncio.sleep(0.025)

    fixture = benchmark.ServerFixture(seed, SyntheticContainer, None, lambda *_: nullcontext(),
                                      False, "synthetic-container")
    change_zip_artifacts.prepare = observe_prepare
    ChangeZipLifecycle._progress = observe_progress
    events.wrap = observe_downloads
    control = asyncio.create_task(controls())
    try:
        await start_benchmark(directory, scratch, listener, events, args, fixture)
    finally:
        control.cancel()
        with suppress(asyncio.CancelledError):
            await control
        change_zip_artifacts.prepare = prepare
        ChangeZipLifecycle._progress = progress
        events.wrap = wrap


def check_pagination(report):
    plan = {"idle": 24, "packing": 14, "downloading": 24, "ordinary-query": 24}
    samples = report["samples"]
    assert len(samples) == len(history.HISTORY_GROUPS) * sum(plan.values()), "分页样本总数不符"
    clock = report["clock"]
    for group in history.HISTORY_GROUPS:
        baseline: float
        for phase, expected in plan.items():
            rows = [row for row in samples if row["group"] == group and row["phase"] == phase]
            label = f"{group}/{phase}"
            assert len(rows) == expected, f"{label} 缺少分页样本"
            assert [row["page"] for row in rows] == [2, 1] * (expected // 2), f"{label} 分页序列不符"
            durations = []
            for row in rows:
                assert not row.get("failure") and row["httpStatus"] == 200, f"{label} 切页请求失败"
                duration = row["ready"] - row["clicked"]
                assert isfinite(duration) and 0 <= duration <= 1000, f"{label} 切页超过 1 秒或时间无效"
                assert abs(row["ms"] - duration) <= 0.001, f"{label} 记录耗时与原始时间不一致"
                durations.append(duration)
                if phase != "idle":
                    offset = 0 if phase == "ordinary-query" else clock["offsetMs"]
                    uncertainty = 0 if phase == "ordinary-query" else clock["uncertaintyMs"]
                    assert any(
                        row["clicked"] + offset + uncertainty < window["end"]
                        and row["ready"] + offset - uncertainty > window["start"]
                        for window in report["activity"][phase]
                    ), f"{label} 缺少同一时间窗口内的真实负载"
            p95 = sorted(durations)[ceil(0.95 * expected) - 1]
            if phase == "idle":
                baseline = p95
            else:
                assert p95 - baseline <= 200, f"{label} P95 增量超过 200 毫秒"


def check_downloads(directory: Path, *, performance_only: bool = False):
    from hashlib import file_digest
    from zipfile import ZipFile

    output = directory / "browser.json"
    report = json.loads(output.read_text(encoding="utf-8"))
    assert not report.get("error"), f"浏览器运行失败：{report.get('error')}"
    if performance_only:
        assert report.get("performanceOnly") or report.get("completed"), "浏览器性能采样未完成"
    else:
        assert report.get("completed"), "ZIP 功能与异常恢复演练未完成"
    check_pagination(report)
    sample = json.loads((directory / "zip-sample.json").read_text(encoding="utf-8"))
    expected = {name: sample["files"][name]["sha256"] for name in ("transition.tif", "visualization.png", "legend.json")}
    successful = [item for item in report["downloads"] if not item.get("failed")]
    required = {"same-version-current.zip", "mixed-versions-current.zip"}
    if report.get("completed"):
        required.update({"history.zip", "retry-cancel.zip", "retry-disconnect.zip", "slow-proxy.zip"})
        assert {item["file"] for item in report["downloads"] if item.get("failed")} == {"cancel", "disconnect"}
    assert len(successful) == len(required) and {item["file"] for item in successful} == required, "浏览器下载文件缺失或重复"
    for item in successful:
        file = directory / item["file"]
        assert file.stat().st_size == item["bytes"], "浏览器下载文件字节数不符"
        with file.open("rb") as stream:
            assert file_digest(stream, "sha256").hexdigest() == item["sha256"], "浏览器下载文件摘要不符"
        with ZipFile(file) as archive:
            assert sorted(archive.namelist()) == sorted(expected)
            assert archive.testzip() is None
            members = {}
            for name in archive.namelist():
                with archive.open(name) as member:
                    members[name] = file_digest(member, "sha256").hexdigest()
            assert members == expected
            item["members"] = members
    report["verification"] = {"pagination": "passed", "archives": len(successful),
                              "workflow": "passed" if report.get("completed") else "not-run"}
    benchmark._write_json(output, report)


if __name__ == "__main__":
    import sys
    if len(sys.argv) == 3 and sys.argv[1] in ("check-downloads", "check-performance"):
        check_downloads(Path(sys.argv[2]), performance_only=sys.argv[1] == "check-performance")
    else:
        async def run(directory, scratch, listener, events, args, fixture=None):
            args.accounts, args.scenario = 1, "small"
            await serve(directory, scratch, listener, events, args)

        benchmark._serve = run
        benchmark.main()
