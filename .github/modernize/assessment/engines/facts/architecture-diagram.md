# Architecture Diagram

OrderPilot is a local Python application with a Streamlit UI, service-oriented workflows, SQLite persistence, and optional external integrations.

## Application Architecture

<!-- mermaid-checked: no \n, no em-dash/en-dash, no {} in labels, subgraphs are id["label"], arrows are -->|"label"|, all subgraphs closed by end, ids unique -->
```mermaid
flowchart TD
    subgraph Inputs["Message channels"]
        Customer["Customer message"]
        Streamlit["Streamlit UI"]
        Telegram["Telegram integration"]
    end
    subgraph Agent["Agent workflow"]
        Orchestrator["Message orchestrator"]
        Parser["Multilingual parser"]
        Safety["Safety checks"]
        Router["Intent router"]
        Provider["Optional AI provider"]
    end
    subgraph Services["Business services"]
        Business["Customer product and order services"]
        Approval["Owner approval service"]
        Audit["Audit service"]
        Sync["Google Sheets sync"]
        Automation["Reminder and summary services"]
    end
    subgraph Data["Data stores and reports"]
        SQLite[("Primary SQLite database")]
        EvalDB[("In-memory evaluation database")]
        Reports["Evaluation JSON and CSV"]
    end
    subgraph External["External services"]
        Sheets["Google Sheets API"]
        TelegramAPI["Telegram Bot API"]
        Scheduler["APScheduler worker"]
    end
    subgraph Eval["Evaluation"]
        Evaluator["Evaluation runner"]
    end

    Customer --> Streamlit
    Customer --> Telegram
    Streamlit --> Orchestrator
    Telegram --> Orchestrator
    Orchestrator --> Parser
    Parser --> Orchestrator
    Parser -.->|"explicit Real AI mode"| Provider
    Orchestrator --> Safety
    Safety --> Router
    Router --> Business
    Business --> Approval
    Approval --> Business
    Business --> SQLite
    Approval --> SQLite
    Business --> Audit
    Approval --> Audit
    Audit --> SQLite
    Sync --> SQLite
    Sync --> Sheets
    Scheduler --> Automation
    Automation --> SQLite
    Automation --> TelegramAPI
    Evaluator --> Parser
    Evaluator --> Safety
    Evaluator --> EvalDB
    Evaluator --> Reports
```

### Technology Stack Summary

| Layer | Technology | Version | Purpose |
| --- | --- | --- | --- |
| Runtime | Python | 3.13.x workspace runtime | Application code |
| UI | Streamlit | `>=1.40,<2.0` | Local multipage interface |
| Services and validation | Python, Pydantic | `pydantic >=2.9,<3.0` | Business workflow and schemas |
| Persistence | SQLite, SQLAlchemy | `SQLAlchemy >=2.0,<3.0` | Primary database and ORM |
| Charts and reporting | Plotly, pandas | `plotly >=5.24,<7.0`; `pandas >=2.2,<4.0` | Dashboard and evaluation |
| Automation | APScheduler | `>=3.10,<4.0` | Scheduled jobs |
| Integrations | Requests, Google API client, google-auth | See `requirements.txt` | Optional Telegram and Sheets clients |
| Testing | pytest | `>=8.3,<9.0` | Automated tests |

These are manifest ranges, not a claim that every version in each range has been tested.

### Data Storage & External Services

SQLite is the source of truth for application records and sync history. The optional Google Sheets client writes eligible order data only after explicit owner action and confirmed API success. Telegram polling and notifications use the Bot API only when configured and enabled. Real AI is opt-in. Evaluations use a separate empty in-memory SQLite database and save synthetic reports under `reports/`.

### Key Architectural Decisions

- Streamlit pages invoke Python services directly; there is no separate REST backend.
- The orchestrator evaluates safety before intent routing, while approval requests gate restricted business actions.
- External integrations are optional destinations, not substitutes for SQLite.

## Component Relationships

