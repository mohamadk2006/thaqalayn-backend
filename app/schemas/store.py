"""Request bodies of the store endpoints (docs/plus_api.md, section 6)."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, Field


class ApplePurchaseIn(BaseModel):
    store: Literal["apple"]
    signedTransaction: str = Field(..., min_length=1, max_length=20_000)


class GooglePurchaseIn(BaseModel):
    store: Literal["google"]
    purchaseToken: str = Field(..., min_length=1, max_length=2_000, pattern=r"^[A-Za-z0-9._~-]+$")


PurchaseIn = Annotated[ApplePurchaseIn | GooglePurchaseIn, Field(discriminator="store")]
