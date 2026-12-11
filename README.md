# OrderPilot

**An Autonomous Multilingual Order Management Agent for Small Businesses**

OrderPilot helps small businesses turn unstructured English, Tamil, and Tanglish messages into guided order-management workflows. It combines a Streamlit workspace with Python services, SQLite persistence, multilingual message parsing, human approval controls, audit history, and optional Telegram, Google Sheets, and scheduled automation integrations.

The Streamlit app includes a database-backed business dashboard, customer, product, and order management, plus an AI Agent Console for multilingual message extraction and guarded workflow routing. Dashboard totals come from saved records; chart date filters use the configured business timezone. Verified collections are completed payment records and are shown separately from order value and outstanding balances. Inventory quantities are not currently tracked. The orchestrator uses verified customer context and existing catalog/order/payment records. Complete standard orders may be recorded; high-value or suspicious requests are held for owner review. Cancellations, product price changes, and payment confirmations are executed only after owner approval. Payment confirmation is manual; no payment verification provider is connected. Optional Telegram Bot API polling is available and disabled by default. Owner-configured reminders and daily summaries run through a separate APScheduler process. Google Sheets is an optional owner-triggered export destination; SQLite remains authoritative. The Evaluation Reports page benchmarks the existing parser and orchestrator using synthetic messages and an isolated in-memory database.

This is a hackathon and local-development application, not a production-ready multi-user service. In particular, the local owner PIN is not a replacement for production identity management. `run_demo.bat` uses a dedicated demo database and synthetic fixtures, separate from the default local database. Read [docs/SECURITY.md](docs/SECURITY.md) before using any real customer data.

## Problem statement

Small businesses receive order requests as unstructured messages across languages. Staff manually identify products, quantities, delivery details, and follow-up actions, while incomplete requests and sensitive decisions need human review.

## Solution overview

OrderPilot connects multilingual parsing to the existing customer, product, order, safety, and approval workflows. It asks for missing details, routes sensitive actions to an owner, and records permitted operations in SQLite with audit history.

## Features

- English, Tamil, and Tanglish message parsing in deterministic Demo Mode or explicitly selected Real AI mode.
- Database-backed customer, product, order, approval, payment, and audit workflows.
- Safety checks, clarification handling, and owner approval for restricted actions.
- Live dashboard metrics, optional Telegram and Google Sheets integrations, and APScheduler automation.
- Isolated synthetic evaluation with measured JSON and CSV reports.

## Technology stack

Python, Streamlit, SQLite, SQLAlchemy, Pydantic, Plotly, pandas, pytest, APScheduler, requests, python-dotenv, and optional Google API client libraries. See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the application layers and component relationships.

## Project structure

| Path | Purpose |
| --- | --- |
| `app.py` | Streamlit application entry point. |
| `backend/` | Backend packages, including customer, product, order, conversation, authorization, approval, and audit services; the SQLite engine in `database.py`; ORM models in `models.py`; and Pydantic schemas in `schemas.py`. |
| `agent/` | Multilingual message parsing, safety checks, intent routing, orchestration, and AI provider integration. |
| `agent/evaluator.py` | Validates the synthetic evaluation dataset and scores the existing parser/orchestrator without production data. |
| `backend/services/evaluation_service.py` | Runs isolated evaluations and persists JSON/CSV result reports. |
| `integrations/ai/` | Future AI provider adapters. |
| `integrations/telegram_bot.py` | Optional Telegram Bot API client, private-message processing, identity linking, and managed polling runner. |
| `integrations/google_sheets.py` | Optional Google Sheets API client; credentials are loaded only when the feature is enabled. |
| `automation/` | Standalone APScheduler runner, scheduler lifecycle, and business-timezone helpers. |
| `frontend/` | Streamlit pages for the business dashboard, customers, products, orders, the AI Agent Console, owner approvals, Telegram controls, automation, and Evaluation Reports. |
| `tests/` | Automated database, service, migration, and parser tests. |
| `data/` | Local development data, including `orderpilot.db` (ignored by Git). |
| `data/evaluation_messages.json` | Fixed set of 30 synthetic English, Tamil, Tanglish, and safety evaluation messages. |
| `data/demo_seed.json` | Synthetic demo customers, products, and orders, inserted only into the isolated demo database. |
| `data/demo_messages.json` | English, Tamil, Tanglish, missing-detail, enquiry, cancellation, and safety demo prompts. |
| `scripts/initialize_demo_data.py` | Idempotent demo fixture initializer for `data/orderpilot_demo.db`. |
| `reports/` | Generated evaluation JSON and CSV reports. |
| `docs/` | Project and technical documentation. |
| `.env.example` | Safe configuration-file starting point; contains no credentials. |
| `run.bat` | Starts the Streamlit app in the normal local mode. |
| `run_demo.bat` | Starts the same app in Streamlit headless mode for a demo environment. |

