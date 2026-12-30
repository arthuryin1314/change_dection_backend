from datetime import datetime

from crud.exports.records import EXPIRED_REASON
from models.exports import VectorExport
from schemas.exports.contracts import ExportItem


def to_item(export: VectorExport, observed_at: datetime) -> ExportItem:
    status, reason = export.status, export.reason
    if status == "ready":
        assert export.expires_at is not None
        if export.expires_at <= observed_at:
            status, reason = "expired", EXPIRED_REASON
    return ExportItem(
        id=export.id, source=export.source, result_id=export.result_id, format=export.format,
        status=status, expires_at=export.expires_at, size_bytes=export.size_bytes, reason=reason,
    )
