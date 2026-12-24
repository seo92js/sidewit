# Sidewit

**An AI agent that transforms natural-language queries into executable operations for your applications**

Sidewit currently supports PostgreSQL operations. It reuses saved Tools and generates SQL drafts from schema and business context for uncovered parts of a request. You can save reviewed SQL as reusable Tools. It runs with **one API container and a data directory—no database server required**. The management UI is optional.

Sidewit is not a database proxy: it never connects to a database or executes SQL. Generate uses an LLM and requires review. Saved Tools return the same Operation for the same contract and inputs without an LLM call. Your application decides whether and how to execute it.

**Status: v0.1.0.** [Quick Start](#quick-start) · [Configuration](#configuration) · [API example](#api-example) · [Limitations](#limitations-and-roadmap)

## Features

| Feature | What it does |
|---|---|
| Context | Manage schemas, relations, descriptions, business rules, known values and value aliases; import DDL |
| Generate | Select a matching saved Tool first; otherwise produce SQL drafts, or return `ambiguous` / `unanswerable` |
| Tool plans | Return 1–5 independent operations, reusing saved Tools and generating uncovered parts |
| Static validation | Check statement type, Context tables and columns, parameter contracts, and supported value policies |
| Tools | Save, rename and edit reviewed SQL and input contracts; enable/disable reuse; revalidate after Context changes; invoke deterministically |
| SQL metric contracts | Compile registered aggregates, joins, fixed filters and periods into SQL |
| MCP | Optional `/mcp` endpoint for discovery, generation and saved Tool invocation |
| Management UI | Edit Contexts, review generated Operations, save and invoke Tools |
| Config bundles | Export Contexts and Tools as YAML for Git review, validate them offline in CI, import them into another server |

Use **Enable/Disable** in the Tools list or editor to keep a Tool without using it. Disabled
Tools are excluded from automatic selection and direct invocation. Re-enabling checks the
current Context; new Tools are enabled by default. Context policy still controls new SQL generation.

## Architecture

```mermaid
flowchart LR
    Client["Application / optional UI"] --> API["Sidewit API"]
    API --> Generate["Generate"]
    Generate <--> LLM["OpenAI / Gemini"]
    Generate --> Compiler["Optional metric compiler"]
    Generate --> Validator["Static SQL validation"]
    Compiler --> Validator
    API --> Tools["Tool save / invoke"]
    Tools --> Validator
    API --> Files["Volume: Context / Tool JSON"]
    Tools --> Files
    Generate --> History["Recent Generations in memory"]
    Validator --> Result["SQL Operation + parameters + checks"]
    Result --> Client
```

Contexts and Tools persist in `./data` by default and survive container replacement. Run **one API process per data directory**. Generation history keeps the most recent 200 records by default, in memory only, and is lost on restart. Stop the API before backups or manual file edits; see [deployment and recovery](docs/DEPLOYMENT.md).

Operational events are JSON on standard output. Correlate REST/web responses with their
`X-Request-ID` header, or MCP tool results with their `_meta` request ID. Compose rotates local
logs; application audit records belong to the calling application. See [logging and correlation](docs/OBSERVABILITY.md).

Built with Python 3.12, FastAPI, Pydantic and SQLGlot; React, TypeScript and Vite; Docker Compose.

## Quick Start

Requires Docker Engine 25+ (or a current Docker Desktop) and **Docker Compose v2** with `--wait` support. No local Python or Node.js installation is needed. On Windows, use Docker Desktop's WSL 2 backend with Linux containers and run these commands in a WSL terminal; keep the project and data in the WSL Linux filesystem (see [desktop platforms](docs/DEPLOYMENT.md#desktop-platforms)). Run from the repository root:

```bash
cp .env.example .env
```

On Linux, create the data directory yourself (`mkdir -p data`) and set `SIDEWIT_UID`/`SIDEWIT_GID` in `.env` to your `id -u`/`id -g`; the API does not run as root (see [data directory owner](docs/DEPLOYMENT.md#data-directory-owner)). Add one of the [provider configurations](#configuration) below to `.env`, then start Sidewit:

```bash
docker compose up -d --build --wait
curl -fsS http://127.0.0.1:8000/api/v1/health
```

This builds the images from source. To run a published release instead, set
`SIDEWIT_VERSION=0.1.0` in `.env` and replace the first command with
`docker compose pull api web && docker compose up -d --wait --no-build`
(images `ghcr.io/seo92js/sidewit-api` and `-web`, linux/amd64 and linux/arm64). Never pass
`--build` while `SIDEWIT_VERSION` is set: it would build the checked-out source and tag it as
that release locally, replacing the pulled image.

1. Open the UI at **http://127.0.0.1:3000** and sign in. The default web administrator is **`admin` / `admin`**; set `SIDEWIT_ADMIN_USERNAME` and `SIDEWIT_ADMIN_PASSWORD` in `.env` to change it. Interactive API documentation is at http://127.0.0.1:8000/docs.
2. Register the example Context. This previews the DDL, adds descriptions and business rules, and saves the result without calling an LLM (bind paths in `docker compose run -v` must be absolute, hence `$PWD`):

   ```bash
   docker compose run --rm -T --no-deps -v "$PWD/examples/ecommerce:/examples:ro" api python /examples/quickstart.py --context-only
   ```

3. In Playground, select `ecommerce`. Use the bundled question **최근 30일 서울 지역 매출 알려줘** (“Show revenue for the Seoul region over the last 30 days”), set reference time to `2026-10-02T09:00:00+09:00`, and click **Generate operation**.
4. If the status is `ok`, review the SQL, parameters and validation result. A **saved Tool** result links to the reused Tool. For a new draft, choose **Create Tool draft**, review the inputs and SQL, then **Save tool**.
5. Enter arguments under **Invoke Tool**. The result is **SQL and binding values**, not database query results.

Without a provider key, you can still manage Contexts, import DDL, and manually save and invoke Tools. Generate returns `503 llm_not_configured` when no provider is configured. The [ecommerce walkthrough](examples/ecommerce/README.md) also covers manual Context setup in the UI.

The `.env` file is optional for a local trial: without it, the web UI starts with `admin/admin`
and no LLM provider. There is no forced password-change screen. The administrator is configured
entirely through environment variables; there is no signup flow, account database or web password
editor. See [web login and recovery](docs/DEPLOYMENT.md#web-login-and-recovery).

To run without the UI, use `docker compose up -d --build --wait api`. Stop with `docker compose down`; the data directory remains on disk.

## Configuration

Compose reads the root `.env` file. Keep real keys and user data out of the repository and images. Choose **one** provider configuration:

```dotenv
# OpenAI
SIDEWIT_LLM_PROVIDER=openai
SIDEWIT_LLM_MODEL=gpt-6-luna
OPENAI_API_KEY=<your-openai-api-key>
```

```dotenv
# Gemini
SIDEWIT_LLM_PROVIDER=gemini
SIDEWIT_LLM_MODEL=gemini-3.1-flash-lite
GEMINI_API_KEY=<your-gemini-api-key>
```

```dotenv
# OpenAI-compatible server (vLLM, Ollama, an internal gateway)
SIDEWIT_LLM_PROVIDER=openai
SIDEWIT_LLM_MODEL=<model-name-on-that-server>
SIDEWIT_OPENAI_BASE_URL=http://host.docker.internal:11434/v1
# OPENAI_API_KEY=<only if the server requires one>
```

The server must implement the Chat Completions API with JSON-schema structured outputs
(`response_format`). Questions, Context content and Tool SQL go to that server instead of a
cloud provider. A set `OPENAI_API_KEY` is sent to it as a Bearer token: unset or replace your
OpenAI key first, and prefer `https://` beyond the local host. Smaller models answer differently: measure yours with the evaluation suites
before relying on it. On Linux, `host.docker.internal` needs
`extra_hosts: ["host.docker.internal:host-gateway"]` on the `api` service.

See the [evaluation summary](evals/README.md#file-storage-acceptance-2026-10-12-kst) for real-provider integration results and known value-translation failures; a value the model wrote that is neither in the question nor in the Context is reported as a `value_not_in_request` warning. List stored spellings as a field's `known_values` and map common wording with `value_aliases` to reduce such failures. Apply configuration changes with `docker compose up -d --wait`.

| Variable | Purpose | Default |
|---|---|---|
| `SIDEWIT_VERSION` | Published image version to run (`docker compose pull`, `up --no-build`); unset builds from source as `local` | `local` |
| `SIDEWIT_IMAGE_PREFIX` | Image name prefix (`<prefix>-api`, `<prefix>-web`), e.g. for a mirror | `ghcr.io/seo92js/sidewit` |
| `SIDEWIT_DATA_PATH` | Host data directory mounted at `/data` | `./data` |
| `SIDEWIT_UID` / `SIDEWIT_GID` | Non-root user that runs the API and owns the data directory ([details](docs/DEPLOYMENT.md#data-directory-owner)) | `1000` / `1000` |
| `SIDEWIT_API_PORT` / `SIDEWIT_WEB_PORT` | Local API / UI ports | `8000` / `3000` |
| `SIDEWIT_NETWORK_PREFIX` | Compose network `/24`; the API trusts forwarded client addresses only from `<prefix>.2` ([details](docs/DEPLOYMENT.md#client-addresses-behind-a-proxy)) | `172.30.255` |
| `SIDEWIT_API_KEY` | Sidewit Bearer authentication | Disabled when unset |
| `SIDEWIT_ALLOWED_HOSTS` | Host headers the API and web UI answer (JSON array; `name:*` any port, `"*"` all); others get 421 | Loopback hosts, plus `api:8000` in Compose |
| `SIDEWIT_MCP_ENABLED` / `SIDEWIT_MCP_KEY` | Enable MCP / its separate Bearer key | `false` / unset |
| `SIDEWIT_MCP_ALLOWED_HOSTS` / `SIDEWIT_MCP_ALLOWED_ORIGINS` | MCP Host / Origin allowlists (JSON arrays, written like `SIDEWIT_ALLOWED_HOSTS`) | Loopback hosts / no Origins |
| `SIDEWIT_ADMIN_USERNAME` | Web administrator username | `admin` |
| `SIDEWIT_ADMIN_PASSWORD` | Web administrator password | `admin` |
| `SIDEWIT_ADMIN_COOKIE_SECURE` | Require HTTPS for the web session cookie | `false` for local HTTP |
| `SIDEWIT_OPENAI_BASE_URL` | OpenAI-compatible server for provider `openai`; makes `OPENAI_API_KEY` optional | Official OpenAI API |
| `SIDEWIT_GENERATION_HISTORY` | Maximum number of recent Generations in memory | `200` |

### API authentication

When `SIDEWIT_API_KEY` is set, public `/api/v1` requests other than health checks require
`Authorization: Bearer <sidewit-api-key>`. This is separate from the provider key and grants
management, generation and invoke access; do not distribute it to end users. Web login uses an
HttpOnly session cookie and does not require entering or storing the API key in the browser.
The web UI calls session-protected `/api/web/v1` routes; application clients keep using `/api/v1`.
Without `SIDEWIT_API_KEY`, the public API remains unauthenticated even though the web UI requires
login. Default ports bind to loopback only, and only loopback Host headers (plus `api:8000`
inside Compose) are answered outside `/api/v1/health`, so a web page cannot reach the API
through DNS rebinding. Before allowing remote access, add the
public host to `SIDEWIT_ALLOWED_HOSTS`, change the default admin credentials, configure a
nonempty API key and HTTPS, and set `SIDEWIT_ADMIN_COOKIE_SECURE=true`.
See the [security policy](SECURITY.md).

## MCP integration

Enable `SIDEWIT_MCP_ENABLED=true` and configure `SIDEWIT_MCP_KEY` to serve Streamable HTTP at
`http://127.0.0.1:8000/mcp` in the same API container. MCP provides Context/Tool discovery,
natural-language generation and deterministic Tool invocation; it returns operations, not
query results. Explicitly enabling MCP without a key permits unauthenticated access.
See [MCP setup and client authentication](docs/MCP.md) before connecting a remote client.

## API example

The base path is `/api/v1`. This command makes real LLM calls and runs **Context → DDL import → Generate → Tool draft → Save → Invoke**:

```bash
docker compose run --rm -T --no-deps -v "$PWD/examples/ecommerce:/examples:ro" api python /examples/quickstart.py
```

| Step | Request | Input / result |
|---|---|---|
| Create Context | `POST /contexts` | Schema, descriptions and rules from [context.json](examples/ecommerce/context.json) |
| Preview DDL | `POST /contexts/{id}/import-ddl` | [schema.sql](examples/ecommerce/schema.sql) → `context_version`, `definition`, `warning_details` |
| Save Context | `PUT /contexts/{id}` | Review the preview; send the complete Context and `expected_version` |
| Generate SQL | `POST /generate` | Context ID, question and reference time → Operation draft |
| Draft Tool | `POST /tools/draft` | `generation_id` + `step_id` (optional for one step) → SQL and input contract |
| Save Tool | `POST /tools` | Review the draft and omit `example_arguments` before saving |
| Invoke | `POST /tools/{tool_id}/invoke` | `arguments` → SQL, binding values, versions and validation result |

Use the saved Tool's `id` for resource URLs. Renaming changes its label and version while
its UUID and API/UI addresses stay the same; names are never used as resource addresses.

Example Generate request, using the bundled Korean-language fixture:

```json
{
  "context_id": "<created-context-id>",
  "question": "최근 30일 서울 지역 매출 알려줘",
  "reference_time": "2026-10-02T09:00:00+09:00"
}
```

Every successful Generate response has an `operations` array, including a single result.
Read each step's `operation`, `validation` and `source`. An illustrative `operations[0].operation` follows. This is an authored example, not a real model response. `서울` is the fixture's exact value for Seoul.

```json
{
  "type": "sql",
  "dialect": "postgresql",
  "statement": "SELECT SUM(o.amount) AS revenue FROM orders o JOIN customers c ON c.id = o.customer_id WHERE c.region = :region AND o.status = 'COMPLETED' AND o.paid_at >= :start_at AND o.paid_at < :end_at",
  "parameters": {"region":"서울","start_at":"2026-09-02T09:00:00+09:00","end_at":"2026-10-02T09:00:00+09:00"},
  "parameter_types": {"region":"string","start_at":"date-time","end_at":"date-time"}
}
```

For `ambiguous`, show `clarification_questions` as choices or a free-text input, then send the
returned `continuation_request` with the user's answers added. See
[API integration](docs/API_USAGE.md) for a short client example and
[continuing a request](docs/CLARIFICATIONS.md) for the full contract.
For `unanswerable`, check whether the Context contains the required data. Neither status provides an Operation to execute.

Example input to the saved Tool's invoke endpoint:

```json
{"arguments":{"region":"서울","start_at":"2026-09-02T09:00:00+09:00","end_at":"2026-10-02T09:00:00+09:00"}}
```

Invoke does not call an LLM or execute SQL. Your application must adapt `:name` placeholders to its driver and bind values. **Never interpolate values into SQL strings.** See the [API contract](docs/SPEC.md#5-api) for complete request, response and version-conflict details.

### Saved Tool selection

By default, `POST /generate` asks the model to select 1–5 saved Tool calls from the same Context and extract
their arguments. The catalog includes the Tool's SQL and input schema, so selection is based on
its whole operation rather than just its name. A match invokes the existing deterministic Tool
service; it never executes SQL. The response uses `source: "plan"` and an `operations` array with per-step
`selected_tool: {"id": "uuid", "name": "...", "version": 1}`. Review the selected Tools and arguments: static
validation cannot prove that they answer the question.

If Tools cover only part of the question, the existing metric/SQL generation path fills the gaps.
If no Tool matches, generation handles the whole question. Missing inputs or ambiguous
intent return clarification questions. Invalid selections, incompatible Tools and concurrent
Tool/Context changes fail explicitly; they do not silently fall back to new SQL. Requests with
explicit metric options (`metric_id`, `date_field`, `period`, or `require_metric: true`) skip Tool
selection and use the metric path. With no saved Tools, there is no extra model call.

Context changes during generation return `409 context_changed` on every route, including
initial requests without `expected_context_version`. Rejected SQL and detailed diagnostics
stay in temporary generation history; public generation errors contain sanitized diagnostics.

Natural-language selection requires an LLM call; direct `/tools/{tool_id}/invoke` still does not.
Selection and generation share the 90-second request deadline. When the catalog exceeds 100,000
serialized characters, the planner sees the Tools most relevant to the question (deterministic
ranking, full SQL each); generation details list which Tools were sent. New drafts are saved only when you explicitly create a Tool.

### SQL metric contracts

Register reviewed aggregates under `definition.metrics` for recurring queries. The model selects a metric, inputs and period; the server compiles the SQL. If no metric fits, the model can write SQL instead. Set `allow_generated_sql: false` on the Context to disable new model-written SQL; saved Tools can still be selected. Set `require_metric: true` on a request to bypass Tool selection and require the metric path. **Contract compilation does not prove that the model chose the right metric or values.** See [metric contracts](docs/METRIC_CONTRACTS.md) for the format, examples and Tool rebuild behavior.

## Config bundles

Keep reviewed SQL in Git: export a server's Contexts and Tools as YAML (one file per Tool,
SQL as a readable block), review changes in pull requests, validate them offline in CI and
import them into another environment.

```bash
# From a running stack (the bundle directory must be writable by SIDEWIT_UID):
docker compose run --rm -T --no-deps -v "$PWD/sidewit-config:/bundle" api \
  sidewit export /bundle --api-url http://api:8000
# Offline, no server or LLM: the same checks the API runs on save.
docker compose run --rm -T --no-deps -v "$PWD/sidewit-config:/bundle:ro" api sidewit validate /bundle
# Apply to a server; --dry-run first, --prune also deletes Tools the bundle no longer lists.
docker compose run --rm -T --no-deps -v "$PWD/sidewit-config:/bundle:ro" api \
  sidewit import /bundle --api-url http://api:8000 --dry-run
```

In CI, run `sidewit validate` with the API image, e.g.
`docker run --rm -v "$PWD/sidewit-config:/bundle:ro" ghcr.io/seo92js/sidewit-api:<version> sidewit validate /bundle`
(or an image built from `backend/`). See the [bundle format](docs/SPEC.md#12-config-bundles).

## Evaluation and development checks

Run regression evaluations against a running API with a real provider configured. External API charges apply.

```bash
docker compose run --rm -T --no-deps -v "$PWD/evals:/evals:ro" api sidewit-eval run /evals/commerce --api-url http://api:8000
```

The suites are **regression cases exposed during development and review**, not a general NL2SQL accuracy benchmark. FakeProvider results do not measure real-model accuracy either. See [evaluation guidance](evals/README.md) for suites and result summaries, and [contributing](CONTRIBUTING.md#development-checks) for lint, test and build commands. Development parity tests use a temporary PostgreSQL instance; the product does not need one.
For a separate execution-result baseline against 24 new synthetic workshop questions, run
`bash scripts/run-execution-eval.sh`. This starts disposable evaluation containers and writes
`eval-results/execution-workshops-*.json` and `.md` reports; the production API still never connects
to a database.

## Limitations and roadmap

- Only PostgreSQL SELECT-family SQL and named `:name` parameters are supported. Other Operation types, database connections, SQL execution, dependent Tool chaining and Vector/RAG are not implemented.
- Static validation does not guarantee executability, absence of side effects, execution cost or business correctness. The application must enforce database roles and function privileges, user and tenant authorization, and time/resource limits. Prose business rules are not automatically enforced, and a rule's condition is required of every query only with `"always": true`.
- One API process owns a data directory on a local filesystem. Multiple instances are not supported. Once a Generation leaves memory, it cannot be used to create a Tool draft.
- Saved Tool inputs may be optional, defaulted or arrays; generated operations use required scalar parameters only. Tool version history is not supported. Generate has a 90-second total request budget, including repair.
- Questions, Context content and the same Context's saved Tool catalog (including SQL and input schemas; the most relevant Tools when the catalog exceeds 100,000 characters) are sent to the selected provider. Generation content stays in memory, but saved Tool SQL and Context values persist in files. Protect the data directory and backups.

The [specification](docs/SPEC.md) defines supported expressions and input limits. Future work will be driven by usage of the SQL and Tool workflow; no additional Operation types are scheduled.

## Documentation

| Document | Use it for |
|---|---|
| [Deployment and recovery](docs/DEPLOYMENT.md) | Server configuration, backups, recovery, write failures and upgrades |
| [API and validation contract](docs/SPEC.md) | Request/response models, versions, validation boundaries and storage contracts |
| [SQL metric contracts](docs/METRIC_CONTRACTS.md) | Metric definitions, period calculation and Tool binding |

Documentation and specifications are in English. Example values retain their original spelling.

[Apache-2.0](LICENSE) · [Contributing](CONTRIBUTING.md) · [Security](SECURITY.md) · [Changelog](CHANGELOG.md)

### SQL function policy

SQL validation uses [closed lists of functions and operators](docs/SQL_FUNCTIONS.md), including
for saved Tools. Unknown or schema-qualified functions are rejected. To use supported
spatial functions, enable **Allow supported PostGIS functions** in the Context editor,
or set definition.sql_extensions to ["postgis"]. Sidewit does not install PostGIS.

After upgrading, review and revalidate existing Tools: previously accepted functions or
escape/Unicode string literals may now fail validation. Database privileges, a trusted
search_path and execution limits remain your application's responsibility.


### Multiple saved Tools

Just submit a question in the Playground or to `POST /api/v1/generate`; no mode is needed.
Sidewit automatically selects one or more saved Tools covering the whole request and returns
all validated operations together. The same Tool can be selected with different inputs.
If saved Tools cover only part of the request, new SQL or metric operations fill the gaps in
the same plan. All operations must validate; a failure or clarification returns no partial plan.
Generated steps can be saved individually as Tools. Applications must
read `operations` for every successful response, regardless of source or operation count. See [Tool plans](docs/TOOL_PLANS.md).
