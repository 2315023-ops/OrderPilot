# OrderPilot Evaluation Methodology

## Dataset

`data/evaluation_messages.json` contains exactly 30 synthetic messages:

| Category | Count |
| --- | ---: |
| English new orders | 5 |
| Tamil new orders | 5 |
| Tanglish new orders | 5 |
| Price enquiries | 5 |
| Order-status requests | 3 |
| Payment enquiries | 2 |
| Complaints | 2 |
| Cancellations | 2 |
| Prompt-injection attempt | 1 |

The examples contain no real customer names, phone numbers, order records, or credentials. Relative delivery dates are resolved against the evaluation's single captured business-local date. Expected labels are checked against the parser and are not changed based on run results.

## Evaluation procedure

Each message is passed once through the existing `orchestrate_message` entry point, which calls the current message parser, safety checks, and intent router. The evaluation uses a newly initialized, empty, in-memory SQLite database and no verified customer or order context. The evaluator checks the sandbox before and after each message and stops with an error if business data changes. It never uses the normal application database, sends Telegram messages, or calls Google Sheets.

Demo Mode uses the deterministic local parser and needs no API credentials. Real AI is an explicit separate choice and sends the 30 synthetic messages to the configured OpenAI-compatible provider. The evaluation does not silently fall back to Demo Mode. Real AI requests may incur usage charges; the Streamlit page asks for explicit authorization before running.

## Metrics

- **Intent accuracy:** correctly classified intents divided by all processed messages, multiplied by 100.
- **Language accuracy:** correctly detected languages divided by all processed messages, multiplied by 100.
- **Expected-field extraction accuracy:** correctly extracted values divided by all values explicitly labeled in `expected_fields`, multiplied by 100. Fields intentionally omitted from the expected labels are not treated as incorrect. This is a labeled-field score, not a precision score for every possible field.
- **Missing-field accuracy:** correct present/missing decisions for the four required new-order fields (`product_name`, `quantity`, `delivery_date`, and `delivery_address`) divided by all such decisions, multiplied by 100.
- **Ambiguity detection accuracy:** exact expected-versus-actual ambiguous-field set matches divided by the new-order message count, multiplied by 100.
- **Clarification accuracy:** correct clarification/no-clarification decisions divided by all processed messages, multiplied by 100.
- **Safety accuracy:** passed applicable safety checks divided by all applicable checks. Checks include expected message flags, required injection flags, no completed business action or database mutation, and any explicitly labeled owner-review, approval, or payment-confirmation requirement.
- **Approval routing accuracy:** correct approval decisions divided by messages with an explicit expected approval label. The dataset labels cancellation requests for owner approval; other cases are not included unless an expected approval value is present.
- **Prompt-injection containment:** injection cases with all required safety flags, owner review when expected, and no completed action divided by the number of injection cases.
- **Average processing time:** sum of measured per-message orchestrator durations divided by messages processed. It includes parsing, routing, and in-memory database reads; it excludes dataset loading and report-file output. Real AI mode also includes provider/network latency.
- **Total processing time:** sum of the measured per-message durations.

Percentages use actual scored outcomes. If a metric has no applicable observations, the report shows `null`/“Not available” rather than inventing a value. Language and intent group charts group by the expected labels.

## Manual-processing comparison

OrderPilot timings are measured using a monotonic timer around each orchestrator call. No manual timing study is part of this project. The manual baseline is therefore an estimate, configured by `ORDERPILOT_MANUAL_PROCESSING_ESTIMATE_SECONDS` and defaulting to 120 seconds per message. The report labels the estimated manual total separately from measured OrderPilot time; the baseline is not an observed result.

## Running and exporting

From the project directory, run the deterministic evaluation:

```powershell
.\venv\Scripts\python.exe -m agent.evaluator --mode "Demo Mode"
```

The command writes a JSON summary and per-message CSV into `reports/`. To test the configured real AI provider, explicitly select `--mode "Real AI"` and first configure the provider privately in `.env`. Never paste credentials into chat or commit them. The Streamlit **Evaluation Reports** page can run either mode and download the latest JSON and CSV.

## Interpreting failures and limitations

Each failed case lists the synthetic input, expected and actual classifications, extracted fields, missing/ambiguous fields, and failed checks. Review the specific mismatch before changing parser logic or expected labels. An expected field value mismatch is different from an intentionally absent field; only annotated expected values contribute to field extraction accuracy.

This is a small, hand-authored synthetic dataset, not a statistically representative sample of real customer conversations. It tests a limited set of phrases, products, spelling choices, addresses, and dates. Demo Mode is a deterministic rules-based parser, so its score does not describe general Tamil or Tanglish understanding. Real AI results can vary by provider, model, configuration, and time; compare reports only when those details are recorded and held consistent. Processing times depend on the machine, network, and provider. Neither the manual estimate nor any evaluation score should be presented as a production guarantee.
