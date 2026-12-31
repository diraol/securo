"""The transaction detail a caller sees and the strong validator for its bytes."""

import re
from dataclasses import dataclass
from decimal import Decimal
from hashlib import sha256

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.currency import normalize_currency_code
from app.core.money import as_stored_amount
from app.core.workspace_context import WorkspaceContext, resolve_workspace
from app.models.transaction import Transaction
from app.models.user import User
from app.models.workspace import Workspace, WorkspaceMember
from app.schemas.transaction import TransactionRead
from app.services.asset_income_service import links_for
from app.services.module_service import ModuleId, resolve_modules
from app.services.viewer_currency import viewer_currency


async def _attach_asset_links(session, ctx, items: list) -> None:
    """Name the holdings each credit on this page pays out for (#2457).

    One query for the page, and none unless the workspace has the assets
    module: the chip belongs to that module, and the transaction core reads
    nothing from it. Nor for an access token without the assets scope: the
    chip names the token's holdings. The guards that keep a linked credit consistent
    (`asset_income_service.check_edit`, the transfer refusals) run whatever
    the module state, since a module turned off keeps its data.
    """
    if (
        not items
        or ModuleId.ASSETS.value not in resolve_modules(ctx.workspace)
        or not ctx.token_grants("assets:read")
    ):
        return
    found = await links_for(session, ctx.workspace.id, [item.id for item in items])
    for item in items:
        item.asset_links = found.get(item.id)


def _tag_fx_fallback(tx: TransactionRead, primary_currency: str) -> TransactionRead:
    """Set fx_fallback=True when a cross-currency tx isn't backed by a real rate.

    Covers both the legacy 1:1 fallback rate and rows left unconverted (NULL)
    because no rate was available at stamp time (issue #353). The UI uses this
    to warn the user and offer a manual rate.
    """
    if tx.currency != primary_currency and (
        tx.amount_primary is None
        or tx.fx_rate_used is None
        or tx.fx_rate_used == 1.0
    ):
        tx.fx_fallback = True
    return tx


async def _in_viewer_currency(
    session: AsyncSession, primary_currency: str, items: list[TransactionRead]
) -> list[TransactionRead]:
    """Show each row's stamp in the viewer's currency (#269).

    `amount_primary` is in the display currency of the row's owner; a row
    another member of a shared workspace created can be stamped in theirs.
    Those are converted at the row's date, with the rates and rounding the
    list footer and the dashboard use, so the rows add up to the totals.
    Only the response objects change; the stored stamp stays the owner's.
    """
    viewer = await viewer_currency(session, primary_currency)
    if not viewer.has_foreign_owners:
        return items
    await viewer.load_stamps(session, (item.user_id for item in items))
    for item in items:
        stamp = await viewer.stamp_currency(session, item.user_id)
        if stamp == viewer.currency:
            continue
        own_amount = (
            normalize_currency_code(item.currency) == viewer.currency
            and item.amount_primary is not None
        )
        if not own_amount:
            # Judged on the stored stamp, in its owner's currency: converting
            # a legacy 1:1 stamp scales it and rewrites `fx_rate_used`, which
            # would hide the warning. A row read as its own amount needs no
            # rate, so it carries no warning.
            _tag_fx_fallback(item, stamp)
        ratio = await viewer.ratio(session, item.user_id, item.date)
        converted = await viewer.convert(
            session, item.user_id, item.amount_primary, item.date,
            currency=item.currency, amount=item.amount,
        )
        if item.reimbursed_part_primary is not None and item.amount_primary:
            # At the rate the row itself is read at.
            item.reimbursed_part_primary = (
                as_stored_amount(
                    item.reimbursed_part_primary
                    * abs(converted / Decimal(str(item.amount_primary)))
                )
                if converted is not None
                else None
            )
        if (
            item.matched_amount_primary is not None
            and item.amount_primary
            and converted is not None
            and not own_amount
        ):
            # At the rate the row itself is read at too, so an excess lands
            # on the card's cents: USD 1.01 read as BRL 4.55 at 4.5.
            item.matched_amount_primary = as_stored_amount(
                Decimal(str(item.matched_amount_primary))
                * abs(converted / Decimal(str(item.amount_primary)))
            )
        else:
            item.matched_amount_primary = await viewer.convert(
                session, item.user_id, item.matched_amount_primary, item.date,
                currency=item.currency, amount=item.matched_amount,
            )
        item.amount_primary = float(converted) if converted is not None else None
        if item.amount_primary is not None and item.amount:
            item.fx_rate_used = float(
                abs(Decimal(str(item.amount_primary)) / Decimal(str(item.amount)))
            )
        elif item.fx_rate_used is not None:
            item.fx_rate_used = float(Decimal(str(item.fx_rate_used)) * ratio)
    return items


