import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field


class Statement(BaseModel):
    cutoff: date
    closing: Decimal = Field(max_digits=15, decimal_places=2)


class Confirmation(Statement):
    preview: str = Field(pattern=r"^[0-9a-f]{64}$")


class Movement(BaseModel):
    transaction_id: uuid.UUID
    booked_on: date
    opening: bool
    amount: Decimal | None
    status: Literal["posted", "pending", "ignored", "unconverted"]


class Comparison(Statement):
    currency: str
    booked: Decimal | None
    difference: Decimal | None
    provider_balance: Decimal | None
    provisional: bool
    movements: list[Movement]
    preview: str | None
    revision: int


class Checkpoint(Statement):
    id: uuid.UUID
    revision: int
    currency: str
    user_id: uuid.UUID
    reviewed_at: datetime
    status: Literal["matched", "changed", "activity_changed", "inconclusive", "superseded"]
    evidence: list[Movement]
