from dataclasses import dataclass
from pathlib import Path

from models.change_results import ChangeResult
from schemas.change.status import SUCCEEDED
from services.change.artifact_access import check_mapping_access, readable_artifact_path
from services.change.artifacts import ARTIFACT_FILES, ARTIFACT_VERSION, resolve_saved_artifact
from services.change.errors import ChangeResultError
from services.exports.sources import fingerprint
from utils.gis.classification_storage import RasterGrid, saved_raster_grid


def artifact_path(row, artifact_name: str) -> tuple[Path, str]:
    for kind, (filename, media_type) in ARTIFACT_FILES.items():
        if filename == artifact_name:
            grid = saved_raster_grid(row) if kind == "transition_geotiff" else None
            return readable_artifact_path(row.id, row.artifact_metadata, kind, grid), media_type
    raise ChangeResultError(404, "找不到所选成果，请返回任务结果查看可用文件")


@dataclass(frozen=True)
class ChangeZipSource:
    result_id: int
    metadata: dict
    grid: RasterGrid | None

    def files(self, *, verify: bool) -> dict[str, Path]:
        paths = {}
        missing = []
        for kind, (filename, _) in ARTIFACT_FILES.items():
            try:
                if verify:
                    paths[filename] = readable_artifact_path(self.result_id, self.metadata, kind, self.grid, verify_all=True)
                else:
                    paths[filename] = resolve_saved_artifact(self.result_id, self.metadata, kind)
            except ChangeResultError:
                missing.append(filename)
        if missing:
            names = "、".join(missing)
            raise ChangeResultError(404, f"成果缺少可用文件（{names}），无法打包 ZIP。还可以单独下载完好的文件。", {
                "error_code": "ARTIFACT_UNAVAILABLE", "status": SUCCEEDED, "result_id": self.result_id,
                "missing_items": missing, "actions": ["check_result"],
            })
        if self.metadata.get("artifact_version") != ARTIFACT_VERSION:
            raise ChangeResultError(404, "无法核实这条历史记录的成果版本，暂时不能打包 ZIP。", {
                "error_code": "CHANGE_MAPPING_UNVERIFIED", "result_id": self.result_id,
            })
        return paths

    def saved_hashes(self) -> dict[str, str]:
        return {filename: self.metadata[kind]["sha256"] for kind, (filename, _) in ARTIFACT_FILES.items()
                if self.metadata[kind].get("sha256") is not None}


def zip_source_key(row: ChangeResult) -> str:
    return fingerprint(row.analysis_identity_sha256, row.artifact_metadata, row.calculated_at.isoformat() if row.calculated_at else None,
                       row.crs, row.transform, row.raster_width, row.raster_height)


def zip_source(row: ChangeResult) -> ChangeZipSource:
    check_mapping_access(row, "zip")
    metadata: dict = row.artifact_metadata if isinstance(row.artifact_metadata, dict) else {}
    return ChangeZipSource(row.id, metadata, saved_raster_grid(row))
