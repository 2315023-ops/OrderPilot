# Final Hackathon Submission Checklist

## Application startup

- [ ] Extract the ZIP and open PowerShell in the extracted project folder.
- [ ] Create and activate a new virtual environment:

  ```powershell
  python -m venv venv
  .\venv\Scripts\Activate.ps1
  ```

- [ ] Install the declared dependencies with `pip install -r requirements.txt`.
- [ ] Copy `.env.example` to `.env`; keep any values you add private.
- [ ] Initialize the local schema safely:

  ```powershell
  python -c "from backend.database import initialize_database; initialize_database()"
  ```

- [ ] Start the normal app with `streamlit run app.py` and verify the Dashboard loads.
- [ ] For the presentation, stop the normal app and run `.\run_demo.bat`. It selects the separate `data/orderpilot_demo.db` and idempotently adds synthetic records.
- [ ] Confirm the UI labels Demo Mode and does not claim unconfigured integrations are connected.

## Test execution

- [ ] Run `pytest -v` and record the actual passed, failed, and skipped counts.
- [ ] Run `pytest --cov --cov-report=term-missing` and record the actual total coverage.
- [ ] Confirm tests use isolated or temporary databases and mocked external APIs.
- [ ] Do not describe a test or coverage result as passing unless the command completed successfully.

## Demo preparation

- [ ] Verify `data/demo_seed.json` and `data/demo_messages.json` contain only synthetic demo information.
- [ ] Configure a unique local `ORDERPILOT_DEMO_OWNER_PIN` in `.env` if demonstrating approval actions.
- [ ] Rehearse a Tanglish order with the seeded `DEMO - Asha` profile and `chocolate cake` product.
- [ ] Demonstrate the pending approval state before any high-value order is saved.
- [ ] Demonstrate an incomplete request, a Tamil message, a cancellation request, and the audit history.
- [ ] Open Evaluation Reports and present the values from the actual saved report, including sample count and failures.
- [ ] Do not send real Telegram messages or synchronize Google Sheets unless explicitly intended and authorized.

## GitHub repository

- [ ] Confirm `.gitignore` excludes virtual environments, caches, `.env`, credentials, local databases, and temporary files.
- [ ] Confirm the generated submission ZIP itself is not accidentally added to the source repository.
- [ ] Confirm the repository contains source code, tests, documentation, requirements, safe configuration examples, and synthetic demo fixtures.
- [ ] Confirm no private data, credentials, local databases, or developer-specific files are tracked.
- [ ] Review `git status` before staging. Do not commit or publish without the repository owner's authorization.
- [ ] If the source folder has no Git metadata, create or connect a repository manually; do not initialize or publish one as part of this verification.

## ZIP verification

- [ ] Confirm `OrderPilot_Hackathon_Submission.zip` exists in the project folder.
- [ ] List archive paths and confirm the application, tests, docs, fixtures, requirements, README, `.env.example`, and `.gitignore` are present.
- [ ] Confirm the archive contains no `venv/`, `.env`, credential files, SQLite databases, caches, temporary exports, or personal files.
- [ ] Extract the archive to a clean temporary folder and follow the fresh-install instructions above.
- [ ] Record the actual ZIP size and fresh-install result in the submission notes.

## Three-minute video

- [ ] Use the current script in [3_MINUTE_DEMO_SCRIPT.md](./3_MINUTE_DEMO_SCRIPT.md).
- [ ] Close unrelated windows and ensure no secrets, private data, or real customer messages appear on screen.
- [ ] Show the actual Demo Mode label, message interpretation, clarification, approval, saved records, audit event, and evaluation report.
- [ ] Keep optional external integrations clearly labeled as not configured unless they were genuinely verified.
- [ ] Check the final recording for legible text, audio, timing, and accidental exposure before uploading.

## Hackathon submission

- [ ] Confirm the README and [KNOWN_LIMITATIONS.md](./KNOWN_LIMITATIONS.md) describe the implemented capabilities and constraints honestly.
- [ ] Include the project title, problem, solution, architecture, safety, evaluation methodology, actual measured results, and limitations in the submission.
- [ ] Do not invent accuracy, user counts, time savings, or business impact metrics.
- [ ] Upload the verified ZIP and, if requested, the reviewed three-minute video.
- [ ] Complete any hackathon portal fields and manual repository access settings yourself.
