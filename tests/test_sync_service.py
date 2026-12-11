from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from backend.database import (
    create_database_engine,
    create_session_factory,
    initialize_database,
)
from backend.models import (
    AuditLog,
    Customer,
    GoogleSheetsIntegrationState,
    GoogleSheetsSync,
    Order,
    Product,
)
from backend.services.authorization_service import (
    OwnerAuthenticationError,
    agent_principal,
    authenticate_demo_owner,
)
from backend.services.sync_service import (
    get_sync_history,
    get_sync_summary,
    retry_failed_sync,
    sync_all_eligible_orders,
    sync_order,
    test_google_sheets_connection as check_google_sheets_connection,
)
from integrations.google_sheets import GoogleSheetsAPIError


@pytest.fixture
def sync_session(tmp_path) -> Iterator[Session]:
    engine: Engine = create_database_engine(
        f"sqlite:///{(tmp_path / 'sync.sqlite3').as_posix()}"
    )
    initialize_database(engine)
    session = create_session_factory(engine)()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


@pytest.fixture
def owner(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ORDERPILOT_DEMO_OWNER_PIN", "sync-test-pin")
    return authenticate_demo_owner("sync-test-pin")


def _order(session: Session, order_number: str = "ORD-SYNC") -> Order:
    customer = Customer(name="Sync customer", preferred_language="en")
    product = Product(name="Bread", price=Decimal("10.00"), unit="loaf")
    session.add_all((customer, product))
    session.flush()
    order = Order(
        order_number=order_number,
        customer_id=customer.id,
        product_id=product.id,
        quantity=Decimal("2"),
        unit="loaf",
        unit_price=Decimal("10.00"),
        total_amount=Decimal("20.00"),
        advance_amount=Decimal("0.00"),
        paid_amount=Decimal("0.00"),
        balance_amount=Decimal("20.00"),
        payment_status="pending",
        order_status="new",
    )
    session.add(order)
    session.commit()
    return order


def _configured(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    service_file = tmp_path / "service-account.json"
    service_file.write_text("test-only, not credentials", encoding="utf-8")
    monkeypatch.setenv("GOOGLE_SHEETS_ENABLED", "true")
    monkeypatch.setenv("GOOGLE_SHEETS_SPREADSHEET_ID", "test-sheet")
    monkeypatch.setenv("GOOGLE_SERVICE_ACCOUNT_FILE", str(service_file))


class _MockClient:
    def __init__(self, *, failure: Exception | None = None):
        self.failure = failure
        self.orders = []
        self.connection_ok = True

    def upsert_order(self, order):
        self.orders.append(order.order_number)
        if self.failure:
            raise self.failure
        return object()

    def test_connection(self):
        if self.failure:
            raise self.failure
        if not self.connection_ok:
            raise GoogleSheetsAPIError(
                "Connection test failed safely.", category="permission_denied"
            )
        return object()


def test_missing_credentials_leave_order_local_and_pending(
    sync_session: Session,
    owner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    order = _order(sync_session)
    monkeypatch.delenv("GOOGLE_SHEETS_ENABLED", raising=False)
    monkeypatch.delenv("GOOGLE_SHEETS_SPREADSHEET_ID", raising=False)
    monkeypatch.delenv("GOOGLE_SERVICE_ACCOUNT_FILE", raising=False)

    result = sync_order(sync_session, order.id, actor=owner)
    sync_session.refresh(order)

    assert result.status == "not_configured"
    assert not result.success
    assert order.order_number == "ORD-SYNC"
    record = sync_session.scalar(select(GoogleSheetsSync))
    assert record is not None and record.sync_status == "pending"
    assert get_sync_summary(sync_session).pending_count == 1


def test_unauthenticated_sync_is_rejected_before_client_access(
    sync_session: Session,
) -> None:
    order = _order(sync_session)
    client = _MockClient()

    with pytest.raises(OwnerAuthenticationError):
        sync_order(sync_session, order.id, actor=agent_principal(), client=client)

    assert client.orders == []
    assert sync_session.scalar(select(GoogleSheetsSync)) is None


def test_empty_sync_batch_does_not_create_remote_work(
    sync_session: Session,
    owner,
) -> None:
    batch = sync_all_eligible_orders(sync_session, actor=owner)

    assert batch.results == ()
    assert batch.succeeded == 0
    assert batch.failed == 0
    assert sync_session.scalar(select(GoogleSheetsSync)) is None


def test_success_is_persisted_only_after_confirmed_write(
    sync_session: Session,
    owner,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    _configured(monkeypatch, tmp_path)
    order = _order(sync_session)
    client = _MockClient()

    result = sync_order(sync_session, order.id, actor=owner, client=client)

    assert result.success and result.status == "synced"
    assert client.orders == ["ORD-SYNC"]
    record = sync_session.scalar(select(GoogleSheetsSync))
    assert record is not None
    assert record.sync_status == "synced"
    assert record.last_success_at is not None
    assert sync_session.scalar(select(GoogleSheetsIntegrationState)).connection_status == "connected"
    assert sync_session.scalar(select(AuditLog).where(
        AuditLog.event_type == "google_sheets_sync_succeeded"
    )) is not None


def test_duplicate_sync_is_skipped_when_order_is_unchanged(
    sync_session: Session,
    owner,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    _configured(monkeypatch, tmp_path)
    order = _order(sync_session)
    client = _MockClient()

    first = sync_order(sync_session, order.id, actor=owner, client=client)
    second = sync_order(sync_session, order.id, actor=owner, client=client)

    assert first.status == "synced"
    assert second.status == "already_synced"
    assert client.orders == ["ORD-SYNC"]


def test_updated_order_is_upserted_again(
    sync_session: Session,
    owner,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    _configured(monkeypatch, tmp_path)
    order = _order(sync_session)
    client = _MockClient()
    sync_order(sync_session, order.id, actor=owner, client=client)
    order.total_amount = Decimal("25.00")
    order.updated_at = datetime(2099, 1, 1, tzinfo=timezone.utc)
    sync_session.commit()

    result = sync_order(sync_session, order.id, actor=owner, client=client)

    assert result.status == "synced"
    assert len(client.orders) == 2


def test_related_product_change_is_detected_by_exported_payload(
    sync_session: Session,
    owner,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    _configured(monkeypatch, tmp_path)
    order = _order(sync_session)
    client = _MockClient()
    sync_order(sync_session, order.id, actor=owner, client=client)
    order.product.name = "Updated bread"
    sync_session.commit()
    assert get_sync_summary(sync_session).pending_count == 1

    result = sync_order(sync_session, order.id, actor=owner, client=client)

    assert result.status == "synced"
    assert len(client.orders) == 2
    assert get_sync_summary(sync_session).pending_count == 0


def test_failed_api_call_preserves_order_and_can_be_retried(
    sync_session: Session,
    owner,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    _configured(monkeypatch, tmp_path)
    order = _order(sync_session)
    failed_client = _MockClient(
        failure=GoogleSheetsAPIError(
            "Google Sheets could not complete the request.",
            category="network_error",
            retryable=True,
        )
    )

    result = sync_order(sync_session, order.id, actor=owner, client=failed_client)
    sync_session.refresh(order)
    failed_record = sync_session.scalar(select(GoogleSheetsSync))
    assert result.status == "failed"
    assert failed_record is not None and failed_record.sync_status == "failed"
    assert order.order_number == "ORD-SYNC"
    assert get_sync_summary(sync_session).failed_count == 1

    monkeypatch.setattr(
        "backend.services.sync_service.GoogleSheetsClient.from_environment",
        lambda: failed_client,
    )
    retried = retry_failed_sync(sync_session, actor=owner)
    assert retried.succeeded == 0
    assert retried.failed == 1

    successful_client = _MockClient()
    monkeypatch.setattr(
        "backend.services.sync_service.GoogleSheetsClient.from_environment",
        lambda: successful_client,
    )
    retried = retry_failed_sync(sync_session, actor=owner)
    assert retried.succeeded == 1
    assert sync_session.scalar(select(GoogleSheetsSync)).sync_status == "synced"


def test_cancelled_order_is_not_eligible_for_sync(
    sync_session: Session,
    owner,
) -> None:
    order = _order(sync_session)
    order.order_status = "cancelled"
    sync_session.commit()

    result = sync_order(sync_session, order.id, actor=owner, client=_MockClient())

    assert result.status == "skipped"
    assert sync_session.scalar(select(GoogleSheetsSync)) is None


def test_sync_all_and_history_are_owner_authorized(
    sync_session: Session,
    owner,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    _configured(monkeypatch, tmp_path)
    _order(sync_session)
    client = _MockClient()
    monkeypatch.setattr(
        "backend.services.sync_service.GoogleSheetsClient.from_environment",
        lambda: client,
    )

    batch = sync_all_eligible_orders(sync_session, actor=owner)
    history = get_sync_history(sync_session, actor=owner)

    assert batch.succeeded == 1
    assert len(history) == 1
    assert history[0].event_type == "google_sheets_sync_succeeded"


def test_connection_is_not_reported_connected_without_api_confirmation(
    sync_session: Session,
    owner,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    _configured(monkeypatch, tmp_path)
    client = _MockClient(
        failure=GoogleSheetsAPIError(
            "Google Sheets could not complete the request.",
            category="permission_denied",
        )
    )

    result = check_google_sheets_connection(
        sync_session, actor=owner, client=client
    )

    assert not result.success
    assert result.status == "failed"
    summary = get_sync_summary(sync_session)
    assert summary.connection_status == "Connection failed"
    assert summary.last_error_category == "permission_denied"


def test_successful_connection_test_is_persisted_after_confirmation(
    sync_session: Session,
    owner,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    _configured(monkeypatch, tmp_path)

    result = check_google_sheets_connection(
        sync_session,
        actor=owner,
        client=_MockClient(),
    )

    assert result.success
    assert get_sync_summary(sync_session).connection_status == "Connected"
