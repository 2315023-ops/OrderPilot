from collections.abc import Iterator

import pytest
from sqlalchemy import Engine
from streamlit.testing.v1 import AppTest

from backend.database import (
    create_database_engine,
    create_session_factory,
    initialize_database,
)
from backend.services.authorization_service import OWNER_PIN_ENV


@pytest.fixture
def db_engine(tmp_path) -> Iterator[Engine]:
    engine = create_database_engine(
        f"sqlite:///{(tmp_path / 'google_sheets_page.sqlite3').as_posix()}"
    )
    initialize_database(engine)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def session_factory(db_engine: Engine):
    return create_session_factory(db_engine)


def _render_google_sheets_page() -> None:
    from frontend.google_sheets import render_google_sheets_page

    render_google_sheets_page()


def _rendered_text(app) -> str:
    collections = (
        app.caption,
        app.error,
        app.info,
        app.markdown,
        app.metric,
        app.title,
        app.warning,
    )
    values = []
    for collection in collections:
        for element in collection:
            for attribute in ("label", "value"):
                value = getattr(element, attribute, None)
                if isinstance(value, str):
                    values.append(value)
    return "\n".join(values)


@pytest.mark.parametrize(
    ("configuration", "expected_status"),
    [
        (
            {
                "GOOGLE_SHEETS_ENABLED": "false",
                "GOOGLE_SHEETS_SPREADSHEET_ID": "",
                "GOOGLE_SERVICE_ACCOUNT_FILE": "",
            },
            "Disabled",
        ),
        (
            {
                "GOOGLE_SHEETS_ENABLED": "true",
                "GOOGLE_SHEETS_SPREADSHEET_ID": "",
                "GOOGLE_SERVICE_ACCOUNT_FILE": "",
            },
            "Not configured",
        ),
        (
            {
                "GOOGLE_SHEETS_ENABLED": "invalid",
                "GOOGLE_SHEETS_SPREADSHEET_ID": "",
                "GOOGLE_SERVICE_ACCOUNT_FILE": "",
            },
            "Invalid configuration",
        ),
    ],
)
def test_google_sheets_page_shows_safe_demo_and_configuration_status(
    monkeypatch: pytest.MonkeyPatch,
    session_factory,
    configuration: dict[str, str],
    expected_status: str,
) -> None:
    monkeypatch.setenv("ORDERPILOT_DEMO_MODE", "true")
    monkeypatch.setenv(OWNER_PIN_ENV, "")
    for key, value in configuration.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr("frontend.google_sheets.SessionLocal", session_factory)
    monkeypatch.setattr(
        "frontend.google_sheets.owner_pin_is_configured",
        lambda: False,
    )

    app = AppTest.from_function(_render_google_sheets_page).run()

    assert not app.exception
    assert app.title[0].value == "Google Sheets Integration"
    connection_metric = next(
        metric
        for metric in app.metric
        if getattr(metric, "label", None) == "Connection"
    )
    assert connection_metric.value == expected_status
    assert any("Demo Mode is ON" in warning.value for warning in app.warning)
    assert any("Authenticate as the owner" in info.value for info in app.info)
    assert all(
        button.label
        not in {
            "Test Google Sheets connection",
            "Sync selected order",
            "Sync all eligible orders",
            "Retry failed synchronizations",
        }
        for button in app.button
    )


def test_google_sheets_page_never_displays_service_account_path_or_contents(
    monkeypatch: pytest.MonkeyPatch,
    session_factory,
    tmp_path,
) -> None:
    service_account_file = tmp_path / "synthetic-service-account.json"
    private_marker = "SYNTHETIC_PRIVATE_KEY_MARKER_NOT_A_CREDENTIAL"
    service_account_file.write_text(private_marker, encoding="utf-8")
    monkeypatch.setenv("ORDERPILOT_DEMO_MODE", "true")
    monkeypatch.setenv(OWNER_PIN_ENV, "")
    monkeypatch.setenv("GOOGLE_SHEETS_ENABLED", "true")
    monkeypatch.setenv("GOOGLE_SHEETS_SPREADSHEET_ID", "synthetic-sheet-id")
    monkeypatch.setenv("GOOGLE_SERVICE_ACCOUNT_FILE", str(service_account_file))
    monkeypatch.setattr("frontend.google_sheets.SessionLocal", session_factory)
    monkeypatch.setattr(
        "frontend.google_sheets.owner_pin_is_configured",
        lambda: False,
    )

    app = AppTest.from_function(_render_google_sheets_page).run()

    assert not app.exception
    rendered = _rendered_text(app)
    assert "Configured · not verified" in rendered
    assert str(service_account_file) not in rendered
    assert private_marker not in rendered
    assert len(app.checkbox) == 1
    assert app.checkbox[0].value is False
