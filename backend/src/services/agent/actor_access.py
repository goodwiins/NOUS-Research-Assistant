"""Live account checks for detached agent workers."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.user import User


async def is_live_agent_actor(
    db: AsyncSession, user_id: UUID, *, lock_for_write: bool = False
) -> bool:
    """Check committed account state; lock writes against account cleanup.

    A request's User object may outlive its authentication session. For a
    message write, FOR SHARE holds the row until that write commits so cleanup
    cannot commit a tombstone between the check and the message commit.
    """
    statement = select(User.id).where(
        User.id == user_id,
        User.is_active.is_(True),
        User.is_deleted.is_(False),
    )
    if lock_for_write:
        statement = statement.with_for_update(read=True)
    return (await db.execute(statement)).scalar_one_or_none() is not None
