"""A statement opening is a separate, opt-in balance, written with its rows."""
import re
from datetime import date
from decimal import Decimal
from uuid import UUID

import pytest
from sqlalchemy import select

from app.core.database import Base
from app.models.account import Account
from app.models.import_log import ImportLog
from app.models.transaction import Transaction
from app.models.transaction_attachment import TransactionAttachment
from app.services import import_service, statement_opening

pytestmark = pytest.mark.asyncio

OFX = b"""<?xml version="1.0" encoding="UTF-8"?>
<?OFX OFXHEADER="200" VERSION="220" SECURITY="NONE" OLDFILEUID="NONE" NEWFILEUID="NONE"?>
<OFX>
<SIGNONMSGSRSV1><SONRS><STATUS><CODE>0</CODE><SEVERITY>INFO</SEVERITY></STATUS>
<DTSERVER>20260201120000</DTSERVER><LANGUAGE>ENG</LANGUAGE></SONRS></SIGNONMSGSRSV1>
<BANKMSGSRSV1><STMTTRNRS><TRNUID>synthetic-1</TRNUID><STATUS><CODE>0</CODE><SEVERITY>INFO</SEVERITY></STATUS>
<STMTRS><CURDEF>EUR</CURDEF><BANKACCTFROM><BANKID>000000000</BANKID><ACCTID>synthetic-checking</ACCTID>
<ACCTTYPE>CHECKING</ACCTTYPE></BANKACCTFROM>
<BANKTRANLIST><DTSTART>20260101000000</DTSTART><DTEND>20260131235959</DTEND>
<STMTTRN><TRNTYPE>DEBIT</TRNTYPE><DTPOSTED>20260101090000</DTPOSTED><TRNAMT>-30.00</TRNAMT>
<FITID>d1</FITID><NAME>Synthetic purchase</NAME></STMTTRN></BANKTRANLIST>
<LEDGERBAL><BALAMT>170.00</BALAMT><DTASOF>20260131235959</DTASOF></LEDGERBAL>
<AVAILBAL><BALAMT>160.00</BALAMT><DTASOF>20260131235959</DTASOF></AVAILBAL>
</STMTRS></STMTTRNRS></BANKMSGSRSV1></OFX>"""

CAMT = b"""<Document xmlns="urn:iso:std:iso:20022:tech:xsd:camt.053.001.08">
<BkToCstmrStmt><Stmt><Id>synthetic-savings-feb</Id>
<FrToDt><FrDtTm>2026-02-01T00:00:00</FrDtTm><ToDtTm>2026-02-28T23:59:59</ToDtTm></FrToDt>
<Acct><Id><Othr><Id>synthetic-savings</Id></Othr></Id><Ccy>EUR</Ccy></Acct>
<Bal><Tp><CdOrPrtry><Cd>OPBD</Cd></CdOrPrtry></Tp><Amt Ccy="EUR">0.00</Amt>
<CdtDbtInd>CRDT</CdtDbtInd><Dt><Dt>2026-02-01</Dt></Dt></Bal>
<Bal><Tp><CdOrPrtry><Cd>CLBD</Cd></CdOrPrtry></Tp><Amt Ccy="EUR">10.00</Amt>
<CdtDbtInd>CRDT</CdtDbtInd><Dt><Dt>2026-02-28</Dt></Dt></Bal>
<Ntry><NtryRef>z1</NtryRef><Amt Ccy="EUR">10.00</Amt><CdtDbtInd>CRDT</CdtDbtInd>
<Sts><Cd>BOOK</Cd></Sts><BookgDt><Dt>2026-02-01</Dt></BookgDt></Ntry>
</Stmt></BkToCstmrStmt></Document>"""


async def account(client, headers, **kwargs):
    response = await client.post("/api/accounts", headers=headers, json={
        "name": "Example", "type": "checking", "currency": "EUR", **kwargs,
    })
    assert response.status_code == 201, response.text
    return response.json()["id"]


async def preview(client, headers, account_id, content=OFX):
    filename = "statement.ofx" if b"<OFX>" in content else "statement.xml"
    response = await client.post(
        "/api/transactions/import/preview", headers=headers, data={"account_id": account_id},
        files={"file": (filename, content)},
    )
    assert response.status_code == 200, response.text
    data = response.json()
    return data["opening_review"], {
        "account_id": account_id, "transactions": data["transactions"],
        "detected_format": data["detected_format"], "filename": filename,
        "opening_token": data["opening_review"]["token"], "complete_statement": True,
    }


