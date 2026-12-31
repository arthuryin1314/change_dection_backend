"""Verify and publish only the missing or corrupt raster of a saved binary result."""

from dataclasses import dataclass
from hashlib import blake2b
from math import isfinite
from pathlib import Path
import re
import shutil

from affine import Affine
from rasterio.crs import CRS
from rasterio.errors import CRSError, RasterioError

from models.binary_change_results import BinaryAreaSummary, BinaryArtifactMetadata
from services.binary_change.artifacts import (
    BinaryArtifactError, binary_artifact_path, binary_storage_root, check_binary_raster, inspect_binary_artifact,
    summarize_binary_areas,
)
from utils.content_hash import FileIdentity, resolve_stable_content_sha256


class BinaryRepairArtifactError(BinaryArtifactError):
    def __init__(self, code: str, message: str, comparison: dict | None = None):
        super().__init__(message)
        self.code = code
        self.comparison = comparison


def has_binary_repair_evidence(expected: BinaryArtifactMetadata | None, *, require_areas: bool = True) -> bool:
    if not isinstance(expected, dict) or not BinaryArtifactMetadata.__required_keys__ <= expected.keys():
        return False
    digest = expected["sha256"]
    width, height, valid = expected["width"], expected["height"], expected["valid_pixels"]
    transform = expected["transform"]
    if (not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None
            or not all(type(value) is int for value in (width, height, valid))
            or width <= 0 or height <= 0 or not 0 < valid <= width * height or expected["nodata"] != 255
            or not isinstance(expected["crs"], str) or not expected["crs"]
            or not isinstance(transform, list) or len(transform) not in (6, 9)
            or not all(isinstance(value, (int, float)) and isfinite(value) for value in transform)):
        return False
    try:
        CRS.from_user_input(expected["crs"])
    except CRSError:
        return False
    areas = expected.get("areas")
    if areas is None:
        return not require_areas
    return (isinstance(areas, dict) and BinaryAreaSummary.__required_keys__ <= areas.keys()
            and type(areas["changed_pixels"]) is int and 0 <= areas["changed_pixels"] <= valid
            and all(value is None or (isinstance(value, (int, float)) and isfinite(value))
                    for value in (areas["changed_area_m2"], areas["valid_area_m2"], areas["change_ratio"])))


def _stage_directory(root: Path, attempt_name: str) -> Path:
    if re.fullmatch(r"[a-zA-Z0-9-]+", attempt_name) is None:
        raise ValueError("非法二值成果修复暂存编号")
    return root / f".{attempt_name}.binary-repair"


def cleanup_binary_repair_stage(root: Path, attempt_name: str) -> None:
    _remove_stage(_stage_directory(root, attempt_name))


def _remove_stage(stage: Path) -> None:
    try:
        shutil.rmtree(stage)
    except FileNotFoundError:
        pass


def binary_target_signature(target: Path) -> tuple[int, ...] | None:
    if target.parent.is_symlink():
        raise BinaryRepairArtifactError("BINARY_REPAIR_RECHECK", "成果目录已改变，请重新核对")
    try:
        stat = target.lstat()
    except FileNotFoundError:
        return None
    return stat.st_dev, stat.st_ino, stat.st_mode, stat.st_size, stat.st_ctime_ns, stat.st_mtime_ns


def deletion_raster_signatures(result_ids: list[str]) -> list[int]:
    root = binary_storage_root()
    signatures = []
    for result_id in result_ids:
        try:
            identity = binary_target_signature(binary_artifact_path(root, result_id))
        except (OSError, BinaryRepairArtifactError):
            identity = None
        # Zero means no file identity could be observed. Keep batch preview claims compact.
        signature = 0
        if identity is not None:
            digest = blake2b(str(identity).encode(), digest_size=8).digest()
            signature = int.from_bytes(digest, "big") + 1
        signatures.append(signature)
    return signatures


