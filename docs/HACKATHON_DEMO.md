# Hackathon Demo Preparation

## Safe setup

1. Install dependencies and configure a unique local owner PIN in a private `.env` file if the demo needs approval controls.
2. Start the isolated demo environment in PowerShell from the project directory:

   ```powershell
   .\run_demo.bat
   ```

   The launcher selects `data/orderpilot_demo.db`, enables the deterministic local parser, and runs `python -m scripts.initialize_demo_data` before Streamlit. The seeder adds missing synthetic fixtures and refuses to overwrite conflicting records. It does not use or reset `data/orderpilot.db`.
3. Keep Telegram and Google Sheets disabled unless the presentation intentionally includes a real external API call. Demo Mode does not simulate either integration.
4. Do not copy production data into the demo database. The sample customers and orders use synthetic names, phone numbers, addresses, prices, and a visible `DEMO` label.
5. Open the dashboard and Agent Console once before presenting. Verify the mode label and check that no real integration is shown as connected unless it was actually verified.

## Recommended demonstration flow

1. Start on Dashboard. Explain that metrics are read from SQLite and show the actual current records or honest empty states.
2. Open Agent Console and select one of the built-in language samples. Run it in Demo Mode and point out language, intent, extracted fields, clarification state, safety checks, and next action.
3. Run a message that lacks required delivery details. Show that the workflow pauses for clarification rather than creating an incomplete order.
4. Select `DEMO - Asha` and submit the Tanglish order sample for chocolate cake. The seeded catalog price makes this a high-value request; show the pending owner-approval state, then approve it only if the owner PIN has been configured. The order is not saved before approval.
5. Open Owner Approvals to explain that cancellations, payment confirmation, product price changes, and configured high-value actions require owner review.
6. Open Evaluation Reports and show the most recent saved run. Read the provider mode, sample count, actual score denominators, timing, and failed cases aloud.
7. Finish by showing integration status. Do not trigger Telegram or Google Sheets without explicit permission to make real external requests.

## Expected outputs

- Demo Mode identifies the deterministic local parser and needs no AI credentials.
- Parsed workflow shows the extracted fields and an execution state such as clarification needed, awaiting owner, or completed.
- A missing required field prevents premature order creation.
- Integration labels distinguish not configured, configured but not verified, verified, disabled, and failure.
- Evaluation results are read from the saved report; they are not hardcoded presentation values.

## Evaluation evidence

The repository includes a persisted Demo Mode run at [reports/](../reports/). The saved JSON/CSV are the source of truth for counts, accuracy denominators, timing, and failed cases. They describe a small synthetic dataset, not production users or general language performance. If a new run is generated, present the new report's values instead of copying old values into slides.

## Limitations

The local owner PIN is not production authentication. Demo fixtures are isolated in `data/orderpilot_demo.db`; they are not included in the submission ZIP. Telegram and Google Sheets are optional real integrations; no external success is simulated. The evaluation uses synthetic prompts and an in-memory database.