@pytest.mark.parametrize(("content", "amount", "day", "method"), [
    (OFX, "200.00", "2025-12-31", "derived"),
    (CAMT, "0.00", "2026-01-31", "printed"),
    (CAMT.replace(b'">0.00', b'">20.00').replace(b"10.00", b"25.00", 1)
     .replace(b"CRDT", b"DBIT").replace(b"10.00", b"5.00"),
     "-20.00", "2026-01-31", "printed"),
])
async def test_opening_import_and_undo(client, auth_headers, session, content, amount, day, method):
    account_id = await account(client, auth_headers, type="savings" if content == CAMT else "checking")
    review, data = await preview(client, auth_headers, account_id, content)
    assert review["statement"]["opening"] == amount
    assert review["statement"]["opening_date"] == day
    assert review["statement"]["method"] == method
    assert review["token"]
    assert not await session.scalar(select(Transaction.id))
    response = await client.post("/api/transactions/import", headers=auth_headers, json=data)
    assert response.status_code == 201, response.text
    assert response.json()["imported"] == 1
    log_id = UUID(response.json()["import_log_id"])
    log = await session.get(ImportLog, log_id)
    assert log.opening_audit["statement"] == review["statement"]
    rows = (await session.scalars(select(Transaction).order_by(Transaction.date))).all()
    assert len(rows) == 2
    assert rows[0].source == "opening_balance"
    assert rows[0].amount == abs(Decimal(amount))
    assert rows[0].date == date.fromisoformat(day)
    assert rows[1].source == "import"
    assert rows[0].import_id == rows[1].import_id == log_id
    assert (await client.post("/api/transactions/import", headers=auth_headers, json=data)).status_code == 409
    review, _ = await preview(client, auth_headers, account_id, content)
    assert review["token"] is None
    assert review["difference"] == "0.00"
    assert (await client.delete(f"/api/import-logs/{log_id}", headers=auth_headers)).status_code == 204
    assert not await session.scalar(select(Transaction.id))
    await session.refresh(log)
    assert log.undone_at and log.opening_audit
    assert (await client.delete(f"/api/import-logs/{log_id}", headers=auth_headers)).status_code == 409
    assert (await client.get("/api/import-logs", headers=auth_headers)).json() == []


async def test_requires_opt_in_and_complete_rows(client, auth_headers, session):
    account_id = await account(client, auth_headers)
    _, data = await preview(client, auth_headers, account_id)
    for changed in [
        {**data, "complete_statement": False},
        {**data, "transactions": []},
        {**data, "transactions": [{**data["transactions"][0], "excluded": True}]},
        {**data, "transactions": [{**data["transactions"][0], "amount": "30.01"}]},
        {**data, "account_id": await account(client, auth_headers)},
        {**data, "opening_token": data["opening_token"] + "x"},
    ]:
        response = await client.post("/api/transactions/import", headers=auth_headers, json=changed)
        assert response.status_code == 409, response.text
    assert not await session.scalar(select(ImportLog.id))
    data.pop("opening_token")
    assert (await client.post("/api/transactions/import", headers=auth_headers, json=data)).status_code == 201
    row = await session.scalar(select(Transaction))
    assert row.source == "import"
    assert (await preview(client, auth_headers, account_id))[0]["token"] is None


@pytest.mark.parametrize("options", [{"balance": 0}, {"balance": 10}, {"type": "credit_card"}, {"currency": "USD"}])
async def test_ineligible_account(client, auth_headers, options):
    account_id = await account(client, auth_headers, **options)
    review, _ = await preview(client, auth_headers, account_id)
    assert review["token"] is None
    assert review["warning"] == "ineligible"


@pytest.mark.parametrize("content", [
    OFX.replace(b"DTASOF>20260131", b"DTASOF>20260130"),
    OFX.replace(b"LEDGERBAL", b"AVAILBAL"),
    CAMT.replace(b"10.00", b"9.99", 1),
    CAMT.replace(b"camt.053", b"camt.052"),
    CAMT.replace(b"BookgDt", b"ValDt"),
    CAMT.replace(b"EUR", b"USD", 1),
    CAMT.replace(b"<Stmt>", b"<Stmt><StmtPgntn><PgNb>1</PgNb><LastPgInd>false</LastPgInd></StmtPgntn>"),
    CAMT.replace(b"</Stmt>", b"</Stmt><Stmt/>"),
    CAMT.replace(b"synthetic-savings</Id>", b"</Id>"),
    CAMT.replace(b"<Ntry>", b"<Ntry><NtryRef>z1</NtryRef>"),
])
async def test_ambiguous_statement_preserves_rows(client, auth_headers, content):
    account_id = await account(client, auth_headers)
    review, data = await preview(client, auth_headers, account_id, content)
    assert review["warning"] == "unverified"
    assert not review["token"]
    assert len(data["transactions"]) == 1


async def test_viewer_and_token_scope(client, auth_headers, viewer_auth_headers):
    account_id = await account(client, auth_headers)
    review, data = await preview(client, viewer_auth_headers, account_id)
    assert review["statement"]["opening"] == "200.00"
    assert (await client.post("/api/transactions/import", headers=viewer_auth_headers, json=data)).status_code == 403
    assert (await client.post("/api/transactions/import", headers=auth_headers, json=data)).status_code == 409
    response = await client.get("/api/accounts", headers={"Authorization": f"Bearer {review['token']}"})
    assert response.status_code == 401


