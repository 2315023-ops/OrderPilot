# OrderPilot Architecture

OrderPilot is a local Python application with a Streamlit presentation layer, service-oriented business workflows, and SQLite persistence. Optional external integrations are deliberately separate from the primary database and are only used when configured and explicitly invoked.

## Application Architecture

<!-- mermaid-checked: no \n, no em-dash/en-dash, no {} in labels, subgraphs are id["label"], arrows are -->|"label"|, all subgraphs closed by end, ids unique -->
```mermaid
flowchart TD
    subgraph Channels["Customer channels"]
        Customer["Customer message"]
        Streamlit["Streamlit workspace"]
        Telegram["Telegram bot integration"]
    end
    subgraph AgentLayer["Agent workflow"]
        Orchestrator["Agent orchestrator"]
        Parser["Multilingual message parser"]
        Provider["Optional AI provider"]
        Safety["Safety assessment"]
        Router["Intent router"]
    end
    subgraph BusinessLayer["Business services"]
        Services["Customer product and order services"]
        Approval["Owner approval service"]
        Audit["Audit logging service"]
        Sync["Google Sheets sync service"]
        Reminder["Reminder and summary services"]
    end
    subgraph StorageLayer["Local storage"]
        DB[("SQLite database")]
        Reports["Evaluation JSON and CSV reports"]
        Sandbox[("Evaluation in-memory SQLite")]
    end
    subgraph ExternalLayer["Optional external systems"]
        Sheets["Google Sheets API"]
        TelegramAPI["Telegram Bot API"]
        Scheduler["APScheduler runner"]
    end
    subgraph EvaluationLayer["Evaluation"]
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
    Router --> Services
    Services --> Approval
    Approval --> Services
    Services --> DB
    Approval --> DB
    Services --> Audit
    Approval --> Audit
    Audit --> DB
    Sync --> DB
    Sync --> Sheets
    Scheduler --> Reminder
    Reminder --> TelegramAPI
    Reminder --> DB
    Evaluator --> Parser
    Evaluator --> Safety
    Evaluator --> Sandbox
    Evaluator --> Reports
```

The orchestrator calls the parser and safety assessment, then passes validated intent and trusted context to the router. The safety assessment is evaluated before business routing; restricted operations create owner approval requests and are executed only after approval. Service and audit records are persisted to SQLite. Telegram polling is optional, and outgoing messages are sent only by explicitly enabled workflows. Google Sheets is an optional destination; SQLite remains authoritative. Evaluation uses an isolated in-memory database and writes report files separately.

### Technology Stack Summary

| Layer | Technology | Version | Purpose |
| --- | --- | --- | --- |
| Runtime | Python | 3.13.x verified in the workspace | Application and service code |
| UI | Streamlit | `>=1.40,<2.0` | Local multipage interface |
| Business services | Python, Pydantic | `pydantic >=2.9,<3.0` | Validation and workflow contracts |
| Persistence | SQLite, SQLAlchemy | `SQLAlchemy >=2.0,<3.0` | Local relational storage and ORM |
| Charts and reporting | Plotly, pandas | `plotly >=5.24,<7.0`; `pandas >=2.2,<4.0` | Dashboard charts and evaluation exports |
| Automation | APScheduler | `>=3.10,<4.0` | Separate scheduled reminder and summary worker |
| External HTTP | requests | `>=2.32,<3.0` | Telegram Bot API communication |
| Google integration | Google Sheets API client, google-auth | `google-api-python-client >=2.150,<3.0`; `google-auth >=2.36,<3.0` | Optional service-account based Sheets access |
| Configuration | python-dotenv | `>=1.0,<2.0` | Local environment loading |
| Tests | pytest | `>=8.3,<9.0` | Automated unit, service, and integration tests |

Version values above are the declared dependency ranges, not a claim that every possible version in a range has been separately validated.

### Data Storage & External Services

SQLite is the primary store for customers, products, orders, payments, approvals, audit events, Telegram state, reminders, synchronization status, and scheduler state. Database initialization creates missing tables and applies additive or record-preserving migrations. Google Sheets receives only eligible order fields and is never the source of truth. Telegram is used only when its Bot API configuration is enabled. The optional AI provider is called only when Real AI is explicitly selected. Evaluation runs use an empty in-memory SQLite database and persist synthetic results as JSON and CSV under `reports/`.

### Key Architectural Decisions

- Streamlit pages call backend services directly; there is no separate HTTP API layer.
- SQLite remains authoritative; Google Sheets and Telegram are optional external integrations.
- Safety checks, server-side approval rules, and audit recording are part of workflow execution rather than decorative UI-only checks.

## Component Relationships