<!-- mermaid-checked: no \n, no em-dash/en-dash, no {} in labels, subgraphs are id["label"], arrows are -->|"label"|, all subgraphs closed by end, ids unique -->
```mermaid
flowchart LR
    subgraph cUI["Presentation"]
        cShell["Streamlit app shell"]
        cPages["Business pages"]
        cConsole["Agent Console"]
        cOwner["Owner controls"]
    end
    subgraph cAgent["Agent logic"]
        cOrchestrator["Orchestrator"]
        cParser["Message parser"]
        cSafety["Safety checks"]
        cRouter["Intent router"]
    end
    subgraph cBusiness["Backend services"]
        cCustomer["Customer service"]
        cProduct["Product service"]
        cOrder["Order service"]
        cApproval["Approval service"]
        cAudit["Audit service"]
        cSync["Sheets sync service"]
        cReminder["Reminder and summary services"]
        cEvaluator["Evaluation service"]
    end
    subgraph cStores["Storage"]
        cDB[("Application SQLite")]
        cEvalDB[("Evaluation in-memory SQLite")]
        cFiles["Report files"]
    end
    subgraph cInfrastructure["Infrastructure"]
        cBot["Telegram Bot API"]
        cSheets["Google Sheets API"]
        cProvider["Optional AI provider"]
        cScheduler["APScheduler worker"]
    end

    cShell --> cPages
    cPages --> cConsole
    cOwner --> cApproval
    cConsole --> cOrchestrator
    cOrchestrator --> cParser
    cParser --> cOrchestrator
    cParser -.->|"explicit provider mode"| cProvider
    cOrchestrator --> cSafety
    cSafety --> cRouter
    cRouter --> cCustomer
    cRouter --> cProduct
    cRouter --> cOrder
    cOrder --> cApproval
    cApproval --> cOrder
    cApproval --> cProduct
    cCustomer --> cDB
    cProduct --> cDB
    cOrder --> cDB
    cApproval --> cDB
    cCustomer --> cAudit
    cProduct --> cAudit
    cOrder --> cAudit
    cApproval --> cAudit
    cAudit --> cDB
    cSync --> cDB
    cSync --> cSheets
    cReminder --> cDB
    cReminder --> cBot
    cScheduler --> cReminder
    cEvaluator --> cParser
    cEvaluator --> cSafety
    cEvaluator --> cEvalDB
    cEvaluator --> cFiles
```

### Component Inventory

| Component | Layer | Type | Responsibility |
| --- | --- | --- | --- |
| `app.py` | Presentation | Streamlit app | Loads configuration and routes page selection |
| `frontend/dashboard.py` | Presentation | Dashboard | Shows database-backed business metrics |
| `frontend/agent_console.py` | Presentation | Agent page | Accepts a message and presents the workflow outcome |
| `agent/message_parser.py` | Agent logic | Parser | Detects language and extracts message fields |
| `agent/orchestrator.py` | Agent logic | Coordinator | Loads trusted context and coordinates safety and routing |
| `agent/safety.py` | Agent logic | Safety module | Flags unsafe instructions and validates extracted values |
| `agent/router.py` | Agent logic | Intent router | Selects a workflow and handles clarification or approval |
| `backend/services/order_service.py` | Backend | Service | Creates and manages order records |
| `backend/services/approval_service.py` | Backend | Service | Validates and executes owner decisions |
| `backend/services/audit_service.py` | Backend | Service | Persists audit events |
| `backend/services/sync_service.py` | Backend | Service | Tracks SQLite-to-Sheets synchronization |
| `backend/services/evaluation_service.py` | Backend | Service | Runs and exports isolated evaluation results |
| `backend/database.py` and `backend/models.py` | Data access | ORM | Configure sessions and SQLite mappings |
| `integrations/telegram_bot.py` | Infrastructure | Client | Polls Telegram and sends confirmed messages |
| `integrations/google_sheets.py` | Infrastructure | Client | Authenticates to Sheets with a configured service account |
| `automation/scheduler.py` | Infrastructure | Worker | Runs scheduled reminder and summary jobs |
