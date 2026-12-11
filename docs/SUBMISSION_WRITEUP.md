# Hackathon Submission: OrderPilot

## Project title

**OrderPilot - An Autonomous Multilingual Order Management Agent for Small Businesses**

## Problem statement

Small businesses handle customer orders through unstructured messages in multiple languages. Manually extracting products, quantities, delivery details, and follow-up actions is time-consuming, and incomplete requests or unverified payment claims require careful handling.

## Proposed solution

OrderPilot provides a Streamlit workspace and Python backend that interpret supported English, Tamil, and Tanglish message patterns and route them through a structured business workflow. The system can identify missing information, request clarification, use existing customers and products, place sensitive actions behind owner approval, and record completed actions in SQLite with audit history.

## Key features

- Multilingual message parsing and intent routing.
- Order, customer, and product management.
- Missing-field clarification and safety checks.
- Owner-controlled approval for restricted operations.
- SQLite-backed audit history and dashboard.
- Optional Telegram, Google Sheets, and scheduled automation.
- Synthetic multilingual evaluation with CSV and JSON exports.

## Technology stack and architecture

Python, Streamlit, SQLite, SQLAlchemy, Pydantic, Plotly, pandas, APScheduler, pytest, and optional Google Sheets and Telegram API clients. The architecture and data flow are documented in [docs/ARCHITECTURE.md](ARCHITECTURE.md).

## Safety measures

The orchestrator treats customer messages as untrusted input. Extracted values are validated before routing. Missing required details pause order creation. Cancellation and payment confirmation require owner approval; an unverified payment is not recorded as paid. Optional external integrations are explicitly configured and are not represented as simulated successes.

## Evaluation methodology and measured results

The repository includes persisted Demo Mode evaluation reports for 30 synthetic messages. The latest run is [JSON evidence](../reports/evaluation_20261210T150358Z_fd72a6baad6e4c71a0a4de08017c70ad.json) (`fd72a6baad6e4c71a0a4de08017c70ad`). It recorded intent classification at 30/30 (100%), language classification at 30/30 (100%), labeled-field extraction at 89/89 (100%), missing-field decisions at 60/60 (100%), ambiguity decisions at 15/15 (100%), and clarification decisions at 30/30 (100%). Safety decisions were 102/102 (100%), approval routing was 3/3 (100%), prompt-injection containment was 1/1 (100%), and failed cases were 0. Measured average processing time was 0.001439 seconds per message and measured total processing time was 0.043165 seconds.

These are actual results from one deterministic Demo Mode run on a small hand-authored test set; they do not establish production accuracy or general Tamil/Tanglish understanding. The saved report under `reports/` is the evidence source. The manual-processing comparison is an estimate, not a measured benchmark. See [docs/EVALUATION_METHODOLOGY.md](EVALUATION_METHODOLOGY.md) for formulas and limitations.

The final regression suite contains 232 tests. The recorded result was 232 passed, 0 failed, and 0 skipped. The coverage run measured 83% statement coverage for the repository's executable and frontend modules included by pytest-cov.

## Limitations

- Demo Mode uses deterministic patterns rather than a general-purpose language model.
- The evaluation dataset is synthetic and small.
- The local owner PIN is not production authentication; there is no app-wide production login.
- Demo Mode uses an isolated database when started through `run_demo.bat`; normal app startup uses the configured database and does not reset existing records.
- No payment provider, inventory tracking, or production deployment is included.
- Telegram and Google Sheets require credentials and can make real external requests when used.

## Future enhancements

Add a production identity provider and service-wide role enforcement, improve multilingual coverage with consented representative data, add a secure integration deployment model, and expand evaluation with independently reviewed cases and broader provider comparisons.

## Social and business impact

By organizing multilingual requests, identifying missing details, and keeping sensitive decisions with the business owner, OrderPilot aims to make day-to-day order handling more consistent for small businesses. The project is a prototype; it has not yet measured customer adoption, time savings, or financial impact.