SQLite is the default database. SQLAlchemy creates the schema automatically when the Streamlit app starts. Initialization includes record-preserving migrations for legacy order, approval, audit-log, and reminder schemas. Tests use temporary SQLite files and do not touch `data/orderpilot.db`. `run_demo.bat` explicitly selects `data/orderpilot_demo.db` and idempotently adds only the clearly labeled synthetic demo fixtures; it never resets or selects the default local database.

## Documentation and presentation

- [Architecture and data flow](docs/ARCHITECTURE.md)
- [User guide for all pages](docs/USER_GUIDE.md)
- [Security model and known limitations](docs/SECURITY.md)
- [Evaluation methodology](docs/EVALUATION_METHODOLOGY.md)
- [Manual smoke-test checklist](docs/MANUAL_TEST_CHECKLIST.md)
- [Hackathon demo preparation](docs/HACKATHON_DEMO.md)
- [Project pitch](docs/PROJECT_PITCH.md)
- [Three-minute demo script](docs/3_MINUTE_DEMO_SCRIPT.md)
- [Submission write-up](docs/SUBMISSION_WRITEUP.md)
- [Final submission checklist](docs/FINAL_SUBMISSION_CHECKLIST.md)
- [Known limitations](docs/KNOWN_LIMITATIONS.md)

## Local setup

In Windows PowerShell, run these commands from the project directory:

```powershell
python -m venv venv
.\venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
streamlit run app.py
```

The commands create an isolated Python environment, activate it, update pip in that environment, install the project's dependencies, and start the Streamlit app. Use the sidebar to open Dashboard, Agent Console, Customers, Products, Orders, Owner Approvals, Telegram Integration, Background Automation, Google Sheets Integration, and Evaluation Reports. Inventory tracking is not currently implemented.

