"""Booked statement balances, separate from the ordinary row importer.

Only a single unambiguous statement can propose an opening. A period and a
closing balance alone cannot establish coverage: the person must also confirm
that this is the complete booked statement when applying the proposal.
"""
import hashlib
import io
import json
import re
import uuid
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import jwt
from fastapi import HTTPException
from ofxparse.ofxparse import OfxPreprocessedFile
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.money import MAX_MONEY_AMOUNT, as_stored_amount
from app.core.workspace_context import resolve_workspace
from app.models.account import Account
from app.models.account_connection_link import AccountConnectionLink
from app.models.import_log import ImportLog
from app.models.transaction import Transaction
from app.models.user import User
from app.models.workspace import Workspace
from app.schemas.transaction import StatementOpening, StatementReview, TransactionImport
from app.services._query_filters import is_not_ignored, signed_amount_expr
from app.services.account_service import _opening_balance_values
from app.services.import_service import ParsedImportFile


class StaleOpening(ValueError):
    """The reviewed opening can no longer be applied safely."""


def _one(parent: ET.Element, path: str) -> ET.Element:
    matches = parent.findall(path)
    if len(matches) != 1:
        raise ValueError
    return matches[0]


def _text(parent: ET.Element, path: str) -> str:
    element = _one(parent, path)
    if len(element) or not element.text or not element.text.strip():
        raise ValueError
    return element.text.strip()


def _money(raw: str) -> Decimal:
    if not re.fullmatch(r"[+-]?[0-9]{1,13}(?:\.[0-9]{1,2})?", raw):
        raise ValueError
    return as_stored_amount(Decimal(raw))


def _ofx_day(raw: str, boundary: str | None = None) -> date:
    # Preserve the bank's printed calendar day, including with an offset.
    match = re.fullmatch(r"([0-9]{8})([0-9]{6})?(?:\.\d+)?(?:\[[+-]?\d+(?:\.\d+)?(?::\w+)?\])?", raw)
    if not match or (boundary and match[2] and match[2] != boundary):
        raise ValueError
    return datetime.strptime(match[1] + (match[2] or "000000"), "%Y%m%d%H%M%S").date()


def _camt_day(raw: str, boundary: str) -> date:
    value = datetime.fromisoformat(raw)
    if value.strftime("%H:%M:%S") != boundary:
        raise ValueError
    return value.date()


def _camt_amount(element: ET.Element, currency: str) -> Decimal:
    if _one(element, "Amt").get("Ccy") != currency:
        raise ValueError
    amount = _money(_text(element, "Amt"))
    direction = _text(element, "CdtDbtInd")
    if amount < 0 or direction not in ("DBIT", "CRDT"):
        raise ValueError
    return -amount if direction == "DBIT" else amount


