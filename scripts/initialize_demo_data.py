"""Idempotently seed synthetic records into a dedicated local demo database."""

import json
import logging
from dataclasses import dataclass
from datetime import date, time, timedelta
from decimal import Decimal
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError

from automation.time_utils import as_business_datetime, business_timezone
from backend.database import (
    create_database_engine,
    create_session_factory,
    initialize_database,
)
from backend.models import AuditLog, Customer, Order, Product
from backend.services.audit_service import add_audit_event

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEMO_DATABASE_URL = "sqlite:///data/orderpilot_demo.db"
DEMO_SEED_PATH = PROJECT_ROOT / "data" / "demo_seed.json"
_FIXTURE_NOTE = "DEMO DATA:"
logger = logging.getLogger(__name__)


class DemoDataInitializationError(RuntimeError):
    """Raised when demo fixtures cannot be safely initialized."""


@dataclass(frozen=True)
class DemoSeedResult:
    customers_added: int
    products_added: int
    orders_added: int

    @property
    def added_total(self) -> int:
        return self.customers_added + self.products_added + self.orders_added


def _read_fixture() -> dict[str, object]:
    try:
        fixture = json.loads(DEMO_SEED_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise DemoDataInitializationError(
            "The synthetic demo fixture file could not be read."
        ) from exc
    if not isinstance(fixture, dict) or fixture.get("schema_version") != 1:
        raise DemoDataInitializationError(
            "The synthetic demo fixture file has an unsupported format."
        )
    return fixture


def _ensure_customer(
    session,
    item: dict[str, object],
) -> tuple[Customer, bool]:
    fixture_id = str(item["fixture_id"])
    phone = str(item["phone"])
    matches = session.scalars(select(Customer).where(Customer.phone == phone)).all()
    if len(matches) > 1:
        raise DemoDataInitializationError(
            "A demo customer key is duplicated; no fixture changes were saved."
        )
    if matches:
        customer = matches[0]
        expected = (
            str(item["name"]),
            str(item["address"]),
            str(item["preferred_language"]),
            str(item["notes"]),
        )
        current = (
            customer.name,
            customer.address,
            customer.preferred_language,
            customer.notes,
        )
        if current != expected or not str(item["notes"]).startswith(_FIXTURE_NOTE):
            raise DemoDataInitializationError(
                "A demo customer key conflicts with existing data; no fixture changes were saved."
            )
        return customer, False

    customer = Customer(
        name=str(item["name"]),
        phone=phone,
        address=str(item["address"]),
        preferred_language=str(item["preferred_language"]),
        notes=str(item["notes"]),
    )
    session.add(customer)
    session.flush()
    _audit_fixture(session, "customer", fixture_id, "seed_demo_customer")
    return customer, True


def _ensure_product(
    session,
    item: dict[str, object],
) -> tuple[Product, bool]:
    fixture_id = str(item["fixture_id"])
    name = str(item["name"])
    matches = session.scalars(select(Product).where(Product.name == name)).all()
    if len(matches) > 1:
        raise DemoDataInitializationError(
            "A demo product key is duplicated; no fixture changes were saved."
        )
    if matches:
        product = matches[0]
        expected = (
            str(item["description"]),
            Decimal(str(item["price"])),
            str(item["unit"]),
            bool(item["is_active"]),
        )
        current = (
            product.description,
            product.price,
            product.unit,
            product.is_active,
        )
        if current != expected or not str(item["description"]).startswith(_FIXTURE_NOTE):
            raise DemoDataInitializationError(
                "A demo product key conflicts with existing data; no fixture changes were saved."
            )
        return product, False

    product = Product(
        name=name,
        description=str(item["description"]),
        price=Decimal(str(item["price"])),
        unit=str(item["unit"]),
        is_active=bool(item["is_active"]),
    )
    session.add(product)
    session.flush()
    _audit_fixture(session, "product", fixture_id, "seed_demo_product")
    return product, True


def _ensure_order(
    session,
    item: dict[str, object],
    *,
    customers: dict[str, Customer],
    products: dict[str, Product],
    today: date,
) -> tuple[Order, bool]:
    fixture_id = str(item["fixture_id"])
    order_number = str(item["order_number"])
    existing = session.scalar(
        select(Order).where(Order.order_number == order_number)
    )
    customer = customers[str(item["customer_id"])]
    product = products[str(item["product_id"])]
    quantity = Decimal(str(item["quantity"]))
    total = (quantity * product.price).quantize(Decimal("0.01"))
    notes = f"{_FIXTURE_NOTE} synthetic order fixture {fixture_id}."
    if existing is not None:
        expected = (
            customer.id,
            product.id,
            quantity,
            total,
            notes,
        )
        current = (
            existing.customer_id,
            existing.product_id,
            existing.quantity,
            existing.total_amount,
            existing.notes,
        )
        if current != expected or not str(existing.notes or "").startswith(_FIXTURE_NOTE):
            raise DemoDataInitializationError(
                "A demo order key conflicts with existing data; no fixture changes were saved."
            )
        return existing, False

    delivery_date = today + timedelta(days=int(item["delivery_days_from_today"]))
    delivery_hour, delivery_minute = (
        int(part) for part in str(item["delivery_time"]).split(":")
    )
    order = Order(
        order_number=order_number,
        customer_id=customer.id,
        product_id=product.id,
        quantity=quantity,
        unit=str(item["unit"]),
        delivery_date=delivery_date,
        delivery_time=time(delivery_hour, delivery_minute),
        delivery_address=customer.address,
        unit_price=product.price,
        total_amount=total,
        advance_amount=Decimal("0.00"),
        paid_amount=Decimal("0.00"),
        balance_amount=total,
        payment_status="pending",
        order_status=str(item["order_status"]),
        notes=notes,
    )
    session.add(order)
    session.flush()
    _audit_fixture(session, "order", fixture_id, "seed_demo_order")
    return order, True


def _audit_fixture(
    session,
    entity_type: str,
    fixture_id: str,
    action: str,
) -> None:
    add_audit_event(
        session,
        event_type="demo_fixture_seeded",
        entity_type=entity_type,
        entity_id=fixture_id,
        action=action,
        result="success",
        actor_id="demo:initializer",
        actor_role="agent",
        details={"fixture_id": fixture_id, "label": "DEMO DATA"},
    )


def seed_demo_data(database_engine: Engine) -> DemoSeedResult:
    """Seed missing fixtures without changing existing records or other databases."""
    initialize_database(database_engine)
    fixture = _read_fixture()
    timezone = business_timezone()
    today = as_business_datetime(None, timezone).date()
    factory = create_session_factory(database_engine)
    created = {"customers": 0, "products": 0, "orders": 0}
    try:
        with factory.begin() as session:
            customers: dict[str, Customer] = {}
            for item in fixture["customers"]:
                customer, added = _ensure_customer(session, item)
                customers[str(item["fixture_id"])] = customer
                created["customers"] += int(added)

            products: dict[str, Product] = {}
            for item in fixture["products"]:
                product, added = _ensure_product(session, item)
                products[str(item["fixture_id"])] = product
                created["products"] += int(added)

            for item in fixture["orders"]:
                _, added = _ensure_order(
                    session,
                    item,
                    customers=customers,
                    products=products,
                    today=today,
                )
                created["orders"] += int(added)
    except (SQLAlchemyError, KeyError, TypeError, ValueError) as exc:
        logger.error("Demo data initialization failed (error=%s)", type(exc).__name__)
        raise DemoDataInitializationError(
            "Synthetic demo data could not be initialized safely."
        ) from exc

    return DemoSeedResult(
        customers_added=created["customers"],
        products_added=created["products"],
        orders_added=created["orders"],
    )


def main() -> int:
    """Initialize only the dedicated demo database and report inserted counts."""
    database_engine = create_database_engine(DEMO_DATABASE_URL)
    try:
        result = seed_demo_data(database_engine)
    except DemoDataInitializationError as exc:
        print(f"Demo data initialization failed: {exc}")
        return 1
    finally:
        database_engine.dispose()

    if result.added_total:
        print(
            "Demo data ready: "
            f"{result.customers_added} customers, "
            f"{result.products_added} products, "
            f"{result.orders_added} orders added."
        )
    else:
        print("Demo data is already initialized; no records were changed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
