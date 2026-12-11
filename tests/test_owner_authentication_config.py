"""Tests for project-root demo-owner PIN configuration."""

from pathlib import Path

import pytest

import backend.config as project_config
from backend.database import (
    create_database_engine,
    create_session_factory,
    initialize_database,
)

from backend.config import (
    OWNER_PIN_ENV,
    load_project_environment,
    owner_pin_is_configured,
    owner_pin_setup_message,
)
from backend.services.authorization_service import (
    ActionCategory,
    AuthorizationError,
    authenticate_demo_owner,
    authorize_action,
    agent_principal,
    is_authenticated_owner,
    require_owner,
)


def test_pin_is_loaded_from_temporary_dotenv(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(OWNER_PIN_ENV, "")
    dotenv_file = tmp_path / ".env"
    dotenv_file.write_text(
        f"{OWNER_PIN_ENV}=temporary-owner-pin\n",
        encoding="utf-8",
    )

    assert load_project_environment(dotenv_path=dotenv_file, override=True) is True
    assert owner_pin_is_configured() is True
    owner = authenticate_demo_owner("temporary-owner-pin")
    assert owner.role.value == "owner"


@pytest.mark.parametrize(
    ("configured_value", "expected_configured"),
    [
        ("change-me", False),
        ("synthetic-unique-private-pin-57", True),
    ],
)
def test_project_dotenv_pin_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    configured_value: str,
    expected_configured: bool,
) -> None:
    dotenv_file = tmp_path / ".env"
    dotenv_file.write_text(
        f"{OWNER_PIN_ENV}={configured_value}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(project_config, "PROJECT_ENV_FILE", dotenv_file)
    monkeypatch.delenv(OWNER_PIN_ENV, raising=False)

    assert load_project_environment() is True
    assert owner_pin_is_configured() is expected_configured
    if expected_configured:
        owner = authenticate_demo_owner(configured_value)
        assert is_authenticated_owner(owner) is True
        assert configured_value not in repr(owner)
    else:
        with pytest.raises(AuthorizationError):
            authenticate_demo_owner(configured_value)


def test_existing_process_pin_is_not_overwritten(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dotenv_file = tmp_path / ".env"
    dotenv_file.write_text(
        f"{OWNER_PIN_ENV}=dotenv-value\n",
        encoding="utf-8",
    )
    monkeypatch.setenv(OWNER_PIN_ENV, "process-value")

    load_project_environment(dotenv_path=dotenv_file)

    assert authenticate_demo_owner("process-value").role.value == "owner"
    with pytest.raises(AuthorizationError):
        authenticate_demo_owner("dotenv-value")


def test_missing_pin_has_setup_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(OWNER_PIN_ENV, "")

    assert owner_pin_is_configured() is False
    message = owner_pin_setup_message()
    assert "Copy .env.example to .env" in message
    assert OWNER_PIN_ENV in message
    assert "73925184" not in message
    with pytest.raises(AuthorizationError):
        authenticate_demo_owner("any-value")


def test_correct_pin_success_and_incorrect_pin_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(OWNER_PIN_ENV, "correct-temporary-pin")

    owner = authenticate_demo_owner("correct-temporary-pin")
    require_owner(owner)
    with pytest.raises(AuthorizationError):
        authenticate_demo_owner("incorrect-temporary-pin")


@pytest.mark.parametrize(
    "placeholder",
    [
        "73925184",
        "272727",
        "123456",
        "000000",
        "your_pin_here",
        "change-me",
        "password",
    ],
)
def test_default_and_placeholder_pins_never_authenticate(
    monkeypatch: pytest.MonkeyPatch,
    placeholder: str,
) -> None:
    monkeypatch.setenv(OWNER_PIN_ENV, placeholder)

    assert owner_pin_is_configured() is False
    with pytest.raises(AuthorizationError):
        authenticate_demo_owner(placeholder)


def test_configured_pin_is_not_exposed_and_old_session_is_invalidated(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    private_test_pin = "synthetic-private-test-pin"
    monkeypatch.setenv(OWNER_PIN_ENV, private_test_pin)
    owner = authenticate_demo_owner(private_test_pin)

    assert is_authenticated_owner(owner) is True
    assert private_test_pin not in repr(owner)
    with pytest.raises(AuthorizationError):
        authenticate_demo_owner("incorrect-synthetic-pin")
    assert private_test_pin not in caplog.text

    monkeypatch.setenv(OWNER_PIN_ENV, "272727")
    assert is_authenticated_owner(owner) is False
    with pytest.raises(AuthorizationError):
        require_owner(owner)


def test_env_example_has_no_active_owner_pin() -> None:
    example_path = Path(__file__).resolve().parents[1] / ".env.example"
    owner_pin_lines = [
        line.strip()
        for line in example_path.read_text(encoding="utf-8").splitlines()
        if line.startswith(f"{OWNER_PIN_ENV}=")
    ]

    assert owner_pin_lines == [f"{OWNER_PIN_ENV}="]


def test_private_env_file_is_gitignored() -> None:
    project_root = Path(__file__).resolve().parents[1]
    ignore_lines = (project_root / ".gitignore").read_text(
        encoding="utf-8"
    ).splitlines()

    assert ".env" in ignore_lines
    assert "!.env.example" in ignore_lines


def test_owner_only_actions_remain_protected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(OWNER_PIN_ENV, "owner-action-test-pin")
    engine = create_database_engine("sqlite:///:memory:")
    initialize_database(engine)
    try:
        with create_session_factory(engine)() as session:
            agent = agent_principal("agent:test")
            decision = authorize_action(
                session,
                agent,
                ActionCategory.ORDER_CANCELLATION,
            )
            assert decision.allowed is False
            assert decision.approval_required is True
    finally:
        engine.dispose()