async def test_changed_row_blocks_undo_and_comparison_uses_booked_day(client, auth_headers, session):
    account_id = await account(client, auth_headers)
    _, data = await preview(client, auth_headers, account_id)
    response = await client.post("/api/transactions/import", headers=auth_headers, json=data)
    assert response.status_code == 201, response.text
    row = await session.scalar(select(Transaction).where(Transaction.source == "import"))
    row.reporting_date_override = date(2026, 2, 1)
    row.amount = Decimal("30.01")
    await session.commit()
    review, _ = await preview(client, auth_headers, account_id)
    assert review["difference"] == "0.01"
    log_id = response.json()["import_log_id"]
    assert (await client.delete(f"/api/import-logs/{log_id}", headers=auth_headers)).status_code == 409
    assert len((await session.scalars(select(Transaction))).all()) == 2
    assert (await session.get(Account, UUID(account_id))).balance == Decimal("200.00")


async def test_unselected_preview_is_read_only(session, test_workspace, test_user):
    parsed = import_service.parse_import_file(OFX, "test.ofx")
    review = await statement_opening.review(session, test_workspace.id, test_user.id, None, OFX, parsed)
    assert review and review.statement
    assert review.statement.opening == Decimal("200.00")
    assert review.token is None
    assert not await session.scalar(select(Transaction.id))


async def test_sgml_qfx_uses_the_same_ledger_balance(client, auth_headers):
    body = OFX[OFX.index(b"<OFX>"):]
    sgml = (
        b"OFXHEADER:100\nDATA:OFXSGML\nVERSION:102\nENCODING:USASCII\nCHARSET:1252\n\n"
        + re.sub(rb"(<[A-Z]+>[^<]+)</[A-Z]+>", rb"\1", body)
    )
    account_id = await account(client, auth_headers)
    response = await client.post(
        "/api/transactions/import/preview", headers=auth_headers, data={"account_id": account_id},
        files={"file": ("statement.qfx", sgml)},
    )
    assert response.status_code == 200, response.text
    review = response.json()["opening_review"]
    assert review["token"]
    assert review["statement"]["opening"] == "200.00"


async def test_attachment_blocks_undo_before_any_deletion(client, auth_headers, session):
    account_id = await account(client, auth_headers)
    _, data = await preview(client, auth_headers, account_id)
    response = await client.post("/api/transactions/import", headers=auth_headers, json=data)
    assert response.status_code == 201, response.text
    row = await session.scalar(select(Transaction).where(Transaction.source == "import"))
    session.add(TransactionAttachment(
        workspace_id=row.workspace_id, user_id=row.user_id, transaction_id=row.id,
        filename="receipt.txt", storage_key="synthetic", content_type="text/plain", size=8,
    ))
    await session.commit()
    log_id = response.json()["import_log_id"]
    assert (await client.delete(f"/api/import-logs/{log_id}", headers=auth_headers)).status_code == 409
    assert await session.scalar(select(TransactionAttachment.id))
    assert len((await session.scalars(select(Transaction))).all()) == 2


@pytest.mark.parametrize("fields", [{"balance_date": "2025-12-31"}, {"balance": None}])
async def test_edit_without_amount_preserves_omitted_opening(client, auth_headers, fields):
    account_id = await account(client, auth_headers)
    response = await client.patch(f"/api/accounts/{account_id}", headers=auth_headers, json=fields)
    assert response.status_code == 200, response.text
    review, _ = await preview(client, auth_headers, account_id)
    assert review["token"]


@pytest.mark.skipif("statement_checkpoints" not in Base.metadata.tables, reason="Requires statement checkpoints")
async def test_reviewed_opening_blocks_undo(client, auth_headers, session):
    account_id = await account(client, auth_headers)
    _, data = await preview(client, auth_headers, account_id)
    response = await client.post("/api/transactions/import", headers=auth_headers, json=data)
    assert response.status_code == 201, response.text
    log_id = response.json()["import_log_id"]

    url = f"/api/statement-checkpoints/{account_id}"
    statement = {"cutoff": "2026-01-31", "closing": "170.00"}
    review = await client.get(f"{url}/preview", headers=auth_headers, params=statement)
    assert review.status_code == 200, review.text
    response = await client.post(url, headers=auth_headers, json={**statement, "preview": review.json()["preview"]})
    assert response.status_code == 201, response.text
    assert (await client.delete(f"/api/import-logs/{log_id}", headers=auth_headers)).status_code == 409
    assert len((await session.scalars(select(Transaction))).all()) == 2
    assert (await session.get(Account, UUID(account_id))).balance == Decimal("200.00")


async def test_account_change_invalidates_token(client, auth_headers, session):
    account_id = await account(client, auth_headers)
    _, data = await preview(client, auth_headers, account_id)
    response = await client.patch(f"/api/accounts/{account_id}", headers=auth_headers, json={"balance": 0})
    assert response.status_code == 200, response.text
    response = await client.post("/api/transactions/import", headers=auth_headers, json=data)
    assert response.status_code == 409
    assert not await session.scalar(select(Transaction.id))
