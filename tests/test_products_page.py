from frontend import products


def test_pending_product_notice_uses_info(monkeypatch) -> None:
    state = {"product_notice": ("info", "Pending owner approval")}
    messages: dict[str, str] = {}
    monkeypatch.setattr(products.st, "session_state", state)
    monkeypatch.setattr(
        products.st, "info", lambda message: messages.update(info=message)
    )
    monkeypatch.setattr(
        products.st, "error", lambda message: messages.update(error=message)
    )

    products._show_notice()

    assert messages == {"info": "Pending owner approval"}
    assert "product_notice" not in state
