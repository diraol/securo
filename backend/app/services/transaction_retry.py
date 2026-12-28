"""Serialize creates with the same key until commit or rollback."""
import asyncio
import hashlib
import json
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.transaction import TransactionCreateReceipt as Receipt
from app.schemas.transaction import TransactionCreate


class KeyConflict(Exception):
    pass


class KeyBusy(Exception):
    pass


def _canonical(value: object) -> str:
    if isinstance(value, Decimal):
        if not value:
            return "0"
        raw = format(value, "f")
        return raw.rstrip("0").rstrip(".") if "." in raw else raw
    return str(value)


async def claim(session: AsyncSession, workspace_id: uuid.UUID, key: str,
                data: TransactionCreate) -> Receipt:
    digest = hashlib.sha256(key.encode()).hexdigest()
    payload = json.dumps(data.model_dump(), sort_keys=True, default=_canonical)
    fingerprint = hashlib.sha256(payload.encode()).hexdigest()
    if session.get_bind().dialect.name == "postgresql":
        # Transaction-scoped advisory lock also covers the absence of a row.
        token = hashlib.sha256(f"transaction-create:{workspace_id}:{digest}".encode()).digest()
        lock_id = int.from_bytes(token[:8], signed=True)
        deadline = asyncio.get_running_loop().time() + 2
        while not await session.scalar(select(func.pg_try_advisory_xact_lock(lock_id))):
            if asyncio.get_running_loop().time() >= deadline:
                raise KeyBusy
            await asyncio.sleep(0.05)

    now = datetime.now(timezone.utc)
    await session.execute(delete(Receipt).where(
        Receipt.workspace_id == workspace_id, Receipt.expires_at <= now
    ).execution_options(synchronize_session=False))
    prior = await session.scalar(select(Receipt).where(
        Receipt.workspace_id == workspace_id, Receipt.key_digest == digest
    ))
    if prior is not None:
        if prior.fingerprint != fingerprint:
            raise KeyConflict
        return prior
    return Receipt(workspace_id=workspace_id, key_digest=digest, fingerprint=fingerprint)


def finish(session: AsyncSession, receipt: Receipt, transaction_id: uuid.UUID) -> None:
    receipt.transaction_id = transaction_id
    receipt.expires_at = datetime.now(timezone.utc) + timedelta(hours=24)
    session.add(receipt)
