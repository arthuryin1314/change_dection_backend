"""Validate existing maps and stage only the files that require generation."""

import json
import logging
import shutil
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass
from hashlib import sha256
from pathlib import Path

import rasterio
from PIL import Image

from services.change.artifacts import (
    ARTIFACT_FILES,
    VERIFICATION_VERSION,
    InvalidChangeArtifacts,
    UnverifiedChangeArtifacts,
    artifact_layout_metadata,
    build_result_legend,
    verify_artifact_legend,
    verify_artifact_visualization,
    artifact_preview_size,
    render_artifact_visualization,
    write_transition_raster,
    transition_raster_matches,
    vector_source_artifact_metadata,
)
from services.change.transition_matrix import TransitionMatrixResult
from services.change.transition_raster import open_classification_sources
from utils.content_hash import ContentChangedError, FileIdentity
from utils.gis.classification_result_lock import classification_result_lock


logger = logging.getLogger(__name__)


@dataclass
class PreparedChangeArtifacts:
    """The caller holds the current result's database lock when publishing."""

    _directory: Path
    _stage: Path
    _files: list[str]
    _metadata: dict
    _lock: ExitStack

    def publish(self) -> dict:
        if self._files and not self._directory.exists():
            self._stage.replace(self._directory)
        else:
            for name in self._files:
                (self._stage / name).replace(self._directory / name)
        return self._metadata

    def release(self) -> None:
        self._lock.close()

    def cleanup(self) -> None:
        try:
            shutil.rmtree(self._stage)
        except FileNotFoundError:
            pass
        except OSError:
            logger.warning("清理本次制图暂存目录失败 target=%s", self._stage.name, exc_info=True)
        finally:
            self.release()


def _batch_stage(storage_root: Path, result_id: int, batch_id: str) -> Path:
    batch_key = sha256(batch_id.encode()).hexdigest()[:32]
    return storage_root / f".{result_id}.{batch_key}.tmp"


def discard_mapping_stage(storage_root: Path, result_id: int, batch_id: str) -> None:
    stage = _batch_stage(storage_root, result_id, batch_id)
    if stage.exists():
        with classification_result_lock(storage_root / str(result_id), timeout_seconds=0.2):
            try:
                shutil.rmtree(stage)
            except FileNotFoundError:
                pass


def prepare_change_artifacts(
    storage_root: Path,
    result_id: int,
    result: TransitionMatrixResult,
    *,
    source_paths: tuple[str | Path, ...],
    source_version: dict,
    batch_id: str,
    metadata: dict | None = None,
    checkpoint: Callable[[], None] | None = None,
    verify_only: bool = False,
) -> PreparedChangeArtifacts:
    """Reattach completed files and verify the original sources before building missing parts."""
    directory = storage_root / str(result_id)
    stage = _batch_stage(storage_root, result_id, batch_id)
    lock = ExitStack()
    lock.enter_context(classification_result_lock(directory, timeout_seconds=0.2))
    prepared = PreparedChangeArtifacts(directory, stage, [], {}, lock)
    try:
        if checkpoint is not None:
            checkpoint()
        if metadata is not None and (
            "source_version" in metadata and metadata["source_version"] != source_version
        ):
            raise InvalidChangeArtifacts("两期识别结果已变更，无法继续生成原变化图")
        if not verify_only:
            stage.mkdir(exist_ok=True)
            for leftover in stage.glob("*.part"):
                leftover.unlink()
        paths = tuple(Path(source) for source in source_paths)
        with _open_sources(paths, source_version, checkpoint) as sources:
            _prepare_files(prepared, result, sources, source_version, metadata, checkpoint, verify_only)
        if checkpoint is not None:
            checkpoint()
        return prepared
    except BaseException:
        prepared.cleanup()
        raise


@contextmanager
def _open_sources(paths: tuple[Path, ...], version: dict, checkpoint: Callable[[], None] | None) -> Iterator[tuple]:
    names = ("前期分类栅格", "前期有效掩膜", "后期分类栅格", "后期有效掩膜")
    with ExitStack() as stack:
        try:
            sources = stack.enter_context(open_classification_sources(paths))
        except (OSError, rasterio.errors.RasterioError) as exc:
            missing = [name for path, name in zip(paths, names, strict=True) if not path.exists()]
            if missing:
                raise InvalidChangeArtifacts("原两期识别文件缺失", *missing) from exc
            raise UnverifiedChangeArtifacts("暂不能读取原两期识别文件", *names) from exc
        expected = version.get("file_signatures")
        if expected is not None:
            changed = []
            for path, name, signature in zip(paths, names, expected, strict=True):
                if checkpoint is not None:
                    checkpoint()
                try:
                    if asdict(FileIdentity.from_path(path)) != signature:
                        changed.append(name)
                except FileNotFoundError as exc:
                    raise InvalidChangeArtifacts(f"缺少{name}", name) from exc
                except OSError as exc:
                    raise UnverifiedChangeArtifacts(f"暂不能读取{name}", name) from exc
            if changed:
                raise InvalidChangeArtifacts("原两期识别文件已变更，无法继续生成原变化图", *changed)
        yield sources


