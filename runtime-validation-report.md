# Runtime Validation Report

**Generated:** 2026-12-10  
**Target:** `C:\Users\SHYAMALA\OrderPilot`

## Summary

| Step | Status | Exit code | Details |
|---|---|---:|---|
| Streamlit startup | PASS | 0 | Started with a temporary SQLite database bound to `127.0.0.1`; `/_stcore/health` returned HTTP 200. |
| Focused Telegram tests | PASS | 0 | 27 tests passed in `tests/test_telegram_integration.py`. |
| Complete pytest suite | PASS | 0 | 293 tests passed. |
| Browser verification | PASS | 0 | Confirmed the Demo Mode banner, navigated to Telegram Integration, and verified the page title, missing-credential status, and token safety caption. |

**Overall:** PASS for local/demo behavior. Real Telegram API behavior remains unverified.

## Verified behavior

- Missing bot token and missing owner chat ID are rejected safely; invalid configuration renders an error without crashing the Telegram page.
- Unlinked identities do not gain customer context. Duplicate inbound updates are not routed or delivered a second time.
- Telegram price enquiries route through the actual Agent Orchestrator using the local demo parser.
- Cancellation requests remain pending for owner approval; the order stays unchanged.
- A synthetic prompt-injection attempt requesting approval bypass is safety-flagged and remains pending owner approval; no order is created.
- Simulated Telegram API timeout, delivery confirmation, status persistence, and safe error handling are covered with fake clients.
- Sensitive message text and bot tokens are not exposed in tested logs, owner notifications, or the Telegram page.
- The owner-only Telegram page displays processing and delivery status plus error categories without exposing stored message content.
- Demo Mode is visibly identified in the application sidebar.

## Environment and test boundaries

- Database: temporary, isolated SQLite database; removed after the live startup check.
- External Telegram traffic: none. Tests used `FakeTelegramAPI`; no real bot token or chat ID was used.
- Docker: unavailable in the environment; no container-backed infrastructure was needed.
- Browser: Node.js was available. Chromium was installed for the browser tooling and the live page was exercised locally.
- Existing Telegram polling/API code was inspected, but a live connection, real credentials, real Telegram message delivery, and end-to-end operation against Telegram were not tested.

## Changes and issues

- Added regression/UI coverage in `tests/test_telegram_integration.py`.
- No production-code defect was confirmed during this QA pass.
- No `.env` file or Telegram credential was read, modified, or exposed.
