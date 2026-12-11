# OrderPilot Project Pitch

## Problem

Small businesses receive orders through unstructured messages across languages and spend time manually recording products, quantities, delivery details, and follow-up actions. Important information can be missing or ambiguous, while cancellations and payment claims need careful human review.

## Solution

OrderPilot turns an incoming message into a structured workflow. It identifies language and intent, extracts order details, checks what information is missing, asks for clarification when needed, routes work to existing business services, and records approved actions in SQLite with an audit trail.

## Innovation

- **Tamil, Tanglish, and English message handling:** the parser recognizes supported multilingual patterns and exposes extracted fields for review.
- **Multi-step orchestration:** a message passes through parsing, safety checks, intent routing, and relevant business services rather than receiving only a free-form chat response.
- **Context-aware clarification:** incomplete or ambiguous details pause order processing instead of creating an incomplete order.
- **Human approval and safety:** sensitive actions such as cancellation and payment confirmation require an owner decision.
- **Optional business integrations:** Telegram, Google Sheets, and APScheduler can be configured independently; SQLite remains the source of truth.
- **Measurable evaluation:** a fixed synthetic dataset and repeatable reports expose actual parser outcomes and failed cases.

## Why this is more than a normal chatbot

A normal chatbot can reply with text. OrderPilot connects structured message interpretation to an existing catalog, customer context, order workflow, approval controls, database records, and audit history. It can pause when a request is unclear and does not treat an unverified payment claim as proof. Its external integrations are opt-in and its evaluation results are reported with their denominators and limitations.

Demo Mode uses deterministic local parsing. It is not a general language model and its synthetic evaluation scores should not be interpreted as production accuracy. Owner authentication is a local PIN only; the app is not ready for public or production use without broader authentication and authorization.
