"""Serialize creates with the same key until commit or rollback."""
import asyncio
import hashlib
import json
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.row_security import in_session_workspace
from app.models.transaction import TransactionCreateReceipt as Receipt
from app.schemas.transaction import TransactionCreate

_LOCK_WAIT_SECONDS = 2


class KeyConflict(Exception):
    pass


class KeyBusy(Exception):
    pass


def _canonical(value: object) -> str:
    if isinstance(value, Decimal):
        if not value:
            return "0"
        # Strip trailing zeroes without rounding or expanding large exponents.
        sign, digits, exponent = value.as_tuple()
        coefficient = "".join(map(str, digits))
        trimmed = coefficient.rstrip("0")
        return f"{'-' if sign else ''}{trimmed}e{int(exponent) + len(coefficient) - len(trimmed)}"
    return str(value)


def _restore_lock(workspace_id: uuid.UUID) -> tuple[int, int]:
    # PostgreSQL keeps the two-int advisory lock space separate from bigint
    # key locks. All keyed requests take this lock first, shared with each
    # other, so a restore can exclude them without serializing unrelated keys.
    token = hashlib.sha256(f"transaction-restore:{workspace_id}".encode()).digest()
    return int.from_bytes(token[:4], signed=True), int.from_bytes(token[4:8], signed=True)


async def reset_for_restore(session: AsyncSession, workspace_id: uuid.UUID) -> None:
    """Hold the exclusive workspace lock through ledger replacement and commit."""
    if session.get_bind().dialect.name == "postgresql":
        await session.execute(select(func.pg_advisory_xact_lock(*_restore_lock(workspace_id))))
    await session.execute(delete(Receipt).where(Receipt.workspace_id == workspace_id))


async def _lock_create(session: AsyncSession, workspace_id: uuid.UUID, digest: str) -> None:
    # The key lock also covers the absence of a receipt row.
    token = hashlib.sha256(f"transaction-create:{workspace_id}:{digest}".encode()).digest()
    lock_id = int.from_bytes(token[:8], signed=True)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _LOCK_WAIT_SECONDS
    for lock in (
        func.pg_try_advisory_xact_lock_shared(*_restore_lock(workspace_id)),
        func.pg_try_advisory_xact_lock(lock_id),
    ):
        while not await session.scalar(select(lock)):
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise KeyBusy
            await asyncio.sleep(min(0.05, remaining))


async def claim(session: AsyncSession, workspace_id: uuid.UUID, key: str,
                data: TransactionCreate) -> Receipt:
    digest = hashlib.sha256(key.encode()).hexdigest()
    values = data.model_dump()
    values["status"] = data.status or "posted"
    values["is_paid"] = data.is_paid or False
    payload = json.dumps(values, sort_keys=True, default=_canonical)
    fingerprint = hashlib.sha256(payload.encode()).hexdigest()
    if session.get_bind().dialect.name == "postgresql":
        await _lock_create(session, workspace_id, digest)

    now = datetime.now(timezone.utc)
    scope = (Receipt.workspace_id == workspace_id, Receipt.key_digest == digest)
    prior = await session.scalar(select(Receipt).where(*scope, Receipt.expires_at > now))
    if prior is not None:
        if prior.fingerprint != fingerprint:
            raise KeyConflict
        return prior
    # Reuse is immediate even if the hourly cleanup has yet to run.
    await session.execute(delete(Receipt).where(*scope, Receipt.expires_at <= now))
    return Receipt(workspace_id=workspace_id, key_digest=digest, fingerprint=fingerprint)


def finish(session: AsyncSession, receipt: Receipt, transaction_id: uuid.UUID) -> None:
    receipt.transaction_id = transaction_id
    receipt.expires_at = datetime.now(timezone.utc) + timedelta(hours=24)
    session.add(receipt)


async def purge_expired(session: AsyncSession) -> None:
    await session.execute(
        delete(Receipt).where(
            in_session_workspace(session, Receipt.workspace_id),
            Receipt.expires_at <= datetime.now(timezone.utc),
        )
    )
    await session.commit()