<!-- mermaid-checked: no \n, no em-dash/en-dash, no {} in labels, subgraphs are id["label"], arrows are -->|"label"|, all subgraphs closed by end, ids unique -->
```mermaid
flowchart LR
    subgraph cPresentation["Presentation"]
        cApp["Streamlit app shell"]
        cPages["Dashboard and business pages"]
        cConsole["Agent Console"]
        cOwnerUI["Owner approval and integration pages"]
    end
    subgraph cAgent["Agent logic"]
        cOrchestrator["Message orchestrator"]
        cParser["Message parser"]
        cSafety["Safety checks"]
        cRouter["Intent router"]
    end
    subgraph cServices["Backend services"]
        cCustomerService["Customer service"]
        cProductService["Product service"]
        cOrderService["Order service"]
        cApprovalService["Approval service"]
        cAuditService["Audit service"]
        cSyncService["Sheets sync service"]
        cAutomationService["Reminder and summary services"]
        cEvaluationService["Evaluation service"]
    end
    subgraph cData["Data and reports"]
        cDatabase[("SQLAlchemy and SQLite")]
        cEvalDB[("In-memory evaluation SQLite")]
        cReportFiles["Evaluation reports"]
    end
    subgraph cExternal["External integrations"]
        cTelegram["Telegram Bot API"]
        cSheets["Google Sheets API"]
        cProvider["Optional AI provider"]
        cScheduler["APScheduler process"]
    end

    cApp --> cPages
    cPages --> cConsole
    cConsole --> cOrchestrator
    cOwnerUI --> cApprovalService
    cOrchestrator --> cParser
    cParser --> cOrchestrator
    cOrchestrator --> cSafety
    cSafety --> cRouter
    cRouter --> cCustomerService
    cRouter --> cProductService
    cRouter --> cOrderService
    cOrderService --> cApprovalService
    cApprovalService --> cOrderService
    cApprovalService --> cProductService
    cCustomerService --> cDatabase
    cProductService --> cDatabase
    cOrderService --> cDatabase
    cApprovalService --> cDatabase
    cCustomerService --> cAuditService
    cProductService --> cAuditService
    cOrderService --> cAuditService
    cApprovalService --> cAuditService
    cAuditService --> cDatabase
    cSyncService --> cDatabase
    cSyncService --> cSheets
    cAutomationService --> cDatabase
    cAutomationService --> cTelegram
    cScheduler --> cAutomationService
    cParser -.->|"explicit provider mode"| cProvider
    cEvaluationService --> cParser
    cEvaluationService --> cSafety
    cEvaluationService --> cReportFiles
    cEvaluationService --> cEvalDB
```

### Component Inventory

| Component | Layer | Type | Responsibility |
| --- | --- | --- | --- |
| `app.py` | Presentation | Streamlit entry point | Loads configuration, initializes the database, and dispatches sidebar navigation |
| `frontend/dashboard.py` | Presentation | Streamlit page | Reads and displays persisted order, payment, approval, delivery, audit, and sync metrics |
| `frontend/agent_console.py` | Presentation | Streamlit page | Collects a message and displays the structured workflow result |
| `agent/message_parser.py` | Agent logic | Parser | Detects language and extracts message fields using Demo Mode or explicitly selected provider |
| `agent/orchestrator.py` | Agent logic | Orchestrator | Loads trusted context, invokes parsing and safety, and calls the intent router |
| `agent/safety.py` | Agent logic | Safety module | Flags risky instructions and validates extracted values |
| `agent/router.py` | Agent logic | Intent router | Selects a business workflow and applies clarification/approval gates |
| `backend/services/customer_service.py` | Backend | Service | Creates, searches, updates, and deletes customer records |
| `backend/services/product_service.py` | Backend | Service | Manages product catalog and availability |
| `backend/services/order_service.py` | Backend | Service | Creates, searches, updates, and summarizes orders and payments |
| `backend/services/approval_service.py` | Backend | Service | Creates, validates, and executes owner approval requests |
| `backend/services/audit_service.py` | Backend | Service | Persists workflow, approval, and integration audit events |
| `backend/services/sync_service.py` | Backend | Service | Tracks and runs eligible SQLite-to-Sheets synchronization |
| `backend/services/reminder_service.py` | Backend | Service | Prepares, retries, and records reminder deliveries |
| `backend/services/evaluation_service.py` | Backend | Service | Runs isolated evaluations and exports JSON/CSV reports |
| `backend/database.py` and `backend/models.py` | Data access | ORM and schema | Build SQLAlchemy sessions, ORM mappings, and record-preserving initialization |
| `integrations/telegram_bot.py` | Infrastructure | Integration client | Polls Telegram and sends confirmed Bot API messages |
| `integrations/google_sheets.py` | Infrastructure | Integration client | Authenticates to Google Sheets using a configured service account |
| `automation/scheduler.py` | Infrastructure | Worker | Runs scheduled business jobs with persisted run state |
