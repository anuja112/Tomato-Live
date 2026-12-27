import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models import User
from app.security import hash_password


async def seed_admin(db: AsyncSession) -> None:
    settings = get_settings()
    result = await db.execute(select(User).where(User.email == settings.admin_email.lower()))
    if result.scalar_one_or_none():
        return
    db.add(
        User(
            id=str(uuid.uuid4()),
            email=settings.admin_email.lower(),
            password_hash=hash_password(settings.admin_password),
            role="admin",
            name="Admin",
        )
    )
    await db.commit()
