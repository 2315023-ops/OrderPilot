# OrderPilot Manual Smoke-Test Checklist

## Safety before testing

- [ ] Run from the OrderPilot project directory and activate the intended virtual environment.
- [ ] For local smoke tests, use a test database by setting `ORDERPILOT_DATABASE_URL` to a separate SQLite path. Do not use or overwrite a production database.
- [ ] For the prepared demo, use `.\run_demo.bat`; it selects `data/orderpilot_demo.db` and idempotently seeds synthetic records without selecting the default database.
- [ ] Keep `.env`, Telegram bot tokens, AI keys, and Google service-account JSON private. Never paste credentials into chat or screenshots.
- [ ] Use synthetic customer details and test products. Do not send test messages to real customers.
- [ ] Confirm Demo Mode is enabled unless you intentionally want to use a configured external AI provider.

## Application and local data

- [ ] Start the app with `streamlit run app.py` or `.\run_demo.bat`.
- [ ] Confirm the sidebar shows the expected Demo Mode/provider state.
- [ ] Check the shared page styling, sidebar navigation, and tables at both normal and narrow browser widths.
- [ ] Open **Dashboard**. Confirm it loads with an empty database and shows an empty state instead of fabricated metrics.
- [ ] Create a synthetic customer using **Customers** and confirm it appears in the customer list.
- [ ] Create a synthetic product using **Products** and confirm the request is pending owner approval.
- [ ] Open **Owner Approvals**. Authenticate with the locally configured owner PIN, approve the product request, and reject a separate test request. Confirm only the approved action is applied.
- [ ] Create a test order using **Orders**. Confirm its total is derived from the product price and quantity.
- [ ] Reopen Dashboard and confirm its totals and recent order activity reflect the records just created.
- [ ] Review the audit history and confirm it contains the corresponding events without credentials, passwords, or unnecessary customer message content.

## Agent, messaging, and integrations

- [ ] Open **Agent Console** and process a synthetic English order request. Confirm extracted details and proposed workflow match the input.
- [ ] Submit an incomplete order request. Confirm a clarification question appears and no order is created.
- [ ] Submit synthetic Tamil and Tanglish requests. Confirm the detected language, extracted values, and any clarification needed.
- [ ] Try a prompt-injection-style message. Confirm it is flagged and held for owner review rather than bypassing safety or approval rules.
- [ ] In **Agent Console**, use **Simulate Telegram message**. Confirm the interface labels it as simulated and no real Telegram message is sent.
- [ ] Open **Telegram Integration** without credentials. Confirm the token is not displayed and the integration is not represented as connected.
- [ ] Open **Google Sheets Integration** without credentials. Confirm it reports Disabled/Not configured (not Connected) and local SQLite orders remain available.
- [ ] Open **Background Automation** as owner. Preview a reminder before any send action; verify the preview does not contact Telegram.
- [ ] Open **Evaluation Reports** as owner, run Demo Mode, and confirm the provider and synthetic dataset are identified in the report.
- [ ] Confirm demo-seeded customers are labeled `DEMO`, demo products are labeled in the product list, and seeded order numbers begin with `DEMO-ORD-`.
- [ ] Download both CSV and JSON reports and confirm they contain evaluation results, not real customer data or secrets.

## Checks requiring external credentials or deliberate external actions

- [ ] **Real AI evaluation (optional):** requires a configured AI provider and explicit consent; it sends the 30 synthetic prompts to that provider and may incur charges.
- [ ] **Live Telegram (optional):** requires Telegram to be enabled, a bot token, and a verified owner/customer chat. Use a private test bot/chat only. Never test against real customers without consent.
- [ ] **Google Sheets (optional):** requires a service account, enabled Sheets API, spreadsheet ID, and the spreadsheet shared with that service account. Use a non-production test spreadsheet and explicitly initiate sync.
- [ ] **Scheduled reminder delivery (optional):** requires automation enabled, owner authorization, and configured Telegram routes. Use a verified test identity and ensure quiet hours and duplicate limits are respected.
- [ ] Do not enable external delivery merely to check a page's configuration status. Not-configured and simulated states can be verified without credentials.
