# OrderPilot User Guide

OrderPilot is a local Streamlit workspace. Pages are selected from the sidebar. Most business records are stored in SQLite; the dashboard and tables show persisted values rather than generated sample data.

## Dashboard

Review current order totals, completed orders, verified payments, outstanding balances, pending approvals, upcoming deliveries, and recent activity. Choose an analytics date range to filter the charts. Top-level totals remain current totals, not date-range totals.

The Integration status area distinguishes Demo Mode, Google Sheets connection state, and Telegram configuration. A Telegram setting marked configured has not necessarily been connectivity-tested. Google Sheets is reported connected only after a real API check or confirmed write. Sync counts and timestamps come from the local database.

## Agent Console

1. Select **Demo Mode** for deterministic local parsing. Select **Real AI** only when a compatible provider is configured and you explicitly want the message sent to that provider.
2. If available, choose verified customer context. It is not inferred from a name or phone number in the message.
3. Choose a documented sample or enter a customer message in English, Tamil, or Tanglish.
4. Select **Run workflow**. The result shows language, intent, extracted fields, missing or ambiguous fields, safety flags, route, and execution status.
5. Follow the workflow outcome. Missing information pauses processing; restricted actions remain pending owner review. Proposed customer replies are previews and are not sent from this page.

The **Simulate Telegram message** control runs a local simulation only. It does not poll Telegram or send an outgoing message.

## Customers

Use **Add customer** to record a name and optional contact details, address, notes, and preferred language. Search to view or edit a record. A customer in use by an order cannot be deleted. Customer information is personal data; use synthetic records for demos and protect local database files.

## Products

Create, search, edit, activate, or deactivate catalog products. Adding a product creates an owner approval request. A product price change also requires approval; edits that do not change the price can be saved directly. Only active products are offered for new orders.

## Orders

Create an order from an existing customer and active product, then search/filter by customer, order number, status, and delivery date. Open an order to edit its details or move it through an allowed status transition.

An order payment entry is a request for owner verification, not proof of payment. Cancellation requests also require owner approval. The order remains unchanged until the corresponding approval is accepted.

## Owner Approvals

This page uses the locally configured `ORDERPILOT_DEMO_OWNER_PIN`. Set a unique value in a private `.env` file and authenticate here to review pending requests, accept or reject them, and inspect approval/audit history. This PIN mechanism is for local demos only; it is not production authentication.

## Telegram Integration

Telegram is optional and disabled by default. Configure a bot token and owner chat ID privately, then use the page's connection test before enabling polling. The page supports owner review of pending identity links and polling lifecycle controls. A Telegram user ID is not treated as a business customer identity until the owner verifies the link.

Real Telegram requests can send messages. Use Demo Mode or mocks for automated tests; do not enable real delivery during a demo unless you intentionally want external messages sent.

## Background Automation

Owner authentication is required. Review or update reminder times, daily summary times, timezone, quiet hours, retry limits, and reminder caps. **Preview due reminders** does not send anything. **Show synthetic demo preview** does not use customer/order records.

Manual reminder execution requires a separate send-authorization checkbox. Telegram delivery is considered successful only when Telegram confirms it. The scheduler runs as a separate process; use one scheduler process per database.

## Google Sheets Integration

SQLite remains authoritative. The page shows configuration and the latest verified connection state, plus pending/failed counts and sync history. The owner can test a real connection, sync one eligible order, sync all eligible orders, or retry failed ones. Customer names, phone numbers, addresses, notes, and credentials are excluded from the spreadsheet.

See [Google Sheets setup](../README.md#google-sheets-synchronization-optional). A successful configuration check does not imply a write has happened. Demo Mode does not simulate Sheets operations; the page asks for consent before making a real external call.

## Evaluation Reports

The evaluation uses 30 synthetic messages and a separate in-memory database. Choose Demo Mode to run without provider credentials. Real AI is opt-in and sends the evaluation prompts to the configured endpoint. Reports include actual run metrics, errors, and per-case results; export JSON or CSV from the page.

Read [Evaluation Methodology](EVALUATION_METHODOLOGY.md) before presenting results. Demo Mode measurements describe this small synthetic test set only.
