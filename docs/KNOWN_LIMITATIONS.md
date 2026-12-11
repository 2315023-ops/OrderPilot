# Known Limitations

OrderPilot is a local hackathon prototype. Passing automated tests does not establish production readiness or guarantee behavior on arbitrary customer messages.

## Identity, authorization, and deployment

- There is no application-wide production identity provider or role-based login for every page. Several customer, product, and order views are accessible in the local Streamlit app without production authentication.
- The local owner PIN protects selected approval and integration actions only. It is not a production authentication mechanism.
- Authorization coverage is not uniform across every service operation. Do not expose the app or use it as a multi-tenant service with untrusted users.
- Production deployment, monitoring, backup, retention, incident response, and operational hardening are not included.

## Message understanding and AI

- Demo Mode uses a deterministic parser and finite patterns. It is not a general-purpose Tamil, Tanglish, or English language model.
- Real AI mode requires a configured compatible provider, model, API key, network access, and explicit operator selection. Submitted message text is sent to that provider.
- Extraction can be incomplete or incorrect. Review parsed values, catalog matches, clarification needs, safety flags, and approval requests before acting.
- The application has no calibrated confidence score and does not expose private chain-of-thought.

## Integrations and payment

- Telegram requires a real bot token, owner configuration, network access, and verified identity links. Automated tests use mocked API responses; Demo Mode does not simulate successful Telegram delivery.
- Google Sheets requires a service account, enabled API, spreadsheet ID, permissions, and network access. SQLite remains the source of truth; tests use mocked API behavior.
- Payment status is not verified by a payment provider. Only an authorized owner may confirm payment after manually reviewing evidence.
- Reminder delivery and daily-summary delivery require configured automation and approved delivery routes. Preview or disabled states do not send messages.

## Data, evaluation, and workflow coverage

- The evaluation set consists of 30 synthetic messages. Its measured results are useful for repeatable regression checks only and do not estimate production accuracy or represent all dialects and business cases.
- Demo customers, products, orders, and prompts are synthetic. The demo seeder targets only `data/orderpilot_demo.db`; it does not seed or reset the default `data/orderpilot.db`. The generated database is intentionally excluded from the submission ZIP.
- Inventory quantity tracking is not implemented.
- Product and order examples are not a substitute for configuring a real business catalog, tax rules, delivery areas, or pricing policies.
- The current integration and automation workflows depend on external services when enabled; availability, rate limits, credentials, and provider-side changes can affect them.

## Submission evidence

- Use the actual result files under `reports/` and the current test command output. Do not reuse stale report values as if they were produced by a later run.
- No benchmark claim, business savings, user count, or production performance guarantee is implied by a local demo or synthetic evaluation.