def _extract(content: bytes, parsed: ParsedImportFile) -> StatementOpening:
    if parsed.failed_rows or parsed.parse_error or not parsed.transactions:
        raise ValueError
    if parsed.detected_format == "ofx" and content.lstrip().startswith(b"OFXHEADER:100"):
        # OFX 1.x omits closing tags for leaf fields. Reuse the reader's
        # normalization, but validate the original FITIDs before any repairs.
        normalized = OfxPreprocessedFile(io.BytesIO(content))
        body = normalized.fh.read()
        if not isinstance(body, str):
            raise ValueError
        root = ET.fromstring(body[body.index("<OFX>"):])
    else:
        root = ET.fromstring(content)
    if any(element.tag.rsplit("}", 1)[-1] in {"MORE", "MORETRN", "MORETRNS", "NEXTTOKEN", "PAGINATION"}
           for element in root.iter()):
        raise ValueError
    opening = None
    movements: list[tuple[date, Decimal]] = []
    if parsed.detected_format == "ofx":
        if root.tag != "OFX" or len(root.findall(".//STMTRS")) != 1:
            raise ValueError
        response = _one(root, "BANKMSGSRSV1/STMTTRNRS")
        if _text(response, "STATUS/CODE") != "0":
            raise ValueError
        statement = _one(response, "STMTRS")
        _text(statement, "BANKACCTFROM/ACCTID")
        if _text(statement, "BANKACCTFROM/ACCTTYPE") not in ("CHECKING", "SAVINGS"):
            raise ValueError
        currency = _text(statement, "CURDEF")
        entries = _one(statement, "BANKTRANLIST")
        start = _ofx_day(_text(entries, "DTSTART"), "000000")
        end = _ofx_day(_text(entries, "DTEND"), "235959")
        ledger = _one(statement, "LEDGERBAL")
        closing = _money(_text(ledger, "BALAMT"))
        if _ofx_day(_text(ledger, "DTASOF"), "235959") != end:
            raise ValueError
        ids = set()
        for entry in entries.findall("STMTTRN"):
            identity = _text(entry, "FITID")
            if (identity in ids or identity.startswith("SYNTH-") or entry.find("CURRENCY") is not None
                    or entry.find("ORIGCURRENCY") is not None or entry.find("CORRECTFITID") is not None):
                raise ValueError
            ids.add(identity)
            movements.append((_ofx_day(_text(entry, "DTPOSTED")), _money(_text(entry, "TRNAMT"))))
        if len(root.findall(".//STMTTRN")) != len(movements) or [row.external_id for row in parsed.transactions] != [
            _text(entry, "FITID") for entry in entries.findall("STMTTRN")
        ]:
            raise ValueError
    else:
        if not re.fullmatch(r"\{urn:iso:std:iso:20022:tech:xsd:camt\.053\.\d+\.\d+\}Document", root.tag):
            raise ValueError
        namespace = root.tag.split("}")[0] + "}"
        for element in root.iter():
            if not element.tag.startswith(namespace):
                raise ValueError
            element.tag = element.tag.removeprefix(namespace)
        statement = _one(root, "BkToCstmrStmt/Stmt")
        if len(root.findall(".//Stmt")) != 1:
            raise ValueError
        for pagination in root.findall(".//MsgPgntn") + root.findall(".//StmtPgntn"):
            if _text(pagination, "PgNb") != "1" or _text(pagination, "LastPgInd") not in ("true", "1"):
                raise ValueError
        account = _one(statement, "Acct")
        identity = _one(account, "Id")
        if len(identity) != 1:
            raise ValueError
        _text(identity, "IBAN" if identity.find("IBAN") is not None else "Othr/Id")
        currency = _text(account, "Ccy")
        start = _camt_day(_text(statement, "FrToDt/FrDtTm"), "00:00:00")
        end = _camt_day(_text(statement, "FrToDt/ToDtTm"), "23:59:59")
        balances: dict[str, Decimal] = {}
        for balance in statement.findall("Bal"):
            kind = _text(balance, "Tp/CdOrPrtry/Cd")
            if kind in ("OPBD", "CLBD"):
                day = date.fromisoformat(_text(balance, "Dt/Dt"))
                if kind in balances or day != (start if kind == "OPBD" else end):
                    raise ValueError
                balances[kind] = _camt_amount(balance, currency)
        closing = balances["CLBD"]
        opening = balances.get("OPBD")
        references = set()
        for entry in statement.findall("Ntry"):
            if entry.find("NtryRef") is not None:
                reference = _text(entry, "NtryRef")
                if reference in references:
                    raise ValueError
                references.add(reference)
            status = _one(entry, "Sts")
            if _text(entry, "Sts/Cd" if len(status) else "Sts") != "BOOK":
                raise ValueError
            movements.append((date.fromisoformat(_text(entry, "BookgDt/Dt")), _camt_amount(entry, currency)))
        if len(root.findall(".//Ntry")) != len(movements):
            raise ValueError

    if not re.fullmatch(r"[A-Z]{3}", currency) or len(movements) != len(parsed.transactions):
        raise ValueError
    for (day, amount), row in zip(movements, parsed.transactions, strict=True):
        if (not start <= day <= end or not amount or day != row.date or row.amount != abs(amount)
                or row.type != ("credit" if amount > 0 else "debit")
                or row.currency not in (None, currency)):
            raise ValueError
    net = sum((amount for _, amount in movements), Decimal(0))
    method = "printed" if opening is not None else "derived"
    if opening is None:
        opening = closing - net
    if abs(opening) > MAX_MONEY_AMOUNT or opening + net != closing:
        raise ValueError
    return StatementOpening(
        start=start, end=end, opening_date=start - timedelta(days=1), currency=currency,
        closing=closing, net=net, opening=opening, method=method,
    )


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def _movements(rows: list[TransactionImport]) -> str:
    # Category choices are independent of the statement. Bind all the other
    # inputs, including order and multiplicity, and preserve exact amounts.
    return _digest([
        row.model_dump(exclude={"category_id", "force_uncategorized", "suggested_category_name", "suggested_category_id"})
        | {"amount": as_stored_amount(row.amount) if row.amount == as_stored_amount(row.amount) else row.amount}
        for row in rows
    ])


async def _eligible(session: AsyncSession, account: Account, statement: StatementOpening) -> bool:
    if (account.type not in ("checking", "savings") or account.is_closed or account.connection_id
            or account.external_id or account.currency != statement.currency or account.balance
            or not account.opening_unset):
        return False
    for model in (AccountConnectionLink, Transaction, ImportLog):
        if await session.scalar(select(model.id).where(
            model.workspace_id == account.workspace_id, model.account_id == account.id,
        ).limit(1)):
            return False
    return True


