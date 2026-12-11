from collections.abc import Iterator
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import Engine
from streamlit.testing.v1 import AppTest

from automation import scheduler
from backend.database import (
    create_database_engine,
    create_session_factory,
    initialize_database,
)
from backend.models import AgentSetting, AutomationSchedulerState
from backend.services.authorization_service import OWNER_PIN_ENV


@pytest.fixture
def db_engine(tmp_path) -> Iterator[Engine]:
    engine = create_database_engine(
        f"sqlite:///{(tmp_path / 'automation_page.sqlite3').as_posix()}"
    )
    initialize_database(engine)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def session_factory(db_engine: Engine):
    return create_session_factory(db_engine)


def _render_automation_page() -> None:
    from frontend.automation import render_automation_page

    render_automation_page()


def test_background_automation_page_opens_without_owner_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(OWNER_PIN_ENV, "")
    monkeypatch.setattr(
        "frontend.automation.owner_pin_is_configured",
        lambda: False,
    )

    app = AppTest.from_function(_render_automation_page).run()

    assert not app.exception
    assert app.title[0].value == "Background Automation"
    assert any("Automation controls require" in message.value for message in app.info)


def test_scheduler_status_is_persisted_and_page_reruns_do_not_start_jobs(
    session_factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pin = "synthetic-automation-page-owner"
    monkeypatch.setenv(OWNER_PIN_ENV, pin)
    monkeypatch.setenv("TELEGRAM_ENABLED", "false")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "")
    monkeypatch.setenv("TELEGRAM_OWNER_CHAT_ID", "")
    monkeypatch.setattr("frontend.automation.SessionLocal", session_factory)
    start_calls: list[bool] = []
    monkeypatch.setattr(
        scheduler,
        "start_scheduler",
        lambda **_kwargs: start_calls.append(True),
    )

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    with session_factory() as session:
        session.add_all(
            (
                AgentSetting(
                    setting_key="automation.enabled",
                    setting_value="true",
                ),
                AutomationSchedulerState(
                    state_id="primary",
                    state_status="running",
                    process_id="synthetic-scheduler",
                    started_at=now - timedelta(minutes=1),
                    heartbeat_at=now,
                    lease_expires_at=now + timedelta(minutes=2),
                ),
            )
        )
        session.commit()

    app = AppTest.from_function(_render_automation_page).run()
    assert not app.exception
    app.text_input[0].set_value(pin)
    app.button[0].click().run()

    assert not app.exception
    scheduler_metric = next(
        metric
        for metric in app.metric
        if getattr(metric, "label", None) == "Scheduler"
    )
    assert scheduler_metric.value == "Running"
    assert any(
        getattr(metric, "label", None) == "Reminder automation"
        and metric.value == "Enabled"
        for metric in app.metric
    )

    preview_button = next(
        button
        for button in app.button
        if getattr(button, "label", None) == "Preview due reminders"
    )
    preview_button.click().run()

    assert not app.exception
    assert start_calls == []
    assert any(
        message.value == "There are no currently due reminder candidates."
        for message in app.info
    )