async def read_all_in_viewer_currency(
    session: AsyncSession, ctx: WorkspaceContext, rows
) -> list[TransactionRead]:
    """Rows as the list shows them: stamps in the viewer's currency, then
    tagged, with the holdings a credit pays out for. Every response the
    transaction dialog can open must read like this; it sends
    `amount_primary` back as it got it (#440)."""
    primary_currency = ctx.user.primary_currency
    items = [TransactionRead.model_validate(tx, from_attributes=True) for tx in rows]
    await _attach_asset_links(session, ctx, items)
    viewer = await viewer_currency(session, primary_currency)
    # The warning is judged on each row as it was stored, in its owner's
    # currency: a converted row's rate is rewritten, and a 1.0 it lands on
    # by chance is not the legacy fallback.
    await viewer.load_stamps(session, (item.user_id for item in items))
    converted = {
        item.id for item in items
        if await viewer.stamp_currency(session, item.user_id) != viewer.currency
    }
    for item in items:
        if item.id not in converted:
            _tag_fx_fallback(item, primary_currency)
    return await _in_viewer_currency(session, primary_currency, items)


async def read_in_viewer_currency(
    session: AsyncSession, ctx: WorkspaceContext, tx
) -> TransactionRead:
    return (await read_all_in_viewer_currency(session, ctx, [tx]))[0]


@dataclass(frozen=True)
class Detail:
    body: bytes
    etag: str


async def render(
    session: AsyncSession, ctx: WorkspaceContext, tx: Transaction, generation: int
) -> Detail:
    """Build once for both GET and the check inside a locked write."""
    item = await read_in_viewer_currency(session, ctx, tx)
    body = item.model_dump_json().encode()
    digest = sha256(f"{generation}:{ctx.user.primary_currency}:".encode() + body)
    # Explicitly choosing the displayed category can change what unlink
    # restores without changing any visible field. Invalidate the old tag.
    pair = getattr(tx, "transfer_category_pair_id", None)
    if pair is not None:
        previous = getattr(tx, "transfer_category_previous_id", None)
        assigned = getattr(tx, "transfer_category_assigned_id", None)
        digest.update(f":undo:{pair}:{previous}:{assigned}".encode())
    return Detail(body, f'"{digest.hexdigest()}"')


class TransactionStale(Exception):
    """The current detail does not satisfy If-Match."""


class TransactionCascade(Exception):
    """One validator cannot authorize changes to other rows."""

    def __init__(self) -> None:
        super().__init__("A conditional write can only change one transaction")


# RFC 9110 entity tags are opaque. Commas inside the quotes belong to the
# tag, and a backslash is an ordinary character rather than an escape.
_TAG = re.compile(r'[ 	]*(?:(W/)?"([!#-~-ÿ]*)")?[ 	]*(?:,|$)')


def _matches(value: str, etag: str) -> bool:
    if value.strip(" 	") == "*":
        return True
    matched = False
    pos = 0
    while pos < len(value):
        token = _TAG.match(value, pos)
        if token is None:
            return False
        if token[1] is None and token[2] == etag[1:-1]:
            matched = True
        pos = token.end()
    return matched


@dataclass(frozen=True)
class IfMatch:
    ctx: WorkspaceContext
    values: list[str]

    async def check(self, session: AsyncSession, tx: Transaction, generation: int) -> None:
        if self.ctx.id != tx.workspace_id or not self.ctx.token_grants("transactions:write"):
            raise PermissionError("Workspace access denied")
        # The request may have waited behind a restore, a currency switch
        # or a membership change. Re-resolve against the current objects,
        # preserving the token's narrower view of the transaction.
        user = await session.get(User, self.ctx.user_id, populate_existing=True)
        if user is None or not user.is_active:
            raise PermissionError("Account access denied")
        await session.get(Workspace, self.ctx.id, populate_existing=True)
        if self.ctx.member.id is not None:
            await session.get(WorkspaceMember, self.ctx.member.id, populate_existing=True)
        ctx = await resolve_workspace(str(self.ctx.id), user, session)
        ctx.token_scopes = self.ctx.token_scopes
        ctx.require_write()
        value = ",".join(self.values)
        if value.strip(" 	") == "*":
            return
        detail = await render(session, ctx, tx, generation)
        if not _matches(value, detail.etag):
            raise TransactionStale("The transaction changed. Read it again before editing.")