async def review(
    session: AsyncSession, workspace_id: uuid.UUID, user_id: uuid.UUID, account_id: uuid.UUID | None,
    content: bytes, parsed: ParsedImportFile,
) -> StatementReview | None:
    if parsed.detected_format not in ("ofx", "camt"):
        return None
    try:
        statement = _extract(content, parsed)
    except (ValueError, LookupError, OverflowError, ET.ParseError):
        return StatementReview(warning="unverified")
    result = StatementReview(statement=statement)
    if account_id is None:
        return result
    account = await session.scalar(select(Account).where(
        Account.id == account_id, Account.workspace_id == workspace_id,
    ))
    if account is None or account.currency != statement.currency:
        result.warning = "ineligible"
        return result
    if await _eligible(session, account, statement):
        result.token = jwt.encode({
            "aud": "statement-opening", "exp": datetime.now(timezone.utc) + timedelta(minutes=30),
            "workspace": str(workspace_id), "user": str(user_id), "account": str(account_id),
            "statement": statement.model_dump(mode="json"), "format": parsed.detected_format,
            "source": hashlib.sha256(content).hexdigest(), "rows": _movements(parsed.transactions),
        }, get_settings().secret_key.get_secret_value(), algorithm="HS256")
        return result
    result.warning = "ineligible"
    amounts = (await session.execute(select(
        signed_amount_expr(account.currency), Transaction.currency, Transaction.amount_account,
    ).where(
        Transaction.workspace_id == workspace_id, Transaction.account_id == account_id,
        Transaction.status == "posted", Transaction.date <= statement.end, is_not_ignored(),
    ))).all()
    if amounts and all(currency.upper() == account.currency.upper() or converted is not None
                       for _, currency, converted in amounts):
        result.ledger_balance = sum((amount for amount, _, _ in amounts), Decimal(0))
        result.difference = statement.closing - result.ledger_balance
    return result


async def verify(
    session: AsyncSession, account: Account, workspace_id: uuid.UUID, user_id: uuid.UUID,
    token: str, rows: list[TransactionImport], detected_format: str,
) -> tuple[StatementOpening, str]:
    try:
        claims = jwt.decode(token, get_settings().secret_key.get_secret_value(),
                            algorithms=["HS256"], audience="statement-opening")
        statement = StatementOpening.model_validate(claims["statement"])
    except (jwt.PyJWTError, ValueError, KeyError) as exc:
        raise StaleOpening from exc
    if (claims["workspace"] != str(workspace_id) or claims["user"] != str(user_id)
            or claims["account"] != str(account.id) or account.workspace_id != workspace_id
            or claims["format"] != detected_format
            or any(not row.amount.is_finite() or not 0 < row.amount <= MAX_MONEY_AMOUNT for row in rows)
            or claims["rows"] != _movements(rows)
            or not await _eligible(session, account, statement)):
        raise StaleOpening
    # A role may have changed while waiting for the account lock. Refresh
    # membership before the first write and hold it through the commit.
    user = await session.get(User, user_id, populate_existing=True)
    if user is None or not user.is_active:
        raise HTTPException(401, "Unauthorized")
    await session.get(Workspace, workspace_id, populate_existing=True)
    fresh = await resolve_workspace(str(workspace_id), user, session)
    if fresh.role != "manager":
        await session.refresh(fresh.member, with_for_update=True)
    fresh.require_write()
    return statement, claims["source"]


def snapshot(rows: list[Transaction]) -> str:
    return _digest([
        {column.key: getattr(row, column.key) for column in Transaction.__table__.columns}
        for row in sorted(rows, key=lambda row: row.id)
    ])


async def apply(
    session: AsyncSession, account: Account, log: ImportLog, statement: StatementOpening,
    source_hash: str, rows: list[Transaction], expected: list[TransactionImport],
) -> None:
    await session.flush()
    if len(rows) != len(expected):
        raise StaleOpening
    visible = await session.scalar(select(func.count()).select_from(Transaction).where(
        Transaction.workspace_id == log.workspace_id, Transaction.import_id == log.id, is_not_ignored(),
    ))
    if visible != len(rows):
        raise StaleOpening
    for row, source in zip(rows, expected, strict=True):
        if (row.date != source.date or row.amount != source.amount or row.type != source.type
                or row.is_ignored or row.currency != account.currency or row.status != "posted"
                or row.import_id != log.id or row.recurring_transaction_id or row.transfer_pair_id):
            raise StaleOpening
    amount, direction = _opening_balance_values(account.type, statement.opening)
    opening = Transaction(
        user_id=log.user_id, workspace_id=log.workspace_id, account_id=account.id,
        source="opening_balance", import_id=log.id, description="Saldo inicial",
        amount=amount, type=direction, currency=account.currency, date=statement.opening_date,
        effective_date=statement.opening_date,
    )
    account.balance = statement.opening
    account.opening_unset = False
    session.add(opening)
    await session.flush()
    # Capture column values after database defaults and numeric normalization.
    persisted = list((await session.scalars(select(Transaction).where(
        Transaction.workspace_id == log.workspace_id, Transaction.import_id == log.id,
    ).execution_options(populate_existing=True))).all())
    log.opening_audit = {
        "statement": statement.model_dump(mode="json"), "opening_id": str(opening.id),
        "source_hash": source_hash, "snapshot": snapshot(persisted),
    }
