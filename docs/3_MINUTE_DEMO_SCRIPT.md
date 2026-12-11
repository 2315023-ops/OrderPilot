# Three-Minute OrderPilot Demo Script

Use Demo Mode and an isolated database. Do not trigger Telegram or Google Sheets during the presentation unless the audience has explicitly approved a real external call. The dashboard and approval pages should show actual records or their empty states.

## 0:00-0:25 - Problem

**Say:** "Small businesses often receive orders as short, informal messages in different languages. Staff have to interpret them, chase missing details, and manually keep the order book updated. A chatbot reply alone does not solve that operational workflow."

**Action:** Show the OrderPilot title and briefly point to the sidebar.

## 0:25-0:50 - Introduce OrderPilot

**Say:** "OrderPilot is a multilingual order-management agent built around a real SQLite-backed workflow. It parses messages, checks what is missing, routes the request safely, and keeps owner approval in the loop. This run is in local Demo Mode; optional integrations are not being represented as active."

**Action:** Open Dashboard. Point out the Demo Mode and integration status labels. Use only visible persisted totals; if there are no records, say that the demo database is empty.

## 0:50-1:35 - Message processing

**Say:** "The Agent Console accepts English, Tamil, and Tanglish. I can choose a built-in language sample and see the detected language, intent, extracted fields, safety checks, and workflow status."

**Action:** Open Agent Console, select a built-in Tamil or Tanglish language sample, and choose **Run workflow**. Point to the five-step workflow path. Do not describe the parser as a general AI model when Demo Mode is selected.

## 1:35-2:05 - Clarification and approval

**Say:** "If information is incomplete, OrderPilot pauses and asks for clarification instead of creating an incomplete order. More sensitive actions are held for owner approval; a message cannot approve itself."

**Action:** Enter `Please place an order.` as a custom message and run the workflow. Point to missing fields and the clarification status. Open Owner Approvals and explain the local owner-review controls. If there are no pending requests, show the honest empty state rather than inventing one.

## 2:05-2:30 - Dashboard and records

**Say:** "The dashboard is backed by persisted records. Verified payments are separated from outstanding balances, and integration status distinguishes configured from actually verified."

**Action:** Return to Dashboard. Point to order, approval, and delivery metrics and the Google Sheets status. If the demo database is empty, explain the empty state rather than adding unlabelled sample business records.

## 2:30-2:50 - Evaluation evidence

**Say:** "We also evaluate the parser against a fixed set of synthetic multilingual messages. The saved report shows actual denominators, measured timing, and any failed cases. These results are a small Demo Mode benchmark, not a production guarantee."

**Action:** Open Evaluation Reports and show the latest stored run. The repository currently contains a 30-message Demo Mode run with 0 failed cases; use the latest report's actual metrics if you rerun it before the event.

## 2:50-3:00 - Close

**Say:** "OrderPilot connects multilingual understanding to business workflows, safe approvals, and measurable outcomes. The goal is to reduce manual coordination while keeping important decisions under owner control."

**Action:** Finish on the Agent Console or Dashboard. Do not claim a saved order, external delivery, or verified integration unless the screen confirms it.
