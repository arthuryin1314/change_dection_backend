from sqlalchemy.ext.asyncio import AsyncSession

from crud.exports.account_closure import account_work, current_task_ids_for_results
from services.exports import downloads, legacy_pdf
from services.exports.change_zip_requests import delivery as zip_delivery
from services.resource.downloads import account_transfers


async def account_closure_blockers(db: AsyncSession, user_id: int) -> dict[str, list[str | int]]:
    downloads_by_kind = {
        "vector_export": downloads.vector.active_downloads(),
        "pdf_report": downloads.pdf.active_downloads(),
        "change_zip": zip_delivery.active_downloads(),
    }
    blockers: dict[str, list[str | int]] = {}
    result_transfers = account_transfers(user_id)
    task_ids = await current_task_ids_for_results(db, user_id, set(result_transfers))
    transfers: list[str | int] = [task_ids.get((kind, result_id), f"{kind}:{result_id}")
                                  for kind, result_id in result_transfers]
    for kind, export_id, task_id, generating in await account_work(db, user_id, downloads_by_kind):
        if generating:
            blockers.setdefault(kind, []).append(task_id)
        transfers.extend([task_id] * downloads_by_kind[kind][export_id])
    legacy_ids = legacy_pdf.account_generation_ids(user_id)
    if legacy_ids:
        blockers.setdefault("pdf_report", []).extend(f"legacy:{generation_id}" for generation_id in legacy_ids)
    if transfers:
        blockers["download_transfer"] = transfers
    return blockers
