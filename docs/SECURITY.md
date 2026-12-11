# Security and Data Handling

OrderPilot is intended for local hackathon and development use. It contains meaningful safety checks, but it does not yet provide the identity, authorization, isolation, and operational controls required for a public or production deployment.

## Authentication and authorization

- The Owner Approvals, Google Sheets, Telegram, and automation controls use a locally configured `ORDERPILOT_DEMO_OWNER_PIN`.
- The PIN is read from the environment, compared without displaying it, and is not included in UI status messages. It is a demo safeguard, not a production login.
- There is no application-wide production identity provider. Customer and order operations use service-layer authorization, but the local owner PIN does not provide production-grade identity or session controls.
- Customer list/search and create/update/delete operations require an authenticated owner principal in the service layer. Individual customer profile reads allow the owner or the matching verified customer principal.
- Before production use, add a trusted identity provider and enforce role and record-level authorization consistently across every page and service path. Treat the current application as local-only; do not expose it to untrusted users.

## Approval requirements and payment status

High-value orders, catalog price changes, cancellation, and payment confirmation use approval requests. Approvals are revalidated before execution and processed requests cannot be replayed as new approvals. A reported payment is not recorded as verified until an authorized owner manually reviews and accepts it. There is no payment gateway or automatic payment verification.

## Prompt injection and untrusted content

Customer messages are untrusted input. The safety checks flag known instruction override and approval bypass patterns; parsed fields are validated before routing. A safety flag routes for review; it is not a claim that the sender is malicious. Evaluation prompt-injection cases run against an isolated database and do not call production integrations.

## Credentials and environment configuration

- Keep `.env`, service-account keys, Telegram tokens, provider keys, and private configuration local.
- Copy `.env.example` to `.env`; the example contains placeholders only.
- Do not paste private credentials into Copilot Chat, commit them, or place keys in public logs or screenshots.
- Service-account JSON files, private key formats, local SQLite files, and Streamlit secrets are excluded by `.gitignore`.
- The application displays integration configuration or status without showing credential values.
- Google Sheets exports omit customer names, phone numbers, delivery addresses, customer notes, and credentials.

## Audit logging and privacy

Customer creation, update, and deletion, other business actions, and approval decisions are recorded in SQLite audit history. Customer audit details record changed field names, not customer field values. Sensitive values such as passwords and tokens must not be written to audit details. Review logs and exported reports before sharing them; reports include synthetic evaluation prompts and measured outcomes.

The Agent Console may display the message submitted by the operator and its extracted fields. Only use data the operator is authorized to process. Real AI mode sends the submitted message to the explicitly configured provider; Demo Mode uses a deterministic local parser.

## Demo data and database isolation

`run_demo.bat` explicitly selects `data/orderpilot_demo.db` before initializing synthetic demo fixtures and starting Streamlit. It does not select, reset, or seed the default `data/orderpilot.db`. The initializer is idempotent and aborts its transaction if a fixture key conflicts with existing data. Automated tests and evaluations use temporary or in-memory databases. Normal application startup continues to use the configured database and does not reset existing records.

## Known issues and release blockers

These are known from the previous repository review and have not been remediated in this documentation/UI task:

| Severity | Finding | Status |
| --- | --- | --- |
| High | The local owner PIN is not a production identity provider and does not provide app-wide production authentication/session controls. | Open; restrict to trusted local use until production identity and authorization controls are implemented. |

Do not treat the PIN, the local-only setup, or a passing test suite as a production security certification.
