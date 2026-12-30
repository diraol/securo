import uuid

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_async_session
from app.core.workspace_context import WorkspaceContext, current_workspace, current_writable_workspace
from app.schemas.statement_checkpoint import Checkpoint, Comparison, Confirmation, Statement
from app.services import statement_checkpoint_service

router = APIRouter(prefix="/api/statement-checkpoints", tags=["statement checkpoints"])


@router.get("/{account_id}/preview")
async def preview(
    account_id: uuid.UUID,
    statement: Statement = Query(),
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
) -> Comparison:
    return await statement_checkpoint_service.compare(session, ctx, account_id, statement)


@router.post("/{account_id}", status_code=201)
async def confirm(
    account_id: uuid.UUID,
    request: Confirmation,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
) -> Checkpoint:
    return await statement_checkpoint_service.confirm(session, ctx, account_id, request)


@router.get("/{account_id}")
async def history(
    account_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
) -> list[Checkpoint]:
    return await statement_checkpoint_service.history(session, ctx, account_id)
