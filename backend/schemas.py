"""Pydantic request and response schemas for core database entities."""

from datetime import date, datetime, time
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, computed_field, model_validator

MoneyAmount = Annotated[
    Decimal, Field(ge=Decimal("0.00"), max_digits=12, decimal_places=2)
]
PositiveQuantity = Annotated[
    Decimal, Field(gt=Decimal("0"), max_digits=12, decimal_places=3)
]


class CustomerCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=150)
    phone: str | None = Field(default=None, max_length=32)
    address: str | None = None
    preferred_language: str = Field(default="en", min_length=2, max_length=16)
    notes: str | None = None


class CustomerResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    phone: str | None
    address: str | None
    preferred_language: str
    notes: str | None
    created_at: datetime
    updated_at: datetime


class ProductCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=150)
    description: str | None = None
    price: MoneyAmount
    unit: str = Field(default="unit", min_length=1, max_length=32)
    is_active: bool = True


class ProductResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    description: str | None
    price: Decimal
    unit: str
    is_active: bool
    created_at: datetime
    updated_at: datetime


class OrderCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    order_number: str | None = Field(default=None, min_length=1, max_length=64)
    customer_id: int = Field(gt=0)
    product_id: int = Field(gt=0)
    quantity: PositiveQuantity
    unit: str = Field(default="unit", min_length=1, max_length=32)
    delivery_date: date | None = None
    delivery_time: time | None = None
    delivery_address: str | None = None
    unit_price: MoneyAmount | None = None
    total_amount: MoneyAmount | None = None
    advance_amount: MoneyAmount = Decimal("0.00")
    paid_amount: MoneyAmount | None = None
    payment_status: Literal["pending", "partially_paid", "paid", "refunded"] = "pending"
    order_status: Literal[
        "new",
        "awaiting_details",
        "awaiting_approval",
        "confirmed",
        "in_preparation",
        "ready",
        "delivered",
        "cancelled",
    ] = "new"
    notes: str | None = None

    @model_validator(mode="after")
    def validate_order_payments(self) -> "OrderCreate":
        if self.paid_amount is not None and self.advance_amount > self.paid_amount:
            raise ValueError("advance_amount cannot exceed paid_amount.")
        if (
            self.paid_amount is not None
            and self.total_amount is not None
            and self.paid_amount > self.total_amount
        ):
            raise ValueError("paid_amount cannot exceed total_amount.")
        return self

    @computed_field
    @property
    def balance_amount(self) -> Decimal | None:
        if self.total_amount is None:
            return None
        paid_amount = self.paid_amount or Decimal("0.00")
        return (self.total_amount - paid_amount).quantize(Decimal("0.01"))


class OrderUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    customer_id: int | None = Field(default=None, gt=0)
    product_id: int | None = Field(default=None, gt=0)
    quantity: PositiveQuantity | None = None
    delivery_date: date | None = None
    delivery_time: time | None = None
    delivery_address: str | None = None
    notes: str | None = None

    @model_validator(mode="after")
    def require_update_field(self) -> "OrderUpdate":
        if not self.model_fields_set:
            raise ValueError("At least one order field must be provided.")
        return self


class OrderResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    order_number: str
    customer_id: int
    product_id: int
    quantity: Decimal
    unit: str
    delivery_date: date | None
    delivery_time: time | None
    delivery_address: str | None
    unit_price: Decimal
    total_amount: Decimal
    advance_amount: Decimal
    paid_amount: Decimal
    balance_amount: Decimal
    payment_status: str
    order_status: str
    notes: str | None
    cancellation_reason: str | None
    created_at: datetime
    updated_at: datetime


class PaymentCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    order_id: int = Field(gt=0)
    amount: MoneyAmount
    payment_method: str = Field(default="unspecified", min_length=1, max_length=32)
    payment_reference: str | None = Field(default=None, max_length=128)
    payment_status: Literal["pending", "completed", "failed", "refunded"] = "pending"


class PaymentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    order_id: int
    amount: Decimal
    payment_method: str
    payment_reference: str | None
    payment_status: str
    created_at: datetime
