import asyncio

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.core.row_security import workspace_makers
from app.services import transaction_retry
from app.worker import celery_app


def _make_session_maker():
    engine = create_async_engine(get_settings().database_url)
    return engine, async_sessionmaker(engine)


async def _purge_expired_receipts() -> None:
    engine, session_maker = _make_session_maker()
    try:
        for maker in await workspace_makers(session_maker):
            async with maker() as session:
                await transaction_retry.purge_expired(session)
    finally:
        await engine.dispose()


@celery_app.task(name="app.tasks.transaction_tasks.purge_expired_receipts")
def purge_expired_receipts() -> None:
    asyncio.run(_purge_expired_receipts())
