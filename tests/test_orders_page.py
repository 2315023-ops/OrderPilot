from frontend import orders


def test_pending_order_notice_uses_info(monkeypatch) -> None:
    state = {"order_notice": ("info", "Pending owner approval")}
    messages: dict[str, str] = {}
    monkeypatch.setattr(orders.st, "session_state", state)
    monkeypatch.setattr(
        orders.st, "info", lambda message: messages.update(info=message)
    )
    monkeypatch.setattr(
        orders.st, "error", lambda message: messages.update(error=message)
    )

    orders._show_notice()

    assert messages == {"info": "Pending owner approval"}
    assert "order_notice" not in state