def _prepare_files(prepared, result, sources, source_version, previous, checkpoint, verify_only):
    verified = (
        previous if previous is not None
        and previous.get("verification_version") == VERIFICATION_VERSION
        and previous.get("source_version") == source_version else {}
    )
    counts = result.transition_pixel_counts
    if verified and verified.get("transition_pixel_counts") != counts:
        raise InvalidChangeArtifacts("两期识别文件的转移像元数与已保存统计不一致", "transition.tif")
    metadata = artifact_layout_metadata(result, *artifact_preview_size(result.grid.width, result.grid.height))
    metadata.update(verification_version=VERIFICATION_VERSION, source_version=source_version,
                    transition_pixel_counts=counts)
    if previous is not None:
        metadata["vector_source_metadata"] = vector_source_artifact_metadata(previous)

    transition = _prepare_file(
        prepared, metadata, verified, "transition_geotiff", checkpoint, verify_only,
        verify=lambda path: transition_raster_matches(path, result, sources, checkpoint),
        build=lambda path: write_transition_raster(path, result, sources, checkpoint),
    )
    # Derive the expected thumbnail only if its saved digest is absent or no longer matches.
    with ExitStack() as opened:
        visualization = None

        def expected_visualization():
            nonlocal visualization
            if visualization is None:
                visualization = opened.enter_context(render_artifact_visualization(transition))
            return visualization

        _prepare_file(
            prepared, metadata, verified, "visualization_png", checkpoint, verify_only,
            verify=lambda path: _visualization_matches(path, expected_visualization()),
            build=lambda path: expected_visualization().save(path, format="PNG", optimize=True),
        )
    legend = build_result_legend(result)
    _prepare_file(
        prepared, metadata, verified, "legend", checkpoint, verify_only,
        verify=lambda path: _legend_matches(path, legend),
        build=lambda path: path.write_text(json.dumps(legend, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"),
    )
    prepared._metadata = metadata


def _prepare_file(prepared, metadata, verified, kind, checkpoint, verify_only, *, verify, build) -> Path:
    filename = ARTIFACT_FILES[kind][0]
    target = prepared._directory / filename
    staged = prepared._stage / filename
    for candidate in (target,) if verify_only else (target, staged):
        content = _file_integrity(candidate, checkpoint)
        trusted = verified.get(kind, {}).get("sha256") if candidate == target else None
        if content is not None and (content["sha256"] == trusted or verify(candidate)):
            metadata[kind].update(content)
            if candidate == staged:
                prepared._files.append(filename)
            elif staged.exists() and not verify_only:
                staged.unlink()
            return candidate
    if verify_only:
        raise InvalidChangeArtifacts("旧变化图的文件缺失或校验失败，暂不能确认来源", filename)

    partial = staged.with_suffix(staged.suffix + ".part")
    if checkpoint is not None:
        checkpoint()
    build(partial)
    if kind != "transition_geotiff" and not verify(partial):
        raise InvalidChangeArtifacts(f"制图文件 {filename} 写入后校验失败", filename)
    content = _file_integrity(partial, checkpoint)
    if content is None:
        raise InvalidChangeArtifacts(f"制图文件 {filename} 写入后未保留", filename)
    partial.replace(staged)
    metadata[kind].update(content)
    prepared._files.append(filename)
    return staged


def _file_integrity(path: Path, checkpoint: Callable[[], None] | None) -> dict | None:
    digest = sha256()
    try:
        with path.open("rb") as stream:
            original = FileIdentity.from_stream(stream)
            while chunk := stream.read(8 * 1024 * 1024):
                if checkpoint is not None:
                    checkpoint()
                digest.update(chunk)
            if FileIdentity.from_stream(stream) != original or FileIdentity.from_path(path) != original:
                raise ContentChangedError()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise UnverifiedChangeArtifacts(f"暂不能核实制图文件 {path.name}", path.name) from exc
    return {"sha256": digest.hexdigest(), "size_bytes": original.size, "mtime_ns": original.mtime_ns}


def _visualization_matches(path: Path, image: Image.Image) -> bool:
    try:
        verify_artifact_visualization(path, image)
    except (InvalidChangeArtifacts, OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return False
    return True


def _legend_matches(path: Path, legend: dict) -> bool:
    try:
        verify_artifact_legend(path, legend)
    except (InvalidChangeArtifacts, ValueError):
        return False
    return True
