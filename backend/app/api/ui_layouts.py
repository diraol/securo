"""How someone arranged their dashboard, reports and transaction list, per workspace.

Personal: any member can arrange their own view, a viewer included, and
nobody else's. Access tokens can't reach these routes.
"""
from fastapi import APIRouter, Depends, status
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_async_session
from app.core.workspace_context import WorkspaceContext, current_workspace
from app.models.ui_layout import UiLayout
from app.schemas.ui_layout import LayoutItem, LayoutsRead, LayoutWrite, Surface, TransferGrouping, TransferVisibility

router = APIRouter(prefix="/api/ui/layouts", tags=["ui"])
TRANSFER_VISIBILITY = "transfer-visibility"
TRANSFER_GROUPING = "transfer-grouping"


def _mine(ctx: WorkspaceContext):
    return (UiLayout.user_id == ctx.user_id) & (UiLayout.workspace_id == ctx.id)


@router.get("", response_model=LayoutsRead)
async def get_layouts(
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    layouts = select(UiLayout).where(_mine(ctx), UiLayout.surface.in_(("dashboard", "reports")))
    rows = (await session.execute(layouts)).scalars().all()
    return LayoutsRead(**{row.surface: [LayoutItem(**item) for item in row.items] for row in rows})


@router.put("/{surface}", response_model=list[LayoutItem])
async def save_layout(
    surface: Surface,
    body: LayoutWrite,
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    await _save(ctx, session, surface, [item.model_dump(exclude_none=True) for item in body.items])
    return body.items


@router.get("/transactions/transfer-visibility", response_model=TransferVisibility)
async def get_transfer_visibility(
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    row = (
        await session.execute(select(UiLayout).where(_mine(ctx), UiLayout.surface == TRANSFER_VISIBILITY))
    ).scalar_one_or_none()
    return TransferVisibility(visibility=row.items[0]["id"] if row else "normal")


@router.put("/transactions/transfer-visibility", response_model=TransferVisibility)
async def save_transfer_visibility(
    body: TransferVisibility,
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    await _save(ctx, session, TRANSFER_VISIBILITY, [{"id": body.visibility}])
    return body


@router.get("/transactions/transfer-grouping", response_model=TransferGrouping)
async def get_transfer_grouping(
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    row = (
        await session.execute(select(UiLayout).where(_mine(ctx), UiLayout.surface == TRANSFER_GROUPING))
    ).scalar_one_or_none()
    return TransferGrouping(collapse=bool(row and row.items[0]["id"] == "collapsed"))


@router.put("/transactions/transfer-grouping", response_model=TransferGrouping)
async def save_transfer_grouping(
    body: TransferGrouping,
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    await _save(ctx, session, TRANSFER_GROUPING, [{"id": "collapsed" if body.collapse else "expanded"}])
    return body


async def _save(ctx: WorkspaceContext, session: AsyncSession, surface: str, items: list[dict]) -> None:
    row = (
        await session.execute(select(UiLayout).where(_mine(ctx), UiLayout.surface == surface).with_for_update())
    ).scalar_one_or_none()
    if row is not None:
        row.items = items
        await session.commit()
        return
    session.add(UiLayout(user_id=ctx.user_id, workspace_id=ctx.id, surface=surface, items=items))
    try:
        await session.commit()
    except IntegrityError:
        # Another tab saved the first arrangement at the same moment: the last write wins.
        await session.rollback()
        await session.execute(update(UiLayout).where(_mine(ctx), UiLayout.surface == surface).values(items=items))
        await session.commit()


@router.delete("/{surface}", status_code=status.HTTP_204_NO_CONTENT)
async def reset_layout(
    surface: Surface,
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """Back to Securo's default arrangement."""
    await session.execute(delete(UiLayout).where(_mine(ctx), UiLayout.surface == surface))
    await session.commit()
