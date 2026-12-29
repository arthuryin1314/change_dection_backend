import argparse
import asyncio
from pathlib import Path
import sys

from dotenv import load_dotenv
from sqlalchemy import select


load_dotenv()
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

async def backfill(user_id: int | None = None) -> tuple[int, int]:
    from config.db_config import AsyncSessionLocal
    from crud.image.records import get_image_by_id
    from models.images import Image
    import models.users  # noqa: F401  # register user_info for ORM foreign keys
    from services.image.content import current_version, verify_image

    statement = select(Image.id, Image.user_id).order_by(Image.id)
    if user_id is not None:
        statement = statement.where(Image.user_id == user_id)
    async with AsyncSessionLocal() as session:
        candidates = (await session.execute(statement)).all()

    verified_count = 0
    pending_count = 0
    for image_id, owner_id in candidates:
        async with AsyncSessionLocal() as session:
            image = await get_image_by_id(session, image_id, owner_id)
            if image is None:
                continue
            image = await verify_image(session, image, owner_id)
            if image is not None and current_version(image) is not None:
                verified_count += 1
            elif image is not None:
                pending_count += 1
                print(f"待核对影像 {image_id}")
    return verified_count, pending_count


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="核验影像原件和适用掩膜，回填已核验内容版本")
    parser.add_argument("--user-id", type=int, help="只核验这个账号的影像")
    args = parser.parse_args()
    verified, pending = asyncio.run(backfill(args.user_id))
    print(f"已核验 {verified} 条，待核对 {pending} 条")