If PowerShell blocks activation, allow scripts for the current PowerShell process only, then activate the environment:

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\venv\Scripts\Activate.ps1
```

This temporary setting ends when that PowerShell window closes; it does not change the system-wide execution policy.

Alternatively, run `.\run.bat` for normal mode or `.\run_demo.bat` for demo mode. These scripts activate the project virtual environment and start Streamlit. The demo launcher selects a separate demo database and seeds it without changing existing records. Demo mode does not require optional API credentials.

### Fresh Windows installation

After extracting the project ZIP, open PowerShell in its folder and run:

```powershell
python -m venv venv
.\venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
Copy-Item .env.example .env
python -c "from backend.database import initialize_database; initialize_database()"
streamlit run app.py
```

Database initialization creates missing tables and applies record-preserving migrations; it does not delete or reset an existing database. To load synthetic records for a presentation, use `.\run_demo.bat`, which targets only `data/orderpilot_demo.db`.

## Configuration and credentials

Copy `.env.example` to `.env` when local configuration is needed. It contains placeholders only. Set `ORDERPILOT_BUSINESS_TIMEZONE` to an IANA timezone; the default is `Asia/Kolkata`. Real AI mode uses an OpenAI Chat Completions-compatible endpoint and requires `ORDERPILOT_AI_MODEL` and `ORDERPILOT_AI_API_KEY`; `ORDERPILOT_AI_API_BASE_URL` and `ORDERPILOT_AI_TIMEOUT_SECONDS` configure the endpoint and timeout. The customer message is sent to that provider only when **Real AI** is explicitly selected. Missing credentials produce an error; the application does not silently fall back to Demo Mode.

The **AI Agent Console** offers deterministic local Demo Mode with documented English, Tamil, and Tanglish examples, plus sample messages for all eight supported intents. Demo Mode does not call an LLM. Its parsing is rule-based and intended for preview/testing, not as a claim of general language accuracy. AI responses are validated with Pydantic. No confidence score is produced because this implementation has no calibrated confidence model; `validation_result` reports only schema and required-field checks. Order status and payment details are returned only for a verified customer or trusted order context. Conversation history is read only within a verified customer's conversation and is never added to the AI provider request.

## Multilingual evaluation (Step 13)

The **Evaluation Reports** page evaluates exactly 30 synthetic messages against the existing parser, orchestrator, and safety router. Runs use an empty in-memory SQLite database and do not read or write `data/orderpilot.db`, create production orders, send Telegram messages, or synchronize Google Sheets. The owner can run the evaluation in explicit Demo Mode without credentials or select Real AI when a provider is configured. Real AI sends all 30 synthetic prompts to the configured endpoint and may incur provider usage; the page requires explicit confirmation. It never silently changes providers.

Run the local deterministic evaluation and save JSON/CSV results under `reports/`:

```powershell
.\venv\Scripts\python.exe -m agent.evaluator --mode "Demo Mode"
```

Real AI is opt-in and requires the private `.env` provider configuration:

```powershell
.\venv\Scripts\python.exe -m agent.evaluator --mode "Real AI"
```

The `ORDERPILOT_MANUAL_PROCESSING_ESTIMATE_SECONDS` setting (default `120`) is an estimated manual baseline per message. Only OrderPilot timings are measured. Metric definitions, denominators, limitations, and report interpretation are documented in [docs/EVALUATION_METHODOLOGY.md](docs/EVALUATION_METHODOLOGY.md). Dataset examples are synthetic; their delivery addresses are test text, not customer records.

## End-to-end and security checks

The test suite uses isolated SQLite databases and mocked external integrations. Run it with:

```powershell
.\venv\Scripts\python.exe -m pytest -v
```

Cross-service order, approval, cancellation, payment, Telegram, Google Sheets, reminder, and summary scenarios are covered in `tests/test_end_to_end.py`. Authorization, audit redaction, customer conversation isolation, invalid inputs, and evaluation export checks are covered in `tests/test_security.py`. A manual UI walkthrough is available in [docs/MANUAL_TEST_CHECKLIST.md](docs/MANUAL_TEST_CHECKLIST.md).

OrderPilot's local owner PIN is a development/demo safeguard, not production authentication. Before exposing this app to other users or a public network, add a trusted identity provider and enforce role-based authorization for every customer and order read/write operation. Demo Mode selects a local parser but does not automatically isolate the application's database; set `ORDERPILOT_DATABASE_URL` to a separate test database for manual demo/testing. Evaluation reports are separately isolated in an empty in-memory database.

## Telegram bot (optional)

Telegram is disabled unless `TELEGRAM_ENABLED=true`. Set the following values in a private `.env` file:

```dotenv
TELEGRAM_BOT_TOKEN=
TELEGRAM_OWNER_CHAT_ID=
TELEGRAM_ENABLED=false
```

In Telegram, use the official **@BotFather** account and `/newbot` to create a bot. Keep its token private and place it only in `.env`. Start a private chat with the bot using `/start`, obtain your private numeric owner chat ID using a trusted local method, then set the owner chat ID and enable the integration. The **Telegram Integration** page can test the actual Bot API connection and start or stop its managed background poller. Alternatively, run the separate worker from the project directory:

```powershell
python -m integrations.telegram_bot --poll
```

The worker exits on Ctrl+C. Run only one poller per bot token: either use the managed controls in Streamlit or the standalone worker, not both. Polling uses bounded network timeouts and stores update offsets and message processing state in SQLite. Telegram uses the same `ORDERPILOT_DEMO_MODE` setting as the rest of the app: with Demo Mode on, messages are parsed locally; otherwise the configured AI provider may receive the message text. Incoming text is processed only in private chats; group messages are ignored to prevent disclosure of private order data. Non-text updates are ignored. Telegram user IDs are not business customer identities: the owner must independently verify a pending link request on the Telegram Integration page before linking it to a customer profile. Account-specific status, payment, and cancellation handling uses the linked profile and the existing orchestrator, safety checks, and approval system.

Outgoing replies are marked delivered only after Telegram confirms a successful `sendMessage` response. A failed or uncertain send is not automatically retried, because the Bot API has no idempotency key for sending and an automatic retry could produce duplicate confirmations. Such messages are marked failed for review. Owner notifications contain only a short workflow/approval summary, not the customer's original message or private details. No bot token is displayed in the UI or application logs.

The **Simulate Telegram message** action in the AI Agent Console is local Demo Mode only. It does not call Telegram, receive an update, or send a message; the page labels this explicitly.

## Background automation (optional)

The **Background Automation** page is owner-only. Scheduled automation is disabled until an authenticated owner enables it and saves the settings. It supports a daily reminder check, delivery-attention alerts, a daily business summary, quiet hours, per-order daily limits, and bounded delivery attempts. The business timezone comes from `ORDERPILOT_BUSINESS_TIMEZONE`; reminder and summary times are saved as non-secret `AgentSetting` values in SQLite.

Run the scheduler separately from Streamlit in a second PowerShell window:

```powershell
.\venv\Scripts\python.exe -m automation.scheduler
```

The runner exits cleanly with Ctrl+C. Do not start a second scheduler process against the same database. A persistent lease and unique job/reminder keys prevent accidental duplicate scheduled runs; when a process stops unexpectedly, the lease expires after a short interval. Streamlit only displays scheduler heartbeats and does not start jobs during page rendering.

Reminder messages are sent only to a customer whose Telegram identity has been independently verified and linked by the owner, or to the configured owner chat for owner alerts. If Telegram is disabled or not configured, reminders and summaries remain available as pending dashboard records. A delivery is marked sent only after Telegram confirms a message ID. Retries are bounded and limited to failures that are safe to retry (such as a confirmed rate-limit rejection or a connect timeout); ambiguous send/read timeouts are not retried automatically because Telegram has no send idempotency key. Existing Telegram conversation replies follow the separate Step 9 delivery behavior.

Manual previews do not send messages. The synthetic demo preview is explicitly labeled, uses no customer/order records, creates no database rows, and makes no Telegram request. Manual reminder execution requires an authenticated owner and an explicit send authorization in the UI. Daily summary previews use persisted records and are saved for dashboard viewing without sending Telegram.

The current order schema records the verified advance already received, not a separately agreed advance-due amount. Therefore, a fully unpaid order can receive a generic payment-due reminder, but OrderPilot does not claim that a particular advance amount is due. Summary reports distinguish confirmed order value, verified payments recorded as completed, and outstanding balances. A complaint/request is counted for owner review only when its Telegram workflow record actually has an owner-review or failed status; the current model does not track resolution of out-of-band conversations.

## Google Sheets synchronization (optional)

SQLite remains the primary database. Google Sheets synchronization is disabled by default and only runs after an owner explicitly tests or starts synchronization from the **Google Sheets Integration** page. Missing credentials do not affect application startup, local order management, or the test suite. Sync status and sanitized attempt history are kept in additive SQLite tables; a failed Google request never deletes or changes the local order. A row is marked synchronized only after the Sheets API confirms its write.

To configure the integration:

1. In Google Cloud Console, create or select a project.
2. Enable the **Google Sheets API** for that project.
3. Create a service account under **IAM & Admin → Service Accounts**. The account only needs access to the spreadsheet you share with it; do not grant broad project roles for this integration.
4. Create and download a JSON key securely. Store it locally in a private location such as `credentials\orderpilot-sheets.json`. Do not paste the JSON or its private key into Copilot Chat, commit it, or put it in a shared workspace.
5. Open the target spreadsheet, share it with the service account's `client_email`, and grant Editor access. Create a worksheet tab named `Orders`, or leave that tab empty for OrderPilot to add its headers on the first write.
6. Copy `.env.example` to `.env` and set:

   ```dotenv
   GOOGLE_SHEETS_ENABLED=true
   GOOGLE_SHEETS_SPREADSHEET_ID=your_spreadsheet_id
   GOOGLE_SERVICE_ACCOUNT_FILE=credentials/orderpilot-sheets.json
   ```

   The spreadsheet ID is the value between `/d/` and `/edit` in the spreadsheet URL. The service-account path can be absolute or relative to the project folder. Never add the JSON contents or private key to `.env`.
7. Install dependencies with `pip install -r requirements.txt`, restart the app, authenticate as the owner, and use **Test Google Sheets connection**. The page reports **Connected** only after Google confirms the request.
8. Use **Sync selected order**, **Sync all eligible orders**, or **Retry failed synchronizations** when appropriate. The first row contains the required order columns. Customer names, phone numbers, delivery addresses, customer notes, and credentials are not exported. Cancelled and incomplete/approval-held orders are not eligible.

If the integration is not configured, the dashboard reports it as disabled or not configured and shows local pending counts; it does not simulate a successful connection. In application Demo Mode, Google Sheets operations are still real external API calls and require explicit consent on the integration page. For production use, replace the local demo-owner PIN workflow with a production identity provider and apply least-privilege access controls to the spreadsheet and service-account key.

## Safety and approvals

The safety layer treats customer messages as untrusted content and flags common instruction overrides, secret requests, discount/price manipulation, and approval-bypass language. A flag is for review, not proof of malicious intent; only validated fields are considered for business actions. Server-side authorization protects order creation, product pricing, payment recording, and cancellation even if a UI control is bypassed. Audit events are persisted with sensitive values redacted.

High-value orders use a configurable default threshold of ₹10,000.00; the default permitted discount threshold is 5%. An authenticated owner can change these non-secret settings on the **Owner Approvals** page. The approval service revalidates the current product, order, or settings before execution and prevents replay of processed requests. Approval requests expire after 24 hours by default.

For local hackathon demos, set a unique `ORDERPILOT_DEMO_OWNER_PIN` value in the private `.env` file to enable the owner approval page. There is deliberately no built-in PIN or production authentication mechanism. This local PIN flow is not suitable for production deployment. Payment approval requires the owner to manually verify evidence; the app does not connect to a payment provider.

Keep real credentials in `.env` or another local secret store and never commit them. `run_demo.bat` enables Demo Mode without requiring credentials.

## Current limitations

- Demo Mode is a deterministic local parser, not a general-purpose language model.
- The evaluation set is small and synthetic; its scores are not production accuracy guarantees.
- Owner authentication is a local PIN intended only for a trusted development/demo environment. Customer and order pages are not protected by a production login system.
- Telegram and Google Sheets are optional real integrations. They remain inactive unless configured and explicitly used; Demo Mode does not simulate their success.
- No payment provider, inventory tracking, production identity provider, or deployment automation is included.
