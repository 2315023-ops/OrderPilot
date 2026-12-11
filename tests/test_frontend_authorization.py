import pytest
from streamlit.testing.v1 import AppTest

from backend.services.authorization_service import OWNER_PIN_ENV


def _render_customer_page() -> None:
    from frontend.customers import render_customer_page

    render_customer_page()


def _render_order_page() -> None:
    from frontend.orders import render_order_page

    render_order_page()


def _render_dashboard() -> None:
    from frontend.dashboard import render_dashboard

    render_dashboard()


def _render_approvals_page() -> None:
    from frontend.approvals import render_approvals_page

    render_approvals_page()


@pytest.mark.parametrize(
    ("page", "expected_message", "module"),
    [
        (
            _render_customer_page,
            "Authenticate on Owner Approvals to access customer records.",
            "frontend.customers",
        ),
        (
            _render_order_page,
            "Authenticate on Owner Approvals to access order records.",
            "frontend.orders",
        ),
        (
            _render_dashboard,
            "Authenticate on Owner Approvals to access business records.",
            "frontend.dashboard",
        ),
    ],
)
def test_business_pages_block_unauthenticated_record_access(
    monkeypatch: pytest.MonkeyPatch,
    page,
    expected_message: str,
    module: str,
) -> None:
    monkeypatch.setenv(OWNER_PIN_ENV, "synthetic-ui-test-pin")
    monkeypatch.setattr(
        f"{module}.SessionLocal",
        lambda: pytest.fail("Unauthenticated page accessed the database."),
    )

    app = AppTest.from_function(page).run()

    assert not app.exception
    assert [message.value for message in app.info] == [expected_message]


def test_owner_approvals_masks_pin_and_never_echoes_failed_input(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    synthetic_pin = "synthetic-ui-pin-not-a-credential"
    monkeypatch.setenv(OWNER_PIN_ENV, "configured-synthetic-owner-pin")
    app = AppTest.from_function(_render_approvals_page).run()

    assert not app.exception
    assert len(app.text_input) == 1
    assert app.text_input[0].proto.type == 1

    app.text_input[0].set_value(synthetic_pin)
    app.button[0].click().run()

    visible_messages = [
        element.value
        for collection in (app.error, app.warning, app.info, app.caption, app.code)
        for element in collection
        if isinstance(element.value, str)
    ]
    assert "Owner authentication failed." in visible_messages
    assert all(synthetic_pin not in message for message in visible_messages)