@dataclass
class PreparedBinaryRepair:
    target: Path
    stage: Path
    target_signature: tuple[int, ...] | None
    target_available: bool
    staged_identity: FileIdentity
    comparison: dict

    def publish(self) -> bool:
        """Call with the result locked and its original metadata still current."""
        try:
            if (binary_target_signature(self.target) != self.target_signature
                    or FileIdentity.from_path(self.stage, follow_symlinks=False) != self.staged_identity):
                raise BinaryRepairArtifactError("BINARY_REPAIR_RECHECK", "成果文件已改变，请重新核对", self.comparison)
            if self.target_available:
                return False
            self.target.parent.mkdir(exist_ok=True)
            self.stage.replace(self.target)
        except OSError as error:
            raise BinaryRepairArtifactError("BINARY_REPAIR_RECHECK", "修复文件暂时无法读写，请重新核对",
                                            self.comparison) from error
        return True

    def cleanup(self) -> None:
        _remove_stage(self.stage.parent)


def prepare_binary_repair(
    source: Path, target: Path, *, attempt_name: str, expected: BinaryArtifactMetadata | None,
    report: dict | None = None,
) -> PreparedBinaryRepair:
    if expected is None or not has_binary_repair_evidence(expected, require_areas=report is not None):
        raise BinaryRepairArtifactError("BINARY_REPAIR_EVIDENCE_MISSING", "原成果缺少完整校验资料，无法确认修复一致性")
    signature = binary_target_signature(target)
    status = inspect_binary_artifact(target, expected).status
    if status not in {"available", "missing", "corrupt"} or binary_target_signature(target) != signature:
        raise BinaryRepairArtifactError("BINARY_REPAIR_RECHECK", "暂时无法确认成果缺损，请重新核对")

    stage = _stage_directory(target.parent.parent, attempt_name)
    _remove_stage(stage)
    stage.mkdir()
    staged = stage / target.name
    try:
        if source.is_symlink() or not source.is_file():
            raise BinaryRepairArtifactError("BINARY_REPAIR_RECHECK", "候选栅格无法读取，请重新核对")
        shutil.copyfile(source, staged)
        digest, identity = resolve_stable_content_sha256(staged, follow_symlinks=False)
        spatial_match, statistics_match = _compare_binary_repair(staged, digest, expected, report)
        comparison = {
            "source": "inference" if report is not None else "copy",
            "method": "sha256_all_bytes", "expected_sha256": expected["sha256"], "actual_sha256": digest,
            "bytes_match": digest == expected["sha256"], "spatial_match": spatial_match,
            "statistics_match": statistics_match,
        }
        # An exact saved copy can restore legacy output even if those older rows never stored statistics.
        statistics_verified = statistics_match is True or (report is None and statistics_match is None)
        if not (comparison["bytes_match"] and spatial_match and statistics_verified):
            raise BinaryRepairArtifactError("BINARY_REPAIR_MISMATCH", "候选栅格与原成果不一致，已保留原历史", comparison)
        return PreparedBinaryRepair(target, staged, signature, status == "available", identity, comparison)
    except BaseException:
        _remove_stage(stage)
        raise


def _compare_binary_repair(
    path: Path, digest: str, expected: BinaryArtifactMetadata, report: dict | None,
) -> tuple[bool, bool | None]:
    try:
        check_binary_raster(path, expected)
    except (RasterioError, ValueError):
        return False, None
    # The runtime already validated the report against the candidate raster and its valid pixels.
    spatial_match = report is None or (
        tuple(report["shape"]) == (expected["height"], expected["width"])
        and Affine(*report["transform"]) == Affine(*expected["transform"])
        and report["valid_pixels"] == expected["valid_pixels"]
    )
    try:
        areas = summarize_binary_areas(path, digest)
    except RasterioError:
        return spatial_match, False
    known_areas = expected.get("areas")
    if known_areas is not None:
        return spatial_match, areas == known_areas
    changed_pixels = expected.get("changed_pixels")
    return spatial_match, None if changed_pixels is None else areas["changed_pixels"] == changed_pixels
