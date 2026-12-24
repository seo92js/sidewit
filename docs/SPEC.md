# Sidewit v0.1 SPEC

> An AI agent that transforms natural-language queries into executable operations for your applications
> Your application stays in control of execution.

This document defines the implementation contract for Sidewit v0.1. If the implementation needs to diverge from it, update this document before implementing the change.

---

## 0. Core principles

1. **Sidewit's responsibility boundary.**
   - **Generate** uses a Context and a question to produce an **Operation draft for review**, explaining what was checked and what could not be verified.
   - A **Tool** reuses a reviewed, saved Operation and its input contract. The same inputs deterministically produce the same Operation, without guaranteeing database execution or business correctness.
   - The **calling application** controls database privileges, user and tenant access, whether to execute, and time and resource limits.
2. **Operation ≠ Tool.** An Operation is an execution plan. A Tool is a reusable interface combining a validated Operation template with an input contract (JSON Schema).
3. **Generated operations are probabilistic. Saved tools are deterministic.** `/generate` uses an LLM; `/tools/{tool_id}/invoke` does not.
4. **Sidewit does not connect to any database.** It accepts no application database credentials and does not execute SQL or EXPLAIN. Its own state (Contexts and Tools) is stored as files in a data directory (§11).
5. **Sidewit admits what it cannot answer.** Unanswerable or ambiguous questions return `unanswerable` or `ambiguous` without producing SQL.
6. **Validation is static.** It parses SQL to check statement types, Context scope, names, parameter contracts and supported value policies (§7). It does not guarantee actual type/function compatibility, executability, cost, function side effects or Business Rule compliance. SELECT describes a statement type, not harmlessness. Checks stay within their supported static scope and reject input when a required check cannot be performed.
7. **LLM DTO ≠ Domain Model ≠ Public API DTO.** Provider-oriented formats (§6.2) are not exposed as public API contracts.

The license is Apache-2.0.

---

## 1. Scope

### Included in v0.1

- Data Context management: DDL import, editing descriptions, relations, Business Rules and metric contracts, and versioning
- `POST /generate`: select a saved Tool first; otherwise generate a parameterized SQL Operation draft or return ambiguous/unanswerable
- Static SQL Validator
- Tools: drafts from Generations, user editing, validated saves and deterministic invocation
- Static revalidation of associated Tools when a Context changes
- Evaluation: Golden Case, CLI
- UI: Context, Playground, Tools
- Docker deployment: containers and data volumes
- Optional MCP Streamable HTTP endpoint for Context/Tool discovery, generation and Tool invocation

### Not included in v0.1

Database connections (both application databases and a Sidewit database), SQL execution, EXPLAIN, concurrent writes from multiple instances, persistent Generation history, dependent Tool chaining, Vector, RAG, API Operations, Composite Operations, multiple parameter styles, optional/default/array parameters outside saved Tool inputs, automatic generalization of Operation parameters into Tool inputs, Tool version history, multitenancy and official support for dialects other than PostgreSQL.

---

## 2. Terminology

| Term | Definition |
|---|---|
| **Context** | Versioned metadata describing one data source, including resources, fields, relations, rules and metrics. |
| **Resource** | A table or view. |
| **Field** | A Resource column. |
| **Relation** | A reference between Fields, such as a foreign key. |
| **Rule** | A natural-language Business Rule included in the generation prompt. Only its optional `condition` participates in static checks. |
| **Operation** | An execution plan. v0.1 supports only `type: "sql"`. |
| **Generation** | The result of one `/generate` call. Only recent records are retained, in memory (§3.4). |
| **Tool** | A reusable interface with a name, description, `input_schema` and Operation template. |
| **Golden Case** | An evaluation question paired with expected results. |

---

## 3. Domain models

### 3.1 Context

Contents of a Context file (§11):

```json
{
  "id": "uuid",
  "name": "ecommerce",
  "dialect": "postgresql",
  "timezone": "Asia/Seoul",
  "allow_generated_sql": true,
  "version": 1,
  "created_at": "2026-10-11T00:00:00Z",
  "updated_at": "2026-10-11T00:00:00Z",
  "definition": { "...": "see below" }
}
```

- `name` is unique across Contexts. v0.1 accepts only `"postgresql"` for `dialect`. `timezone` is an IANA name used for relative date calculations (default: `UTC`).

Structure of `definition`:

```json
{
  "resources": [
    {
      "name": "orders",
      "description": "주문",
      "fields": [
        { "name": "id", "type": "bigint", "primary_key": true, "nullable": false, "description": null },
        { "name": "customer_id", "type": "bigint", "nullable": false },
        { "name": "amount", "type": "numeric(12,2)", "description": "실제 결제 금액" },
        { "name": "status", "type": "text", "allowed_values": ["COMPLETED", "CANCELLED", "PENDING"] },
        { "name": "created_at", "type": "timestamptz" }
      ]
    }
  ],
  "relations": [
    { "from": "orders.customer_id", "to": "customers.id" }
  ],
  "rules": [
    { "id": "rule_1", "text": "취소 주문은 매출에서 제외한다.",
      "condition": { "field": "orders.status", "op": "!=", "value": "CANCELLED" } },
    { "id": "rule_2", "text": "매출 = SUM(orders.amount)" }
  ],
  "metrics": []
}
```

Rules:
- A Rule's optional `condition` records its **business constant as data**: `{field, op, value}`. It uses the same `FixedCondition` shape as metric `fixed_filters`. The model reads `text`; the server uses `condition` without interpreting the prose. Rule conditions and metric fixed filters together form **registered constants** (`registered_constants`), which generated SQL must keep as literals (§7 `constant_as_parameter`). `"value": null` with `=` or `!=` means IS NULL or IS NOT NULL, on a field of any type. A missing field, value incompatible with its type or `allowed_values`, empty string, or null with another operator returns 422 `invalid_rule_condition`. Rules without conditions affect only the prompt.
- **`"always": true`** (default `false`) requires the `condition` of every SELECT that reads its Resource, as if SQL could only read a view with it: a soft delete (`{"field": "orders.deleted_at", "op": "=", "value": null}`), test accounts, cancelled orders. Such a rule without a `condition` returns 422 `invalid_rule_condition`. All SQL is checked, saved Tools and `/validate` included (`required_condition_missing`, §7.3); metrics get the condition from the server (§3.1.1). There are no exceptions, so use it only for rows that no question is about. For other rules, **omission of the condition from generated SQL is not checked**. Adding such a rule revalidates the Context's Tools like any other change: those without the condition become `invalid` and are listed in `revalidation`.
- `allowed_values` lists all possible values **only for enum-like fields** (such as status, region or grade), using their exact stored spelling. Leave it empty for numeric, date, ID and free-text fields. When present, generated SQL and Tool inputs must use an exact member (§7 `value_not_allowed`). Duplicate values or values incompatible with the field type return 422 `invalid_allowed_values`. DDL import rules are in §5.1.
- `known_values` (text fields, up to 200) lists values the field is known to hold, spelled as stored, when the full set is open-ended but often named in questions (workshop titles, cities). Other values may exist, so nothing is restricted. In generated SQL and metric operations (and literals in saved Tool SQL), a value compared with the field by (in)equality that is not listed adds a `value_not_known` **warning** with close known values; saved Tool invocations do not add it. A field with `allowed_values` must not also list `known_values`; blank or repeated values (ignoring Unicode width, case and whitespace runs) return 422 `invalid_known_values`.
- `value_aliases` (text fields, up to 200) maps user wording to a stored value, for example `{"AI 입문 워크숍": "AI 입문", "취소": "CANCELLED"}`. When the field has `allowed_values` or `known_values`, each target must be one of them. An alias must not equal a stored value, and a target must not be blank or another alias; these and blank or repeated aliases return 422 `invalid_value_aliases`. Known values and aliases on a field whose type Sidewit recognizes as non-text (numbers, booleans, dates) return `invalid_value_hints`; unrecognized types are not checked. Both appear in generation prompts on the field's line; how aliases are applied is in §7.3.
- A field's `type` is a PostgreSQL type name in any of its spellings (`int4`, `INTEGER`, `pg_catalog.int4`). Integer, numeric, floating-point, boolean, date and timestamp types, `text`, `varchar`, `char` and `uuid` have a known kind of value, which `allowed_values`, value hints, Rule conditions and metrics must match. Fields of other types (arrays, `json`, `time`, `interval`, user-defined and extension types) can be described and queried, but not used in a Rule condition or as a metric's input, filter or date. An enum-like field whose `allowed_values` are all strings counts as text.
- User-defined type (enum) names are compared with schema names and quoted case preserved. `public.mood` and `mood` denote the same type under the default public schema; names from different schemas are not merged. Arbitrary `SET search_path` state is not reproduced.
- Names use the form stored by the database. DDL import follows dialect rules (PostgreSQL folds unquoted identifiers to lowercase and preserves quoted identifiers). Server-generated SQL (metric contracts) quotes only when needed for case, reserved words or special characters.
- Context references (relations, conditions and metrics) compare names case-insensitively. Resource names must be unique within a Context, and field names within a Resource. SQL identifier resolution follows §7.
- v0.1 uses Resource names without schema prefixes (`public.orders` is unsupported).
- Both ends of every entry in `relations` must refer to existing fields; otherwise saving returns 422. A relation has only `from` (referencing) and `to` (referenced). Cardinality is not modeled.
- `allow_generated_sql` (default: `true`) controls whether the model may write SQL when no registered metric matches (§3.1.1). It is required for updates (PUT).
- Changing any of `name`, `dialect`, `timezone`, `allow_generated_sql` or `definition` increments `version` by one.
- Limits: 128 KiB of UTF-8 JSON for the definition, 100 resources and 1,000 fields in total. Saving more returns 422 `invalid_request`. Generate refuses a stored Context above them with 422 `context_too_large`, which `sidewit validate` reports too.

### 3.1.1 Optional SQL metric contracts

`definition.metrics` contains developer-registered contracts and defaults to `[]`. A contract specifies its metric ID, aggregate, explicit INNER JOINs, GROUP BY, fixed scalar comparisons, required inputs and allowed/default date columns. `row_count` means COUNT(*); `non_null_count` counts non-NULL values of the specified column. Overlapping fields between fixed conditions and caller inputs, or invalid types, references or JOINs, return 422 when saving the Context. The conditions of `always` rules on the metric's Resources are compiled in after its own `fixed_filters`, and prompts show both; an equality in `fixed_filters` that such a rule rules out returns 422 too, since the metric would never find a row. DDL import preserves contracts and warns about invalid references.

When no saved Tool is selected (§5.3), generation tries **registered metrics first** through three paths:
- Without metrics, the model writes SQL (`generate_v12`).
- With metrics and `allow_generated_sql: true` (the default), **hybrid** generation (`hybrid_v7`) selects a path in one LLM call. If one registered metric answers the entire question, `route: metric` lets the server compile SQL from the contract; otherwise `route: sql` lets the model write SQL. The SQL path is also instructed to follow registered metric aggregates and fixed filters as business definitions.
- With `allow_generated_sql: false`, this generation stage uses metrics only (`metric_plan_v4`) and returns unanswerable when none matches. At least one registered metric is required for this setting; otherwise it returns 422 `no_generation_path`.

When saved Tools are selected, successful `/generate` responses have top-level `source: "plan"`;
each step in `operations` identifies its own `source` as `tool`, `metric`, or `generated_sql`.
Without Tool selection, a single generated operation has top-level `source: "metric"`
(contract compilation) or `source: "generated_sql"` (model-written SQL). Contract compilation
is deterministic, but **does not guarantee that the model selected the right metric, inputs,
date field or period** (for example, extracting `교토` when the allowed value is `京都`). See
[metric contracts](METRIC_CONTRACTS.md) for fields and time boundaries.

### 3.2 Operation (SQL)

```json
{
  "type": "sql",
  "dialect": "postgresql",
  "statement": "SELECT c.region, SUM(o.amount) AS revenue FROM orders o JOIN customers c ON c.id = o.customer_id WHERE c.region = :region AND o.created_at >= :start_date AND o.status = 'COMPLETED' GROUP BY c.region",
  "parameters": { "region": "서울", "start_date": "2026-09-02" },
  "parameter_types": { "region": "string", "start_date": "date" }
}
```

- `parameter_types` supports six values: `string`, `integer`, `number`, `boolean`, `date` and `date-time`.
- The key sets of `parameters` and `parameter_types` must exactly match the statement's placeholder set.
- Python v0.1 has one Operation type, `SqlOperation`. Non-SQL Operations are not implemented; adding one requires coordinated changes to the domain, API, generation, Tool, UI and evaluation layers.

### 3.3 Tool

Contents of a Tool file (§11):

```json
{
  "id": "uuid",
  "context_id": "uuid",
  "name": "regional_revenue",
  "description": "특정 지역의 기간 매출 조회",
  "input_schema": { "...": "§4.1" },
  "operation": { "type": "sql", "statement": "SELECT ... :region ..." },
  "version": 3,
  "context_version": 4,
  "status": "valid",
  "enabled": true,
  "validation_errors": [],
  "validation": { "valid": true, "errors": [], "warnings": [], "checks": ["..."] },
  "source_generation_id": "uuid | null",
  "metric_binding": { "metric_id": "...", "time_field": "..." },
  "created_at": "...",
  "updated_at": "..."
}
```

- `name` matches `^[a-z][a-z0-9_]{0,63}$` and is globally unique.
- `enabled` defaults to `true` and controls reuse/invocation independently of SQL validation.
  Disabled Tools remain visible and editable. Older Tool files without this field load as enabled.
- `status` is `valid | invalid | stale`. `context_version` is the Context version against which the Tool was last found valid.
- `validation` contains the most recent validation result. Non-blocking warnings are preserved in retrieval and invocation responses.
- Editing a Tool or changing `enabled` increments `version` by one. Repeating the same
  activation value with the current version is a no-op. Version history is not retained.
- A Tool's `operation` contains no values, only a statement template. Its `dialect` comes from the Context.
- `source_generation_id` is a provenance reference only; the Tool survives after that Generation leaves memory.
- `metric_binding` is present only on Tools created from metric contracts (§5.4).

### 3.4 Generation

Generations are **not persisted.** The running process retains recent records in memory (default: 200, configured by `SIDEWIT_GENERATION_HISTORY`), and loses them on restart. They support Tool drafting and debugging of rejected generations and Tool selections.

```
id, context_id, context_version, question, reference_time,
status            -- "ok" | "ambiguous" | "unanswerable" | "failed"
operation, reason, clarification_questions, clarification_answers,
tool_suggestion, validation, metric_binding,
operations, tool_selection,
provider, model, prompt_version, attempts, latency_ms, input_tokens, output_tokens,
created_at
```

- `failed` is an internal state for structural validation failure (API 422), LLM failure (API 502), or Tool selection/argument/version validation failure (§5.3). The cause is recorded in `reason`.
- REST/web/MCP HTTP requests emit JSON completion events with server-generated request IDs.
  MCP tool calls emit separate completion events linked to their HTTP parent. Events contain
  metadata only: known Generation/Context/Tool IDs and versions, status/error codes, duration,
  provider/model, actual provider-call counts and reported token totals/completeness. History
  insertion does not emit a second Generation log. **Questions, SQL, parameters and raw
  exception text are never logged.** See [operational logging](OBSERVABILITY.md).
- Questions, Context content and the same Context's saved Tool catalog (a relevance shortlist for large catalogs, §5.3) are sent to the LLM Provider during generation. Sidewit does not control the provider's retention policy.

---

## 4. Parameter contract

1. **The only canonical style is named `:name`.** Placeholder names match `^[a-z][a-z0-9_]{0,63}$`. `?`, `$1` and `%(x)s` produce `unsupported_placeholder_style`. The application adapts placeholders to its driver and must never interpolate values into SQL strings.
2. **Parameters represent variable values from the user request, not constants required by the Context or Business Rules.** For example, the request value "서울" becomes `:region`, while a Rule's `'COMPLETED'` remains a literal.
3. **Generate resolves relative time into absolute values.** Expressions such as "최근 30일", "지난달" and "어제" become absolute parameters based on `reference_time` and the Context `timezone`. Newly generated SQL must not use `NOW()` or `CURRENT_DATE`.
   - The server, not the model, computes the last N days and, for the calendar day, week (Monday start), month, quarter (from January, April, July and October) and year, the whole previous one, the whole current one and the current one only up to `reference_time`. "이번 달" is the whole month and also covers rows dated later this month; "이번 달 지금까지" does not. The prompts exclude a period the Context defines differently, such as a fiscal year; the definition covers only the period it names, so "올해" stays the calendar year. Calendar bounds are the first instant of each local day, also where a DST change happens at midnight (America/Havana). The model names the period and its two bound parameters (`periods`, §6.2); the server writes both values with the same computation as metric periods. Other periods, such as the month before last, are written by the model as absolute values.
   - `reference_time` makes relative time reproducible; it does not select the date column. That decision uses Context field descriptions and Business Rules (§6.3).
   - Use `date-time` (with an offset) for timestamp columns and `date` for date columns.
4. **Operation parameters and Tool inputs are distinct concepts.** Operation parameters are concrete values for this request; Tool inputs define a reusable contract.
   - `/tools/draft` maps Operation parameters **directly** to Tool inputs without automatic generalization.
   - Users generalize inputs in the Tool Editor, for example replacing `:start_date` with `NOW() - :days * INTERVAL '1 day'` and using a `days: integer` input. Tool statements allow `NOW()`.
5. **Dates and times are ISO 8601 strings.** Their JSON Schema forms are `{"type":"string","format":"date"}` and `{"type":"string","format":"date-time"}`. A `date` is `YYYY-MM-DD`; a `date-time` is RFC 3339 with optional seconds: `YYYY-MM-DDThh:mm[:ss[.ffffff]]` followed by `Z` or a `±hh:mm[:ss]` offset below 16 hours (`T` and `Z` in either case; PostgreSQL rejects larger offsets), an absolute instant that PostgreSQL and the application read the same way. An `integer` value must fit PostgreSQL's bigint range. More than six fractional digits are rejected because PostgreSQL rounds them while most clients truncate. Other ISO 8601 forms (week dates, hour-only times, basic format, a space instead of `T`) are rejected as outside the contract, even where PostgreSQL reads them. The application handles type conversion.
6. **Generated Operations use required scalar parameters only.** Saved Tool inputs may also be optional, have a default or bind an array (§4.1). An omitted optional input without a default is returned as `null`; an array input as a JSON array. The application binds them as SQL NULL and as a PostgreSQL array. Placeholders inside string literals are unsupported.
7. **Sidewit never interpolates values into SQL strings.** Statements retain placeholders, and values are returned separately in `parameters`.

### 4.1 Tool `input_schema` constraints

```json
{
  "type": "object",
  "properties": {
    "region":     { "type": "string", "description": "조회할 지역" },
    "start_date": { "type": "string", "format": "date", "description": "조회 시작일" },
    "statuses":   { "type": "array", "items": { "type": "string" }, "maxItems": 10,
                    "default": ["COMPLETED"], "description": "주문 상태" },
    "channel":    { "type": "string", "description": "판매 채널. 생략하면 전체" }
  },
  "required": ["region", "start_date"],
  "additionalProperties": false
}
```

- The top level must specify `type: object` and `additionalProperties: false`.
- Each property `type` is `string`, `integer`, `number`, `boolean` or `array`. Only strings support `format: date | date-time`.
- Scalar properties allow `type`, `format`, `description`, `enum` (strings only) and `default`.
- Array properties allow `type`, `items`, `minItems`, `maxItems`, `description` and `default`. `items` allows `type` (a scalar type), `format` and `enum` (strings only); nested arrays and objects are rejected. `minItems` and `maxItems` are integers from 1 to 100 (defaults 1 and 100), and `minItems` must not exceed `maxItems`. Empty arrays are never valid arguments; omit an optional array instead.
- `required` lists the required inputs once each; other properties are optional. Property names follow placeholder naming rules.
- Only optional inputs may have a `default`. It must not be null and must satisfy the property's own type, format, enum and array bounds. When the input is compared with an enum-like field, the default must also be one of its allowed values (`value_not_allowed`, ref `properties.<name>.default`).
- An omitted optional input takes its default. Without a default it is bound as null, so its SQL must guard every use (§7.5).
- Violations produce `invalid_input_schema`, with the location (such as `properties.days.default`) in `ref`.
- Mapping to `parameter_types`: `date` is `string` + `format: date`; `date-time` is `string` + `format: date-time`; an array is its item type followed by `[]` (`string[]`, `date[]`); other types retain their names.
- `enum` (on an input or its items) only restricts the input domain. The checks in §7 address how SQL uses those values.
- Input schemas and argument objects must contain valid Unicode strings, including nested
  descriptions, enum values and keys. Lone surrogates are rejected before persistence or output.

---

## 5. API

Common behavior:
- The base path is `/api/v1`.
- API/web responses include a server-generated `X-Request-ID` header for operational log
  correlation, without adding fields to response bodies. Incoming IDs are not trusted/reused.
- When `SIDEWIT_API_KEY` is configured, every public `/api/v1` request except `/health` requires `Authorization: Bearer <key>`. Missing or incorrect keys return 401 `unauthorized`. Without this setting, public API authentication is disabled, independently of web login. One key grants management, generation and invocation access; do not give it directly to end users.
- `GET /health` requires no authentication. It returns 200 when the data directory is readable and writable, or 503 otherwise.
- Invalid request shapes (Pydantic validation failures) return 422 `invalid_request`; unknown routes return 404 `not_found`, and other refusals of the HTTP framework, such as a wrong method (405), `http_error`.
- Unexpected failures before response headers are sent return generic JSON 500 `internal_error`;
  messages and tracebacks are omitted. If a response started but is incomplete, it is interrupted
  rather than followed by a second response. Failures after a completed response are logged
  without rewriting the sent status. HTTP logs preserve the sent status, original exception
  type and response completion flag, including on cancellation.
- SQL complexity limits: 32 levels of parentheses/brackets outside strings and comments, 20,000 tokens, AST depth 64 and 10,000 AST nodes. Exceeding them produces `sql_parse_error`. Limits reached during further analysis (§7.2) produce `sql_analysis_error`, as does any SQL the checks fail to analyze: SQL validation fails closed instead of ending the request with an internal error. The statements of a DDL script are read one by one, so these limits apply to each of its CHECK conditions (a longer one is skipped with a warning), not to the script. How much its tables may copy from each other is limited, with 422 `ddl_parse_error`.
- Hosts: every route answers only Host headers in `SIDEWIT_ALLOWED_HOSTS` (default loopback names with any port, plus `api:8000` in Compose; `name:*` allows any numeric port, `*` every Host), otherwise 421 `host_not_allowed`; a request with several Host headers is refused. This keeps a DNS-rebinding page from calling a loopback-bound API same-origin. `/api/v1/health` is exempt; `/mcp` has its own allowlist (§5.5).
- Limits: HTTP body 1 MiB (413 `request_too_large` if exceeded), questions 8,000 characters, DDL 256,000 characters, SQL 64,000 characters, Context names 200 characters, Tool descriptions 4,000 characters, Generate `metric_id` 64 characters and `date_field` 512 characters (bundle files use the same name and description limits); Context limits are in §3.1. Exceeding model input limits returns 422.
- Error format:

```json
{ "error": "tool_invalid", "message": "Tool is incompatible with the current context.", "details": { } }
```

`error` and the `code` of each validation error or warning are names for programs, and this
document has every one of them (a test compares it with the source). `message` is for people and
may change.

**Web administrator sessions**

The browser uses internal `/api/web` routes, excluded from the public OpenAPI schema.
One administrator is configured by `SIDEWIT_ADMIN_USERNAME` and `SIDEWIT_ADMIN_PASSWORD`
(defaults `admin/admin`, including absent or empty environment values). Usernames have
1–128 characters with no surrounding whitespace; passwords have 1–1,024 characters.
There is no account database, signup, web password editor or mandatory first-login change.
Environment values are authoritative at each API startup; changing them requires recreating
the container with the new environment. See [deployment and recovery](DEPLOYMENT.md#web-login-and-recovery).

- All `/api/web` requests require `X-Sidewit-Web: 1`; missing headers return 403
  `web_header_required`. Cross-origin CORS access is not enabled.
- `POST /api/web/session` accepts `{username, password}` and returns `{username,
  api_key_required}`. Incorrect credentials return 401 `invalid_admin_credentials` without
  identifying which field failed. Ten failed attempts per client address per minute cause
  429 `login_rate_limited`, with seconds remaining in `details.retry_after`. The client address
  is the connection's, or the `X-Forwarded-For` address set by a proxy trusted through
  `FORWARDED_ALLOW_IPS` (the bundled web container in Compose); see
  [client addresses behind a proxy](DEPLOYMENT.md#client-addresses-behind-a-proxy).
- `GET /api/web/session` returns the same session information. Missing/expired sessions
  return 401 `admin_session_required`.
- `DELETE /api/web/session` revokes the current token and clears its cookie; it is idempotent
  and returns 204 even if already signed out.
- `/api/web/v1` mirrors the public API for the UI and requires an administrator session,
  including its health endpoint. API keys do not authenticate these routes, and web cookies
  do not authenticate the public API.
- Sessions expire after 12 hours, are held only as token digests in process memory, and are
  invalidated by restart. At most 32 sessions and 256 login-failure address records are kept.
  The cookie is HttpOnly, SameSite=Lax and scoped to `/api/web`. Set
  `SIDEWIT_ADMIN_COOKIE_SECURE=true` for HTTPS deployments. Session responses and successful
  management JSON responses use `Cache-Control: no-store`.

### 5.1 Context

| Method | Path | Description |
|---|---|---|
| GET | `/contexts` | List |
| POST | `/contexts` | Create `{name, dialect, timezone?, allow_generated_sql?, definition?}` |
| GET | `/contexts/{id}` | Retrieve |
| PUT | `/contexts/{id}` | Update `{name, dialect, timezone, allow_generated_sql, definition, expected_version}` |
| DELETE | `/contexts/{id}` | Delete; returns 409 `context_has_tools` when Tools reference it |
| POST | `/contexts/{id}/import-ddl` | Preview DDL parsing `{ddl, mode: "merge" \| "replace"}` without saving |

`POST` and `PUT`:
- The name of another Context returns 409 `context_name_conflict`.
- A definition that breaks the rules of §3.1 returns 422 `invalid_context_definition`. `details.errors` lists what is wrong: `duplicate_resource`, `duplicate_field`, `duplicate_rule_id`, `unknown_relation_endpoint` (a relation to a field that does not exist), `invalid_allowed_values`, `invalid_known_values`, `invalid_value_aliases`, `invalid_value_hints`, `invalid_rule_condition`, `invalid_metric_contract` or `no_generation_path`.

`PUT`:
- An `expected_version` different from the current version returns 409 `version_conflict` (optimistic locking).
- Success includes the results of revalidating associated Tools (§5.2).

```json
{
  "context": { "...": "..." },
  "revalidation": {
    "checked": 3,
    "valid": ["regional_revenue", "monthly_sales"],
    "invalid": [{ "id": "uuid", "name": "customer_orders", "errors": [{ "code": "unknown_field", "message": "...", "ref": "orders.amount" }] }]
  }
}
```

`import-ddl`:
- If the optional request `expected_version` differs from the current Context version, return 409 `version_conflict`. The response `context_version` identifies the preview's base version; use it as the subsequent PUT's `expected_version`. Do not combine edits from different versions. The UI prevents applying an old preview when the Context version, DDL or mode changes, or while a request is pending or has failed.
- The script is split into statements as psql does (`ddl/script.py`), so a pg_dump file can be imported as it is. psql meta-commands such as `\restrict` and the rows after `COPY ... FROM stdin` are skipped, and a statement that is not read (a function body, a trigger) does not affect the others.
- `CREATE TABLE` populates resources, fields, primary keys and nullability, plus relations for foreign keys. It is read by PostgreSQL's grammar (`ddl/statements.py`): clauses that mean nothing to a Context (`COLLATE`, `GENERATED`, storage parameters, `PARTITION BY`, `NOT VALID`) are passed over, a clause Sidewit does not know is ignored with an `ignored_clause` warning, a table or column defined twice keeps the first definition (`duplicate_table`, `duplicate_column`), and a broken definition (an open parenthesis, a reserved word as a name) returns 422 `ddl_parse_error` with its line.
  - Types are stored in one spelling: `INTEGER` as `int`, `CHARACTER VARYING(20)` as `varchar(20)`, `CHAR` as `char(1)`. `serial` columns are `NOT NULL` integers.
  - `LIKE other` and `INHERITS (parent)` take over the columns of a table created earlier in the script, with what PostgreSQL copies: `NOT NULL`, a parent's CHECKs without `NO INHERIT`, and for `LIKE` its CHECKs with `INCLUDING CONSTRAINTS` and its primary key with `INCLUDING INDEXES` (or `ALL`). For any other table a `missing_source_table` warning says that its columns are not imported.
  - Partitions are left out, whether created with `PARTITION OF` or attached later: queries read their rows through the partitioned table.
- A foreign key of several columns is skipped (`unsupported_composite_foreign_key`), because a relation joins one field to one other.
- `ALTER TABLE` contributes `FOREIGN KEY` and `PRIMARY KEY` constraints (pg_dump writes both as `ALTER TABLE ONLY ... ADD CONSTRAINT`), also for tables created by an earlier import (pg_dump `--section=post-data`), where the listed columns become the table's key. Other changes are ignored: with an `unsupported_alter` warning if the table's columns, keys or CHECKs no longer match the import, otherwise (`OWNER TO`, `ENABLE ROW LEVEL SECURITY`) as an ignored statement.
- Other PostgreSQL commands (`CREATE INDEX`, `CREATE EXTENSION`, `GRANT`, `CREATE TABLE ... AS`) are ignored with an `ignored_statement` warning. Text that starts with no PostgreSQL command returns 422. `SET search_path` is not evaluated (a warning says so): names without a schema are read as schema `public`, so qualify them, as pg_dump does, when they live elsewhere.
- Populate `allowed_values` from `CREATE TYPE ... AS ENUM`, with the script's `ALTER TYPE ... ADD VALUE` and `RENAME VALUE`, and from CHECKs that list a column's values: `col = 'a'`, `col IN (...)`, pg_dump's `col = ANY (ARRAY[...])`, and `(col)::text = ANY (...)` for varchar columns. Conditions joined by AND each count; of those joined by OR, only a column that every one of them limits (`OR col IS NULL` changes nothing, as NULL always passes a CHECK).
  - Evaluate literal casts as PostgreSQL does (§7.3, shared with the validator): `'1'::integer` becomes 1, `'ABC'::varchar(1)` becomes `'A'`, and `1.235::numeric(4,2)` becomes 1.24. Casts that PostgreSQL rejects (`'1.5'::integer`, overflow) and unsupported casts are skipped with warnings.
  - On the column side, only casts to unbounded text (`::text`) are treated as value lists for the original column. `col::varchar(1) IN (...)` does not constrain the original column's values and is not imported.
  - Multiple ENUM/CHECK constraints on one column all apply, so use their intersection. An empty intersection is skipped with a `conflicting_check` warning; lists containing non-literals and CHECKs that are `NOT ENFORCED` with `unsupported_check`.
  - Import pg_dump enum CHECKs (`m = ANY(ARRAY['ok'::public.mood, ...])`) only when their enum labels can be verified from declarations in the same DDL.
  - CHECKs that do not list values, such as ranges (`n > 0`), are out of scope and not reported. A condition Sidewit cannot read adds an `unsupported_check` warning.
  - Lists that fail Context validation (`invalid_allowed_values`) are skipped with an `allowed_values_rejected` warning, so that the preview remains a saveable Context.
  - Numeric CHECK values that cannot be represented exactly (§6.2 `exact_number`) return 422 `ddl_parse_error`.
- DDL identifiers that violate Context naming rules return 422 `ddl_parse_error` without changing the saved Context.
- In `merge` mode, preserve existing `description` values of resources and fields with matching names. Primary keys come from the DDL when it declares any for that table (fields absent from the DDL then lose a hand-set key); otherwise existing `primary_key` flags are kept. Use DDL `allowed_values` when ENUM/CHECK declarations provide them; otherwise keep existing values. Known values and aliases are kept unless they no longer fit: imported `allowed_values` replace `known_values`, a non-text type removes both, and aliases whose target is no longer stored, or that are stored values themselves now, are removed, each with a `value_hints_dropped` warning. Add new items and retain items absent from the DDL with warnings (`resource_preserved`, `field_preserved`).
- An optional `base_definition` merges against the unsaved draft and requires `expected_version`. If omitted, merge against the saved Context. Context size limits apply to both the input and merged result.
- Optional `pending_foreign_keys` contains unresolved single-column foreign keys from earlier imports: `{table, column, ref_table, ref_column}`. Tables are named as in the DDL, with the schema if it had one (`auth.users`). `ref_column: null` resolves to the target table's single primary key. Retry resolution on the next import and return entries still unresolved, each with a `pending_foreign_key` warning. They are not automatically saved in the Context.
- Tables are stored without their schema, with a `schema_qualifier_removed` warning.
- If tables from different schemas collide after schema removal within one DDL, return 422. Schema names compare as PostgreSQL resolves them (`Public.orders` is `public.orders`; `"Public".orders` is not), and a table created without a schema is in `public`, so `CREATE TABLE s1.orders` and `CREATE TABLE orders` collide while `public.orders` and `orders` are one table. A key that names a table of another schema than the one the DDL creates is skipped with a `schema_mismatch` warning, not attached to its namesake. If the script names tables of one name in several schemas and creates none of them, its keys are not attached either: foreign keys stay unresolved, primary keys are skipped with an `ambiguous_table` warning. Existing Contexts do not retain original schema names, so collisions across separate imports cannot be detected automatically. Review name transformations in the preview.
- Rules and metrics are kept as they are. A Rule `condition` the imported schema breaks (its field removed or retyped, or its value no longer among the field's `allowed_values`) produces a `rule_condition_invalid` warning with ref `rules.<id>.condition`, and an invalid metric a `metric_invalid` warning; saving fails until they are fixed.
- The response is `{ "context_version": 1, "definition": {...}, "warning_details": [{"code": "ignored_statement", "message": "...", "ref": null}], "pending_foreign_keys": [] }`. After review, the client saves it with `PUT`. Use `warning_details[].code` to classify warnings.

### 5.2 Revalidation contract

> When a Context changes, affected Tools must be revalidated before invocation.

Revalidation runs synchronously during `PUT /contexts/{id}`, updating the Context and Tool files within the same write section (§11). For each Tool:
- Success: `status=valid`, `context_version=<new version>`, `validation_errors=[]`
- Failure: `status=invalid`, `validation_errors=[...]`

`stale` (the Tool's `context_version` differs from the current Context version) is a transitional state before revalidation. Invoking a stale Tool immediately revalidates it before proceeding.

### 5.3 Generate

`POST /generate`

Requests automatically select saved Tool calls and generate independent metric/SQL operations
for uncovered parts, up to five operations in total. If no Tool fits, generation handles the
whole question as one operation; `generated_tasks` returned with the `generate` route are
ignored (models often restate the question there), so generation always receives the original
question. No UI toggle or API mode is needed. Explicit metric options bypass Tool selection. With no
Tools, the selection call is skipped. Context generation policy still applies.

Selection uses `tool_plan_v6` and receives saved SQL and input contracts, Context-local
reference time and clarification answers. Successful plans return `status: "ok", source:
"plan", execution: "independent", operations: [...]`; there is no top-level operation or
validation, even for one step. Each step contains its ID, source, operation, validation and optional metric binding.
Saved Tool steps include Tool name/version and `argument_sources` (§5.4); generated steps include their task.
The model omits an optional input only when the question states no such condition, and writes
an array input as one parameter per element with the input's name and item type. Generation
fallback uses the same envelope with one step (`step_1`), and top-level source is
`generated_sql` or `metric`. Source is provenance metadata, never a response-shape switch.
There is no top-level operation, validation, tool_suggestion or metric_binding.
A generated_sql or metric source requires exactly one step with the same source;
contradictory source metadata is rejected by the response model.
See [Tool plans](TOOL_PLANS.md) for integration details.

Plans may mix saved Tools with generated SQL or metric operations, but never bind results
between steps. Generated operations reuse the existing planner and repair loop. Tasks are
model-written subquestions; validation uses the original request/answers and reference time.
Workers run concurrently under the shared request deadline. Unexpected worker exceptions
cancel and join all remaining workers before the request exits. Tool and Context versions are
rechecked after generation; any change returns 409 (`context_changed`, or `tool_changed` with
the step ID). Saved Tool steps are invoked once, before generation: unchanged versions produce
the same operations, so they are not invoked again. Each generated step exposes its task,
source and optional Tool suggestion. See [operation plans](TOOL_PLANS.md) for lifecycle and draft behavior.

When multiple generated tasks are ambiguous, return only the first unresolved task's
question batch in plan order. Do not merge or deduplicate questions across tasks. Follow-up
answers replan the whole request; successful steps are not cached between rounds.

All selected operations must validate before any are returned. Duplicate calls (the same Tool,
resolved arguments and named periods) and answers that do not fit their route return 422
`invalid_tool_plan`, invalid arguments 422 `invalid_tool_arguments`; incompatible Tools or
concurrent Tool/Context changes return 409. These failures never fall back to generation.
Missing inputs return
ambiguous; dependent execution or excessive call counts return unanswerable. Selection of
Tools, completeness and dependencies are model judgments, not static guarantees. Sidewit
never executes SQL. A multi-step plan requires a step ID when creating a Tool draft (409
`plan_not_draftable` otherwise). Use generation_id plus step_id to draft one generated step; saved
Tool steps return 409 `step_already_saved`. Tool create accepts source_step_id alongside
source_generation_id and preserves the selected step's metric contract.

The catalog sent to the planner is limited to 100,000 JSON characters. When every enabled Tool
fits, all are sent, in catalog order. Otherwise Tools are ranked by deterministic lexical
relevance to the question and clarification answers (BM25 over whole words and character
bigrams of each Tool's name, description, input names, input descriptions, enum values and
SQL) and the most relevant ones that fit are sent in full, still in catalog order. No LLM call
or embedding is used. A Tool left out cannot be selected (`invalid_tool_selection`); the
planner never sees it and may route that part to generation instead. If no Tool fits, selection is skipped and the question
is generated. Generation records keep `tool_catalog: {total, included, oversized}` (enabled Tool
count, the names sent, and the names of Tools whose entry alone exceeds the limit, which
Generate can never select).
Tool selection, argument and version validation failures after a model response are recorded as failed Generations, with `generation_id` included in the error details.
The debugging detail `tool_selection` contains the unvalidated model selection, not an executable Operation. `reason` records the error code, and token counts and latency are retained.
Selection content stays in memory; logs contain operational metadata only. Context deletion before the call does not create a Generation history record, but still has a request completion event.
Selection, subsequent generation and repair share the existing 90-second deadline. Attempts and token counts include selection calls.
Dependent Tool chaining and automatic saving are not supported.

```json
{
  "context_id": "uuid",
  "question": "지난 30일 서울 매출 알려줘",
  "reference_time": "2026-10-02T09:00:00+09:00"
}
```

`metric_id`, `date_field`, `period` and `require_metric` are optional metric options. Specifying a metric option restricts the request to metrics; `require_metric: true` applies that restriction without choosing a metric. `date_field` requires a `metric_id` and an allowed field of that contract. Supported periods are rolling_days (days 1–3660) and, for a day, week, month, quarter or year (days=null), `current_month`, `previous_month` and `month_to_date` and their equivalents, computed by the server. A `period` requires time_fields on the chosen `metric_id`, or on at least one registered metric when none is chosen. Invalid options return 422 `invalid_metric_request` before any LLM call.

When `reference_time` is omitted, use the server's current time converted to the Context `timezone`.
All planners receive the same Context-local reference time. A supplied instant must be
representable in both UTC and the Context timezone; conversion overflow returns 422
`invalid_reference_time` before any provider call.

Every ambiguous response must fit the remaining answer slots and text budget, allowing
at least one character per new answer. Otherwise return unanswerable and instruct the caller
to split the request; do not silently truncate questions. Actual answer lengths are checked
on submission by the UI and API, so longer answers may still require shortening.

Optional `clarification_answers` contains up to 24 `{id, question, answer}` items in chronological
order. Nonempty answers require `reference_time` and `expected_context_version`; duplicate IDs,
blank text and oversized input return 422 before any LLM call. Question text is limited to 1,000
characters per item, answers to 2,000, IDs to 100; original question plus all clarification
question/answer text is limited to 16,000 characters. Preserve the original question and all
metric options on resubmission. Use the preceding ambiguous response's resolved `reference_time`
and `context_version`. A version mismatch before or during a pinned request returns 409
`context_changed` with no Operation; start a new request against the current Context.

This is stateless input refinement, not a server-side chat session. Clients retain the original
request and accumulated answers. IDs correlate answers with questions but do not authenticate
prior server output; all supplied content is untrusted user input. No generation-history lookup
is required. Re-run normal Tool selection, planning and validation with the supplied answers.
Offered alternatives are excluded from request-literal checks; the planner is instructed not to treat them as user-selected values. Explicit metric
options still take precedence. See [API integration example](CLARIFICATIONS.md).

Every ambiguous response also includes `continuation_request`, a complete `GenerateRequest`
body with the normalized original question, all metric options and prior answers. The server
sets its `reference_time` and `expected_context_version` from this generation. Clients merge
new answers by ID into `clarification_answers` and POST that body to `/generate`. It is ordinary
untrusted input, not a session or authorization token; all normal limits and version checks
apply. Unanswered questions remain outside this body until the user answers them.

A 200 response is a successful single operation or plan, ambiguous, or unanswerable:

```json
{
  "generation_id": "uuid",
  "context_version": 4,
  "status": "ok",
  "source": "generated_sql",
  "execution": "independent",
  "operations": [{
    "id": "step_1",
    "source": "generated_sql",
    "task": "Revenue for Seoul over the last 30 days",
    "operation": {
      "type": "sql",
      "dialect": "postgresql",
      "statement": "SELECT ... WHERE c.region = :region AND o.created_at >= :start_date AND o.status = 'COMPLETED' ...",
      "parameters": { "region": "서울", "start_date": "2026-09-02" },
      "parameter_types": { "region": "string", "start_date": "date" }
    },
    "validation": { "valid": true, "errors": [], "warnings": [], "checks": ["syntax", "statement_policy", "resources", "fields", "parameters", "placeholder_safety"] },
    "tool_suggestion": { "name": "regional_revenue", "description": "특정 지역의 기간 매출 조회" },
    "metric_binding": null
  }]
}
```

```json
{ "generation_id": "uuid", "context_version": 4, "status": "ambiguous",
  "reason": "Revenue has multiple possible interpretations.",
  "reference_time": "2026-10-02T00:00:00Z",
  "clarification_questions": [{
    "id": "uuid:0",
    "question": "Should revenue be based on completed payments or placed orders?",
    "options": ["Completed payments", "Placed orders"]
  }],
  "continuation_request": {
    "context_id": "context-uuid", "question": "Revenue this month",
    "reference_time": "2026-10-02T00:00:00Z", "expected_context_version": 4,
    "clarification_answers": [], "metric_id": null, "date_field": null,
    "period": null, "require_metric": false
  } }
```

```json
{ "generation_id": "uuid", "context_version": 4, "status": "unanswerable",
  "reason": "The current context does not contain data required to calculate churn rate." }
```

Generation flow when no saved Tool is selected:
1. Choose a planner (`generation/planners.py`): `SqlPlanner` (`generate_v12`) without metrics; `HybridPlanner` (`hybrid_v7`) with metrics and generated SQL allowed; otherwise `MetricPlanner` (`metric_plan_v4`), also used for explicit metric options. Hybrid reuses SQL/Metric conversion and validation according to the model's `route`; a missing route triggers repair with `route_missing`. Metric options on a Context without metrics return 422 `invalid_metric_request` before the LLM call. The metric compiler builds aggregates, JOINs, filters and grouping. A structured `date_field` request option takes precedence. Otherwise, the model returns a `date_field` intent after interpreting the question, answers, field descriptions and metric default. The compiler accepts only a member of that metric's `time_fields`, case-insensitively; an unqualified name resolves only when exactly one listed field has it (`MetricDefinition.time_field`). It never infers a choice from field-name mentions. A null choice returns ambiguous without silently applying a default; an invalid field triggers repair. A model `date_field` without a period also triggers repair (`period_invalid`) instead of being dropped, which would answer over all time; a caller's `date_field` option applies only when there is a period. Negated fields and fields requested only in the output must not select the period basis. Interpreting natural language remains probabilistic.
2. For `status=ok`, run the static Validator with the appropriate Generate policy (§7): `generate_policy(original question + answer values)` for SQL (including request-literal checks), or `CONTRACT_POLICY` for metrics. Return ambiguous/unanswerable without validation; discard any SQL the LLM supplied with those statuses.
3. On validation failure, attach the errors and request repair **once only**.
4. If repair also fails, return 422 `generation_invalid`. **The response contains no SQL.**
   Public generation validation diagnostics retain error codes, short code-based messages and
   plain identifier references only. SQL expressions, literals and parser excerpts are not
   copied into public messages or references. Detailed diagnostics remain available to repair
   and the in-memory Generation record. This applies to standalone and mixed plans through
   REST, web and MCP.
   ```json
   { "error": "generation_invalid", "message": "Generation failed validation.", "details": { "generation_id": "uuid", "validation_errors": [{ "code": "unknown_field", "message": "...", "ref": "orders.amt" }] } }
   ```
5. LLM failures return 502 `llm_error`, with only `generation_id` in details. Raw provider errors may contain credentials, so they are excluded from public responses and logs; only a masked version is retained in the in-memory `reason`. Mask configured key values and patterns such as `sk-…`, `AIza…`, `Bearer …` and `key=…`. Do not retain raw exceptions through `__cause__` chains. Configuration stores API keys as `SecretStr`.
6. Without a configured LLM provider, return 503 `llm_not_configured` without creating a Generation.
7. Apply a 90-second overall deadline. Each Provider call times out after 60 seconds; selection, initial generation and repair share the overall deadline. Exceeding it returns 504 `generation_timeout` and may leave no Generation record. nginx waits 100 seconds, and UI requests wait 110 seconds.
8. The Context is not locked while awaiting the LLM. If deleted during that time, return 404
   `context_not_found`. If its version changes, return 409 `context_changed`, even when the
   caller omitted `expected_context_version`. Compare with the generation's starting version
   on every route, including generation fallback, metrics and repair. Keep a failed history
   record without an Operation; no stale result can be saved as a Tool draft.

`GET /generations?context_id=&limit=` (recent in-memory records)
`GET /generations/{id}` (debug details, including SQL and validation results for failed Generations)

> `/generations*` is for the management UI and development, not public exposure: it can reveal rejected SQL and original questions. Records evicted from memory or lost on restart return 404 `generation_not_found`.

### 5.4 Tools

| Method | Path | Description |
|---|---|---|
| GET | `/tools?context_id=` | List, including status |
| GET | `/tools/{tool_id}` | Retrieve |
| POST | `/tools/draft` | Draft from a Generation `{generation_id, step_id?}` without saving |
| POST | `/tools` | Create `{context_id, name, description, input_schema, operation, source_generation_id?, source_step_id?, enabled?}`. Validation failure returns 422 `tool_validation_failed` (`details.validation_errors`, `details.warnings`); a name conflict returns 409 `tool_name_conflict` |
| PUT | `/tools/{tool_id}` | Update `{expected_version, description, input_schema, operation, name?}`. An omitted/null name keeps the current name; Context cannot change. Renaming requires a unique valid Tool name, preserves the Tool ID and increments version once with other edits. Name conflicts return 409 `tool_name_conflict`; version mismatch returns 409 `version_conflict`. Validation failure returns 422 and leaves the Tool unchanged. API paths use the immutable Tool UUID, so renaming or reusing a name cannot retarget a request |
| PATCH | `/tools/{tool_id}` | Change activation `{expected_version, enabled}`. Requires a JSON boolean; increments version only when changed. Enabling revalidates against the current Context; failure returns 422 `tool_validation_failed` and keeps the Tool disabled. Disabling works even for invalid/stale Tools. Conflicts return 409 `version_conflict` |
| DELETE | `/tools/{tool_id}` | Delete |
| POST | `/validate` | Validation without saving, for editors: `{context_id, operation, input_schema?}`. With `input_schema`, run Tool validation (§7.5); also supplying `operation.parameter_types`/`parameters` returns 422 `invalid_validate_request`. Otherwise validate SQL using those parameter fields. Always uses `DEFAULT_POLICY`; this is not a Generate-compatibility check |
| POST | `/tools/{tool_id}/invoke` | Deterministic invocation `{arguments, expected_version?}` |
| POST | `/tools/{tool_id}/refresh-contract` | Requires `{expected_version}` (409 on conflict). Rebuilds a metric-bound Tool's SQL and inputs from the current contract. Preserves input descriptions/enums when types match. Changes increment version by one. An unbound Tool or unavailable metric/date binding returns 409 `metric_contract_unavailable` |

All Tool resource paths use the UUID returned as `id` by create/list/get. Names are editable
labels used in model selection, not resource addresses. A malformed UUID returns 422; an
unknown/deleted UUID returns 404. No name-based resource routes or aliases are supported.
`selected_tool` includes this UUID as `id`; invoke returns it as `tool_id`.

`POST /tools/draft` makes no LLM call.
- Requires an in-memory Generation with `status=ok`. Missing records return 404 `generation_not_found`; other statuses return 409 `generation_not_ok`.
- Select a generated/metric step with `step_id`, including `step_1` for a single result.
  When there is exactly one step, omission selects it automatically. Multiple steps require an ID.
  The resolved ID is returned as `source_step_id`; an ID the Generation does not have returns
  422 `invalid_source_step`, and saved Tool steps cannot be drafted again.
- Drafts are unvalidated starting material. Saving validates them against the Context at that time.
- Map `operation.parameter_types` one-to-one to `input_schema`. Populate name and description from `tool_suggestion`. For string inputs compared with fields that have allowed values, use those values as the input `enum`.
- Include `example_arguments` (the Generation's parameters) in the response.

```json
{
  "context_id": "uuid",
  "name": "regional_revenue",
  "description": "특정 지역의 기간 매출 조회",
  "input_schema": { "type": "object", "properties": { "...": {} }, "required": ["region", "start_date"], "additionalProperties": false },
  "operation": { "type": "sql", "statement": "SELECT ... :region ... :start_date ..." },
  "example_arguments": { "region": "서울", "start_date": "2026-09-02" },
  "source_generation_id": "uuid",
  "source_step_id": "step_1",
  "metric_binding": null
}
```

`source_generation_id` and `source_step_id` in `POST /tools`:
- Retain both IDs from the draft; `source_step_id` cannot be supplied alone.
  If it is omitted for a one-step Generation, the selected ID is still persisted.
- Must reference an in-memory `ok` Generation of the same Context; otherwise return 422 `invalid_source_generation`.
- A metric Generation passes on its `metric_binding`. Omitting it or sending null cannot remove it, and a different binding cannot replace it (422 `invalid_metric_binding`, which `/validate` also returns for a binding without `input_schema`). PUT does not change bindings.

Tool activation is persisted. PUT edits and contract refresh preserve it; Context updates
still revalidate disabled Tools. Automatic selection includes only enabled Tools, and
invocation returns 409 `tool_disabled` before validation/argument processing when disabled.
All-disabled catalogs skip selection and use the normal generation policy. Disabling a Tool
controls its reuse, not access to Context resources: new SQL may still answer the same question.
Already returned operations cannot be revoked by changing this flag.

The Tools list and editor provide Enable/Disable controls. The editor requires saving or
discarding local edits first; status mutations refresh versions and preserve edit-conflict guards.
After a failed activation request, the UI re-reads availability and versions before another
change, because a write may have committed despite a storage error or lost response.
This refresh preserves local edits and does not automatically retry the write.

`POST /tools/{tool_id}/invoke`

```json
{ "arguments": { "region": "서울", "start_date": "2026-09-02" }, "expected_version": 3 }
```

```json
{
  "tool_id": "uuid",
  "tool": "regional_revenue",
  "tool_version": 3,
  "context_version": 4,
  "validation": { "valid": true, "errors": [], "warnings": [], "checks": ["..."] },
  "operation": {
    "type": "sql",
    "dialect": "postgresql",
    "statement": "SELECT ... WHERE c.region = :region AND o.created_at >= :start_date ...",
    "parameters": { "region": "서울", "start_date": "2026-09-02" },
    "parameter_types": { "region": "string", "start_date": "date" }
  },
  "argument_sources": { "region": "provided", "start_date": "provided" }
}
```

Flow: retrieve Tool → check optional `expected_version` (409 `version_conflict` on mismatch) → revalidate and record the result if not valid or tied to an older Context version → return 409 `tool_invalid` if invalid → resolve arguments: an omitted or `null` optional input takes its default, or null without one → validate the other arguments against `input_schema` (array length, then each element) and the compared fields' `allowed_values`, element by element for arrays (422 `invalid_arguments` on failure) → assemble Operation. Allowed values per input are computed once per (Tool version, Context version) and reused. There is no LLM call, string substitution or SQL execution. `parameters` and `parameter_types` contain every input: required inputs in `input_schema.required` order, then optional inputs by name.

`argument_sources` reports each input as `provided`, `default` or `omitted` (bound as null), so reviewers and applications can see which optional conditions were not applied.

Error responses:
- 404 `tool_not_found`
- 409 `tool_invalid`(`details.validation_errors`), 409 `version_conflict`
- 422 `invalid_arguments` (`details.errors` entries contain `{code, message, ref}`): `missing_argument` (required inputs only), `unexpected_argument`, `argument_type_mismatch` (including date/date-time formats and array length), `argument_not_in_enum`, `value_not_allowed` (current Context allowed-value violation). Array element errors use refs such as `statuses[1]`
- Only `arguments` and `expected_version` are allowed at the request's top level. Other keys return 422 `invalid_request`.

Tool and Context constraints:
- Tool JSON Schema enums cannot weaken Context constraints. Saving, updating and revalidating check that enums (including array `items.enum`) are subsets of the field's `allowed_values`; conflicts produce `input_enum_conflict`. Defaults are checked the same way (`value_not_allowed`). Parameters compared with multiple constrained fields use the intersection of their allowed values.
- Manually authored Tools without enums still check current Context allowed values on invocation, including numeric and boolean inputs.
- Invalid `input_schema` shapes are not server exceptions. `/validate` returns `valid: false` with `invalid_input_schema`; saving returns 422 `tool_validation_failed`.

Metric-bound Tools:
- The statement AST and parameter types must match the current contract template. Only whitespace, comments and quoting differences that resolve to the same name (`"orders"` and `orders`) are allowed. Other differences produce `metric_contract_mismatch`.
- Contracts belong to the Context and are revalidated when it changes. Incompatible Tools return 409 and can be updated with `refresh-contract`.
- SQL and input names/types of bound Tools are owned by the contract and read-only in the UI. Unbound Tools undergo ordinary static validation only.

### 5.5 MCP transport

- `SIDEWIT_MCP_ENABLED` defaults to false; disabled endpoints return 404. When enabled, `/mcp`
  serves stateless Streamable HTTP in the existing API process, sharing Store, history,
  generation, validation, invocation and the 90-second generation deadline with REST.
- A nonempty `SIDEWIT_MCP_KEY` requires a timing-safe Bearer check on all MCP HTTP methods.
  Enabling MCP with no key explicitly permits unauthenticated access. REST keys and browser
  sessions do not authenticate MCP. OAuth, per-user scopes and management writes are excluded.
- The fixed tools are `list_contexts`, `list_tools`, `generate_operations`, `invoke_tool`.
  Discovery is paginated (`limit` 1–100, default 50; nonnegative `offset`; `next_offset` or null).
  Context summaries omit definitions; saved Tool summaries expose enabled, valid, current
  contracts and UUIDs, without SQL templates. Tool names do not become protocol tool names.
  Discovery does not persist validation changes and only caches successful checks. A failed
  discovery check must not bypass invocation's revalidation and persistence of invalid status.
- Generate accepts the REST request contract and returns the REST payload, including stateless
  clarification continuation. Invoke accepts Tool UUID, arguments and optional expected version;
  it returns an operation and never calls an LLM or executes SQL.
- MCP tool failures set `isError` and return `{error,message,details,status_code}`. Authentication
  and transport failures use HTTP status codes. Do not expose rejected SQL or raw exceptions.
- Tool results add `_meta["sidewit/request_id"]` and their HTTP parent request ID for log
  correlation; text and structured content payloads remain unchanged. HTTP responses expose
  the parent ID in `X-Request-ID`. IDs are server-generated, not adopted from client headers.
- `/mcp` has Host and Origin allowlists of its own (`SIDEWIT_MCP_ALLOWED_HOSTS`,
  `SIDEWIT_MCP_ALLOWED_ORIGINS`), read by the same rules as `SIDEWIT_ALLOWED_HOSTS` (§5) and
  checked before the key: 421 `host_not_allowed`, 403 `origin_not_allowed`. Defaults allow
  loopback Hosts and no supplied Origin. Requests are limited to 1 MiB.
- The parent ASGI lifespan owns the MCP session manager and closes it before shared storage.
- See [MCP integration](MCP.md) for configuration, continuation and client compatibility.

---

## 6. LLM generation contract

### 6.1 Provider abstraction

```python
class LLMProvider(Protocol):
    name: str
    model: str
    async def generate_structured(self, system: str, messages: list[Message], schema: type[BaseModel]) -> StructuredResult: ...
    # StructuredResult: parsed(BaseModel), input_tokens, output_tokens
```

- Implementations are `OpenAIProvider`, `GeminiProvider` and the test-only `FakeProvider`, which returns scripted responses.
- Configuration variables: `SIDEWIT_LLM_PROVIDER`, `SIDEWIT_LLM_MODEL`, `OPENAI_API_KEY`, `GEMINI_API_KEY`, `SIDEWIT_OPENAI_BASE_URL`.
- `SIDEWIT_OPENAI_BASE_URL` points provider `openai` at an OpenAI-compatible server (vLLM, Ollama, an internal gateway) that supports Chat Completions with JSON-schema `response_format`. It must be an absolute http(s) URL without credentials, query or fragment (startup fails otherwise); a trailing slash is dropped. With it, `OPENAI_API_KEY` is optional (a placeholder is sent when unset; a set key goes to that server), and Generations record provider `openai-compatible`. Without it, requests go to the official API URL explicitly, never to an `OPENAI_BASE_URL` environment variable. Request content is the same as for any provider (§3.4).
- Code after the validator is provider-independent.
- Token usage counts what the provider bills: Gemini output includes thinking tokens (`thoughts_token_count`), as OpenAI `completion_tokens` include reasoning tokens. A response that was produced but rejected (refusal, empty or schema-mismatched output, truncation) still reports its usage with the `LLMError`, so Generation totals include it.
- Previously verified configurations include OpenAI `gpt-6-luna` and Gemini `gemini-3.8-flash`/`gemini-3.1-flash-lite`. The adapter sets thinking to `low` for those two Gemini models. Provider requests time out after 60 seconds, with SDK retries disabled. Verify other models using the evaluation suites (§9); see the evaluation reports for feature-specific coverage.

### 6.2 LLM output schema

For provider compatibility, use lists instead of objects with dynamic keys. `value` is always a string to avoid differences in union-type support; the server converts it according to `type`.

```json
{
  "status": "ok | ambiguous | unanswerable",
  "reason": "string | null",
  "clarifications": [{"question": "string", "options": ["string"]}],
  "statement": "string | null",
  "parameters": [{ "name": "region", "type": "string", "value": "서울" }, { "name": "start_at", "type": "date-time", "value": "" }, { "name": "end_at", "type": "date-time", "value": "" }],
  "periods": [{ "kind": "rolling_days", "days": 30, "start": "start_at", "end": "end_at" }],
  "tool_suggestion": { "name": "snake_case", "description": "string" }
}
```

- `periods` (`generation/periods.py`): each entry names two declared parameters of the same type, `date` or `date-time`, used by no other entry. The server replaces their values with the half-open bounds of `kind` (`domain/period.py`, shared with metrics); a bad entry requests repair with `period_invalid`. The Validator then requires each bound to appear only as `field >= :start` and `field < :end` (flipped operands and parentheses allowed, no casts, no BETWEEN end) as a conjunct of a WHERE, HAVING, JOIN ON or aggregate `FILTER (WHERE ...)` condition (joined by AND after NOTs are pushed inward: no OR, NOT BETWEEN, row comparison, CASE or function around it; use FILTER rather than `CASE WHEN`, whose ELSE could keep every row), with the start and the end bounding the same expression in the same condition, otherwise `period_bound_misused`. Hybrid answers keep the routes apart: a metric answer with `periods`, or a SQL answer with `period`/`date_field`, requests repair with `period_invalid` instead of dropping the period; so does a metric answer with `date_field` but no `period`, unless it only repeats the caller's `date_field` option. Saved Tool calls accept the same `periods` only for the exact pairs the Tool catalog lists as its `period_inputs` (required scalar date inputs used only as `x >= :start AND x < :end` on the same expression in the same condition, as above; optional and array inputs are never period bounds); any other pair, including one that mixes the bounds of two listed pairs, returns 422 `invalid_tool_arguments` (`period_invalid`), and the planner uses no other Tool for a relative period.
- Convert integer/number values **only when exactly representable** (`domain/params.exact_number`, shared by metrics and DDL CHECK values). Integral values in the bigint range become ints (`"9007199254740993"`, `"3.0"`); others become floats only when representable under the exact-number rules (`"0.1"`, `"1e30"`). Values requiring rounding, becoming infinite or using excessive exponents remain strings and trigger repair through `parameter_type_mismatch`. The server never silently rounds numbers.
- Duplicate parameter names trigger repair with `duplicate_parameter` rather than choosing one value (a Generate conversion-stage code).
- `request_value_literal` is also Generate-only. `generate_policy(original question + answer values)` (`validation/request_literals.py`) requests repair when a literal used as a value (an operand of any comparison form in §7.1, traced through ARRAY, ANY, VALUES, casts and subqueries, or a LIMIT/OFFSET) appears verbatim in the original question or an answer. Offered clarification questions are excluded. Numbers followed by a unit of time (`1월`, `30일간의`, `7 days`, `7-day`) are period expressions, not matches; the 5 of `5 주문` (five orders) is a value. Literals matching registered constants on the same field are exempt. For Rules without conditions, values mentioned in Context descriptions or Rule prose are conservatively protected as potential constants. This does not validate semantics or Rule application and does not apply to manually authored Tools/`DEFAULT_POLICY`.
- This DTO is internal to `generation/`, not a domain model or public API contract.

### 6.2.1 Internal output for registered metrics

```json
{
  "status": "ok",
  "reason": null,
  "clarifications": [],
  "metric_id": "regional_revenue",
  "date_field": "orders.paid_at",
  "parameters": [{"name":"region","type":"string","value":"서울"}],
  "period": {"kind":"rolling_days","days":30},
  "tool_suggestion": null
}
```

This DTO contains a selected metric, inputs, period and date-field reference, but no statement, aggregate function, JOIN or fixed condition. All provider fields are required; nullable values use explicit null. The hybrid DTO also includes `date_field`, which is null for the SQL route. After validating metric/input names, date-field membership, types and periods, the server compiler produces canonical `:name` SQL and checks it with `CONTRACT_POLICY`. An answer that does not fit the metric's contract (`metric_plan_invalid`, `period_invalid`) follows the one-repair and 422/no-SQL contract. Semantic errors in metric, date-field or extracted-value selection are not validated.

### 6.3 Required prompt content

- dialect, `reference_time`, timezone
- Rendered Context: resources/fields with types, descriptions and allowed values; relations, rules and metrics
- Rules:
  - Use only Context resources and fields.
  - Choose period date columns using field descriptions and Business Rules. If multiple candidates remain unresolved, return ambiguous with the candidate columns.
  - Return unanswerable when required data is absent from the Context.
  - Return ambiguous with clarifications when multiple interpretations remain unresolved by Rules.
  - Generate a single SELECT statement.
  - Apply §4 rules 2 and 3: parameterize only variable values, name supported relative periods in `periods` for the server to fill (write other periods as absolute values), prohibit `NOW()` in new SQL and prohibit placeholders in literals.
  - Apply Business Rules.
- Current generation prompts are `sidewit/prompts/generate_v12.md`, `sidewit/prompts/hybrid_v7.md` and `sidewit/prompts/metric_plan_v4.md`; each Generation records `prompt_version`. Tables/columns needing quotes for case or reserved words receive exact SQL spellings from the compiler's identifier renderer. Repairs for `unknown_resource`/`unknown_field` also include those spellings and quoting rules; SQL is not rewritten automatically and validation is not relaxed. `allowed_values` instructions require exact spelling without translation, transliteration or invention. Values in prompts and repair messages (allowed and known values, aliases, Rule and metric constants) are written as PostgreSQL literals (`'O''Reilly'`, `true`, `42`), never as Python reprs. Multiple undescribed date/timestamp fields are listed per resource as dates with no documented period basis, a fact rather than an instruction (when to ask is the system prompt's rule), excluding bookkeeping timestamps such as `updated_at`, `deletedAt` and `LAST_MODIFIED_DATE`. These are model instructions, not enforced validation.

---

## 7. Static SQL Validator

Implemented as pure functions with no database or LLM dependency.

```python
def validate_sql_operation(
    statement: str,
    dialect: str,
    context: ContextDefinition,
    declared_params: dict[str, ParamType],
    values: dict[str, Any] | None = None,
    policy: ValidationPolicy = DEFAULT_POLICY,
) -> ValidationResult
```

```json
{ "valid": false, "errors": [{ "code": "...", "message": "...", "ref": "orders.amount" }], "warnings": [], "checks": ["..."] }
```

### 7.1 Guarantees and limits

The Validator checks syntax, a single SELECT-family statement, closed lists of functions (with their number of arguments) and operators, tables belonging to the Context, name resolution (§7.4), parameter contracts, relative time (per policy), and allowed-value/registered-constant policies within supported expressions.

It does not check whether a function or operator takes arguments of these types, type compatibility, actual database executability, privileges, cost, function side effects, Business Rule compliance or whether the result answers the question. Such problems surface when the application executes or EXPLAINs SQL against its own database. The UI says "✓ SQL structurally validated", never "Context validated" or "safe".

**PostgreSQL decides what the text says.** Sidewit reads a statement with the lexical rules, keywords, SELECT grammar, operator precedence and type names of PostgreSQL 14 to 18 (`sidewit/postgres/`). SQLGlot, which reads the SQL of many databases, then builds the tree from a plain form of what was read (`sidewit/sql.py`), so its own opinion of a keyword, an operator or a missing clause does not count. Development tests compare the verdicts with a real PostgreSQL (`test_postgres_grammar.py`, `test_postgres_parity.py`).

Some valid SQL is rejected, with a message that names the place: `TABLE x` (write `SELECT * FROM x`), string constants with a prefix (§7.2), whole-row references (§7.4) and forms SQLGlot has no tree for, such as `ORDER BY x USING <`, `JOIN ... USING (x) AS u`, `COLLATION FOR (x)`, or `unnest(...)` or a LATERAL item first in a parenthesized JOIN. A subquery in the ORDER BY/LIMIT/OFFSET/FETCH of a set operation is rejected with `sql_analysis_error` (and `value_unverifiable` when required value policies exist), because SQLGlot does not analyze it as a scope of its own and its names could not be checked; wrap the set operation in a derived table: `SELECT * FROM (... UNION ...) u LIMIT (SELECT ...)`.

**Checks stay within their supported scope.** When required policies (allowed values or registered constants) cannot be analyzed outside supported expressions, reject with `value_unverifiable` rather than passing them.

**One definition of a comparison.** Allowed values, registered constants, relative time and request literals all use the comparison forms in `validation/comparisons.py`: `=`, `<>`, `<`, `<=`, `>`, `>=`, `IS [NOT] DISTINCT FROM`, `LIKE`/`ILIKE`, `[NOT] IN` (lists, subqueries, VALUES), `[NOT] BETWEEN [SYMMETRIC]`, simple `CASE x WHEN v`, `NULLIF(x, v)` and row comparisons. A comparison under an odd number of NOTs (through parentheses, AND and OR, by De Morgan) uses the negated operator: `NOT (state = :s)` is `state <> :s`. Rows are compared element by element as PostgreSQL does: `(a, b) < (c, d)` compares `a` with `c` by `<` and by `=`, and `b` with `d` by `<`. Either operand may be the field. A row compared with something other than a row constructor, subquery or VALUES list yields no isolable value and fails closed.

### 7.2 Policies and checks

The functions check uses a closed allowlist on every SQL path, including saved Tools.
The allowlist names PostgreSQL functions, and a call is identified by the name PostgreSQL
resolves: an unquoted name folds to lower case, a quoted name is exact (`"LOWER"(x)` is not
`lower(x)`). Spellings SQLGlot understands but PostgreSQL does not provide (`median`,
`timestamp_trunc`) are rejected.
Unknown functions, schema-qualified calls, dynamic-SQL helpers, file access, sequence
mutation and administration helpers are rejected with function_not_allowed, as are casts to
catalog-lookup types (`'x'::regclass`, `regrole`, `regproc` and the other `reg*` types).
Supported table functions (unnest, generate_series, JSON element/entry functions) remain
available; other table functions are rejected by the same allowlist.
A supported function called with a number of arguments that none of its forms takes is a
`sql_parse_error`. Operators have a closed list as well. PostgreSQL reads operator characters
without a space between them as one operator, so `a|-1` is an unknown operator `|-`.
Context definition.sql_extensions defaults to []; ["postgis"] enables the explicitly
listed spatial functions. This declares validation support, not database installation.
DDL imports preserve it in both modes. See [SQL function policy](SQL_FUNCTIONS.md).

Dollar-quoted strings are analyzed as ordinary string values. Constants with a prefix that
needs decoding (E'...', U&'...', B'...', X'...') are rejected with unsupported_string_literal,
including in manually saved Tools. Use parameters or ordinary quoted strings instead.


`ValidationPolicy` selects the policy for each path.

| Policy | Used by | `allow_relative_time` | `request_text` | `allow_constant_parameters` |
|---|---|---|---|---|
| `generate_policy(question)` | `/generate` SQL path, including repair | `false` | Question | `false` |
| `GENERATE_POLICY` | Evaluation revalidation of model-written SQL | `false` | None | `false` |
| `CONTRACT_POLICY` | `/generate` metric path and evaluation of metric results | `false` | None | `true` |
| `DEFAULT_POLICY` | Ordinary SQL validation, Tool save/revalidation, `/validate` | `true` | None | `true` |

Metric parameters are contract-declared inputs, so `constant_as_parameter` does not apply even when their fields match another metric's fixed filters.

Malformed Unicode in parameter declarations or values is rejected before SQL parsing, without
echoing the malformed input. `/validate` returns its normal HTTP 200 validation result with
`valid: false` and `parameter_type_mismatch`.

| Check | Code | Severity |
|---|---|---|
| Text PostgreSQL's grammar rejects (a missing operand, an unquoted reserved word as a name, JOIN without ON/USING, `a = b = c`, adjacent string constants on one line, an EXTRACT field it does not have), a function called with a number of arguments it does not take, a valid form Sidewit does not support (§7.1), or SQL exceeding 64,000 characters or complexity limits. The message names the line | `sql_parse_error` | error |
| String constant with a prefix that needs decoding, such as `E'...'` | `unsupported_string_literal` | error |
| More than one statement | `multiple_statements` | error |
| Statements other than SELECT / VALUES / WITH…SELECT / UNION, data changes inside WITH, `SELECT INTO`, `FOR UPDATE` | `statement_not_allowed` | error |
| Function or operator outside the policy, or cast to a catalog-lookup type | `function_not_allowed` | error |
| Resource absent from Context (excluding visible CTEs), schema-qualified table or column reference, system table such as `pg_roles`, or invisible alias | `unknown_resource` | error |
| Field absent from Context | `unknown_field` | error |
| Unqualified field present in multiple sources, reference to a duplicated output column name within one source, or an ORDER BY/GROUP BY/DISTINCT ON name of several different output columns | `ambiguous_field` | error |
| Duplicate aliases within a FROM, a WITH name repeated in one WITH, set-operation arms with different column counts, unequal VALUES row lengths, more column aliases than columns, `SELECT *` without FROM, an ORDER BY/GROUP BY/DISTINCT ON position outside the select list, GROUP BY of an aggregate or window function, an expression in the ORDER BY of a set operation, a subquery that cannot be checked there (§7.1), a value subquery with the wrong number of columns (one for a scalar subquery, ARRAY(...) and IN / = ANY, or the width of the row it is compared with), SQL the checks fail to analyze, or exhausted lineage-analysis budget | `sql_analysis_error` | error |
| JOIN condition uses a key pair not declared in Context relations | `undeclared_relation` | warning |
| `?`, `$1`, `%(x)s` placeholders | `unsupported_placeholder_style` | error |
| `:name` inside a string constant where it was meant as a placeholder: a parameter has that name, the string holds nothing else, or it is read as a date, time or interval (`INTERVAL ':days days'`). In any other string, such as `'{"active":true}'`, it is text | `placeholder_in_literal` | error |
| Placeholder present in the statement but undeclared | `undeclared_parameter` | error |
| Declared parameter absent from the statement | `unused_parameter` | error |
| Optional Tool input without a default used outside a null guard: `(:x IS NULL OR <condition using :x>)`, with one or more conditions that all use `:x`, written as its own AND condition of WHERE, HAVING, JOIN ON or `FILTER (WHERE ...)`, with `:x` optionally cast in the IS NULL test (§7.5) | `optional_input_unguarded` | error |
| Null guard tests an uncast parameter (`:x IS NULL`); drivers that send each occurrence separately cannot infer its type | `untyped_null_guard` | warning |
| Array Tool input used other than as `field = ANY(:xs)`, `= SOME(:xs)` or `field <> ALL(:xs)` (optionally cast to an array type) or in a null guard's IS NULL test. `IN (:xs)` is rejected with a hint to use `= ANY(:xs)` | `array_input_misused` | error |
| Value does not match its declared type (when values are supplied) | `parameter_type_mismatch` | error |
| Parameter declarations or values contain malformed Unicode, including JSON keys and nested values | `parameter_type_mismatch` | error |
| Expression depends on the database's current time (only when `allow_relative_time=false`) | `relative_time_function` | error |
| Text read as a date is put together so that it could be a special date word, or a special date word stands where Sidewit does not know the type (only when `allow_relative_time=false`) | `relative_time_unverifiable` | error |
| A server-filled period bound is used other than as `field >= :start` / `field < :end` (only for `periods`, §6.2) | `period_bound_misused` | error |
| Parameter binds the **same field, operator and value** as a registered constant (`allow_constant_parameters=false`, with supplied values). `:x <= fee` is treated as `fee >= :x` | `constant_as_parameter` | error |
| Literal or supplied parameter compared with an `allowed_values` field using `=`, `!=`, `IS [NOT] DISTINCT FROM`, `[NOT] IN` or `= ANY/SOME/ALL(ARRAY[...])` is absent from the list. Text matches exactly; numbers compare by value. Range comparisons and LIKE are excluded | `value_not_allowed` | error |
| Literal or supplied parameter compared with a `known_values` field by (in)equality is not listed (other values may exist) | `value_not_known` | warning |
| A value the model wrote was replaced through a field's `value_aliases` (§7.3) | `value_alias_applied` | warning |
| Text the model wrote is neither in the request nor in the Context (§7.3; Generate only) | `value_not_in_request` | warning |
| A SELECT reads a Resource without the condition of one of its `always` rules (§7.3) | `required_condition_missing` | error |
| A SELECT reads only rows that an `always` rule leaves out, so it can never find any (§7.3) | `required_condition_conflict` | error |
| A value compared with a constrained field (one with allowed values, or a registered constant's field and operator under Generate) cannot be evaluated within the supported scope, e.g. `upper(:s)`, or is PostgreSQL array text such as `= ANY('{A,B}')` | `value_unverifiable` | error |

`relative_time_function` covers `NOW()`, `CURRENT_DATE`, `CURRENT_TIME`, `CURRENT_TIMESTAMP`, `LOCALTIME`, `LOCALTIMESTAMP`, `clock_timestamp()`, `statement_timestamp()`, `transaction_timestamp()`, `timeofday()`, single-argument `age(x)`, and text with one of the special date words `now`, `today`, `tomorrow` and `yesterday` wherever PostgreSQL reads that text as a date, time or timestamp, or a range or array of them. Its sole purpose is `reference_time` reproducibility; general nondeterministic functions such as `random()` are excluded.

PostgreSQL reads text as a date in two cases, and the check follows both (`validation/sql_kinds.py`, `validation/sql_time.py`):
- A cast asks for it: `'today'::date`, `CAST(:x AS timestamptz)`, `date('today')`, also of an array or a user-defined type.
- A string constant or string parameter has no type of its own and takes the type of what it is used with: the other operand of a comparison, IN list or `+`/`-`, the other results of CASE, COALESCE, GREATEST, LEAST and LAG, the other elements of an ARRAY, rows of VALUES and arms of a UNION, the other side of OVERLAPS, or a place that is a date by itself (`date_trunc`, `generate_series`, `AT TIME ZONE`). Whether that is a date is known through aliases, CTEs, subqueries and functions. Text that has a type stays text: `status = 'today'` is an ordinary comparison.

Words are found as PostgreSQL's date input finds them, anywhere in the text (`'yesterday 10:00'`, `'10:00yesterday'`, `'{today}'`, not `'todayx'`), and in supplied parameter values, whatever type they are declared as.

`relative_time_unverifiable` covers the cases where that cannot be decided: text that is cast to a date and put together by the query, if the letters of its constants could spell one of the words (`('to' || 'day')::date`, but not `('2026-' || month || '-01')::date`), and a special date word at a place whose type Sidewit does not know, such as a field of a user-defined type. For the first, supply an absolute date/date-time parameter instead; for the second, list the field's `allowed_values` if it holds no date.

Lineage resolution reuses acyclic proofs and deduplicates repeated value origins without
merging distinct literal nodes. In addition to SQL/token/AST size and depth limits, each
analysis permits 50,000 lineage-work units (resolution calls and collected origins). An
exhausted budget rejects the operation, including when checking inputs for a cached Tool;
it never returns a partial success. This bounds repeated CTE graphs without relying on an
asynchronous request deadline to interrupt synchronous analysis.

### 7.3 Supported value policies

Allowed-value and constant checks apply anywhere in a SELECT: WHERE, HAVING, JOIN ON, `FILTER (WHERE ...)`, `CASE WHEN`, projections and ORDER BY.

Value provenance (`validation/sql_values.py`) tracks outputs through CTEs, also recursive ones, derived tables, VALUES, column aliases, single-column subqueries (`(SELECT :s)`, `ANY(SELECT ...)`, `IN (VALUES ...)`), `unnest(...)` in FROM and set operations. It distinguishes literals/parameters with cast chains, database values, and values with unknown provenance or transformations. Unknown values are never treated as database values to bypass checks.

The array operand of `= ANY/SOME(...)` and `<> ALL(...)`, and the operand of a cast to an array type, contributes its elements: those of an `ARRAY[...]`, `ARRAY(SELECT ...)` or `ARRAY(VALUES ...)` constructor, or an array parameter's values. The same holds for `unnest(...)` and for one element (`(ARRAY['A', 'B'])[1]` counts as any of them), and through the columns of a CTE or derived table. In `ARRAY[...]`, text that reads as an array (`'{A,B}'`, which PostgreSQL decodes when another element is an array) counts as array text. A constant array is PostgreSQL array text (`ANY('{ACTIVE}')`, `'{A,B}'::text[]`), which PostgreSQL decodes at run time and Sidewit does not; its elements are unknown, so a constrained field compared with it fails with `value_unverifiable` (write `ARRAY['A', 'B']` or use an array parameter). `= ANY((SELECT ...))` is a subquery: its rows are the values.

Column lineage: direct projections retain the original field's allowed-value and constant constraints through aliases, CTEs, derived tables, `*` and set operations whose arms all reference the same field. Aggregates, arithmetic, function results and set-operation columns with different origins do not inherit them. Parentheses, `COLLATE` and unbounded text casts (`::text`, `::varchar`) preserve **string-field** values and therefore field identity; boolean `flag::text` becomes a string and no longer inherits the original allowed values. Casting a column to the same enum preserves provenance. Quoted literals compared with boolean fields use PostgreSQL boolean input rules (`'true'`, `'t'`, `'yes'`, `'on'`, `'1'`, etc.).

CAST evaluation (`domain/dialect.cast_value`, shared with DDL import) depends on the source scalar category and target type/modifiers. SQL numeric literals remain distinct from string literals, and chained casts preserve each intermediate category. Casts are evaluated in order, not stripped.
- String → text/varchar: preserve the string, subject to varchar length limits (`'APPLE'::varchar(1)` becomes `'A'`).
- String/integer/number → smallint/integer/bigint: strings accept only a sign and decimal integer digits; numeric values are rounded before checking the target range.
- String/integer/number → numeric: check precision, scale and overflow only for exactly representable values.
- String/boolean → boolean: supported PostgreSQL boolean input spellings.
- String → the Context field's enum type: evaluate only within the union of registered string labels for that type, then check the final value against the compared field's `allowed_values`. Enum → text/varchar is supported; enum → number/boolean is not. Passing `okay` through `:m::mood::varchar(2)::mood` cannot hide an invalid intermediate label.

Value aliases: for values the model wrote (generated SQL parameters, metric inputs and saved Tool calls chosen by Generate), a string parameter whose every use is an (in)equality comparison with fields that declare `value_aliases` (null tests such as `CAST(:x AS text) IS NULL` aside) and whose value matches an alias (ignoring Unicode width, case and whitespace runs) is replaced with the alias's stored value before validation, element by element for arrays. A parameter also used elsewhere (LIKE, projections, an unaliased field) keeps its value, and one compared with several aliased fields is replaced only when they agree. Each replacement adds a `value_alias_applied` warning naming the parameter, both values and the field. Literals in SQL are not rewritten. Direct `POST /tools/{tool_id}/invoke` binds exactly the caller's arguments.

Values the model made up: a model may translate, reword or guess a value (`京都` in the question, `'교토'` in the SQL). The query is valid but may silently match nothing, so each such value adds a `value_not_in_request` warning; nothing is rewritten and no repair is requested. The same function (`validation/model_values.py`) judges, after aliases are applied:
- the text parameters of all three routes (generated SQL, metric inputs, saved Tool calls chosen by Generate), plus the string constants of generated SQL. A saved Tool's own constants and defaults, metric fixed filters and direct Tool invocation are not judged.
- only text compared (any form in §7.1) with a text field: `text`, `varchar`, `char`, `uuid`, a user-defined or extension type such as an enum or `citext`, or an array of these. Either side may be computed, as in `lower(city) = lower(:city)` or `title LIKE '%' || :word || '%'`; left out are a constant inside a computed value, often a format (`to_char(:day, 'YYYY')`), and one the field's side writes too, a label of the statement itself (`coalesce(city, 'none') = 'none'`). Other ways to search text (regular expressions, `SIMILAR TO`, `strpos`, `starts_with`, `@>`) and `json` fields are not covered.

A value is accepted when it appears as whole words in the question or an answer (not in the clarification question, which the model wrote), or where the Context spells values: Rule texts, descriptions of resources, fields and metrics, `allowed_values`, `known_values`, alias targets and registered constants; for a Tool call also in the Tool's name, description, inputs and SQL. Unicode width, case and whitespace runs are ignored, and a LIKE pattern or array text (`'{A,B}'`) is accepted when each of its parts is. Text without letters (`2026-03`, `010-1234`) is not judged. The warning does not mean the value is wrong, and its absence does not mean it is stored that way: list stored spellings in `known_values` and wording in `value_aliases`.

Required conditions (`validation/checks/required_conditions.py`): SQL that passes returns the same result whether or not the table holds rows that an `always` rule leaves out. `test_required_conditions_postgres.py` checks this with random queries on a real PostgreSQL.
- Each read of the Resource is judged by itself: both sides of a self-join, every part of a UNION, subqueries, CTEs. The condition must be in the SELECT that reads the table; a filter in a query around it comes after rows were counted, ranked or limited. HAVING, `FILTER` and `CASE` do not count.
- It must hold for every row: as an AND condition of WHERE or of an inner join's ON, or in both branches of an OR. For a table that an outer join adds, it belongs in that ON: `customers c LEFT JOIN orders o ON ... WHERE o.deleted_at IS NULL` loses the customers whose orders are all deleted. In WHERE it counts there only if it is not true for NULL (`o.status <> 'CANCELLED'`). A FULL JOIN needs a subquery that has the condition.
- Any spelling with the same meaning counts: operands swapped, NOT, `NOT IN`, `<> ALL(ARRAY[...])`, `IS [NOT] DISTINCT FROM`, a bare boolean column. So does an equality with constants that meet the condition (`status IN ('PAID', 'DONE')` for `status != 'CANCELLED'`), when Sidewit can compare them: numbers, booleans and text other than `uuid`. A comparison that is not true for NULL proves `IS NOT NULL` (`paid_at >= :start`). A parameter proves nothing else, because the same SQL can run with another value: `status = :status` needs the condition next to it.
- For `!=`, NULL is not the excluded value: `status IS DISTINCT FROM 'CANCELLED'` counts, and `<>` does too. Metrics compile to `<>`, which leaves NULL out.
- A condition that allows only excluded rows (`status = 'CANCELLED'`, also as the value given for a parameter) is `required_condition_conflict`. In Generate, both codes request repair, and the prompt tells the model that a question about the excluded rows is unanswerable.

char, real/double precision, other user-defined types, and numeric/boolean → string conversions are not evaluated. If allowed-value validation needs such a conversion, reject with `value_unverifiable`. Parameters passing through value-changing casts are not restricted to the field's original allowed values; their results are checked using actual values at invocation. Unevaluable input expressions are rejected when saving a Tool.

### 7.4 Name resolution

Implemented in `validation/sql_analysis.py`, on names as the database stores them.
- Identifiers follow PostgreSQL stored-name rules: fold unquoted names to lowercase and preserve quoted names. The same rules apply to tables, columns, aliases and CTEs (`"Orders"` differs from `orders`).
- Check columns directly referenced by each SELECT against that SELECT's FROM/JOIN sources.
- Visibility depends on **where** a name is used. FROM contains comma-separated groups, each a JOIN tree. JOIN binds more tightly than commas (`a, b JOIN c ON ...` means a and (b JOIN c)). Parenthesized JOINs form nested trees; an aliased parenthesized JOIN (`(a JOIN b) AS j`) is one item. Correlated subqueries see all outer FROM items. LATERAL items and FROM table-function arguments see **preceding** items, except that the right side of a RIGHT/FULL JOIN cannot see that JOIN's left side. JOIN ON sees only items up to that JOIN within the same group. Unqualified names use the JOIN state at their location. Non-LATERAL derived tables and CTEs cannot see sibling FROM items.
- `JOIN ... USING (c)` and `NATURAL JOIN` merge shared columns. A USING column missing on either side produces `unknown_field`; multiple matches on the left produce `ambiguous_field`. The join compares the merged columns by equality, and a comparison with a bare merged column compares every side it merges; value policies (§7.3) see both.
- Table column aliases (`orders AS o(x, s)`) rename leading columns. On a CTE reference (`FROM cte AS x(a)`) they rename that reference only, over the CTE's own column list. The names that a column list gives to a query (`WITH r(n) AS (...)`, `(...) AS q(a, b)`) are for its readers; its own ORDER BY does not see them.
- The recursive part of a `WITH RECURSIVE` query reads the columns of the whole query, and a column carries a field's values only if both parts do.
- Parentheses in FROM may wrap a JOIN at any depth (`((a JOIN b ON ...))`); around a single table, function or aliased subquery they are a syntax error, as in PostgreSQL.
- A set-operation column keeps a field's domain only when every arm reads that field, including the arms of nested operations (`A UNION B UNION C`).
- GROUP BY, ORDER BY and DISTINCT ON of a SELECT take an output column by its bare name or its position (parentheses aside; ROLLUP, CUBE and GROUPING SETS elements included), GROUP BY by name only if no column of FROM has that name. Anything else, such as `ORDER BY a + 1` or `ORDER BY a COLLATE "C"`, is an expression over input columns. A name of two outputs is rejected unless both are the same expression, and GROUP BY may not take an output containing an aggregate or window function (`sql_analysis_error`). The ORDER BY of UNION/INTERSECT/EXCEPT takes only output column names or positions (`sql_analysis_error` otherwise).
- An unaliased output column gets PostgreSQL's name in ORDER BY, GROUP BY and derived-table references (`validation/output_names.py`): `count(*)` → `count`, `CASE ... ELSE amount END` → `amount`, `x::text` → `x`, `trim(x)` → `btrim`, a scalar subquery → its first column.
- A bare table alias used as a value (`SELECT o FROM orders o`, `(o).status`, `count(o)`) is a PostgreSQL whole-row reference: one composite value carrying every column. Value policies cannot follow it, so it is rejected with `unknown_field` and a message to select `o.*` or name the columns, although PostgreSQL accepts it. A column with the same name as its table is still a column.
- An aliased parenthesized JOIN (`(a JOIN b ON ...) AS j`) is its own scope: its ON clauses and LATERAL items see the items inside it, while the query around it sees only `j`.
- A function in FROM without an alias is named after the function, and so is its column (`SELECT generate_series FROM generate_series(1, 3)`). `unnest(...)` without a column list skips field checks, because the array may hold rows; a list such as `unnest(...) AS t(x)` enables them.
- The placeholder-in-literal check matches `:name` only when not preceded by a letter or `:`: not in `'10:30'` or `'a::b'`.
- `undeclared_relation` checks only `JOIN ... ON a = b` between two Context tables.
- Development tests in `backend/tests/test_postgres_parity.py` EXPLAIN SQL against real PostgreSQL to compare name/structure verdicts. They are not part of product runtime. Add supporting SQL cases there when changing name-resolution rules.

### 7.5 Tool validation

Tool validation (save, update, revalidation and `/validate` with `input_schema`) uses `DEFAULT_POLICY`.
1. Check the §4.1 input-schema constraints (`invalid_input_schema`).
2. Validate SQL using `input_schema` inputs as declared parameters. Differences between placeholder and input sets produce `undeclared_parameter` or `unused_parameter`.
   Optional inputs without a default must be guarded (`optional_input_unguarded`): omitting one then removes exactly its condition instead of comparing with NULL. Array inputs must be compared element-wise (`array_input_misused`).
3. Compare input enums and defaults with Context allowed values (`input_enum_conflict`, `value_not_allowed`).
4. Check metric-bound Tools against their contract (`metric_contract_mismatch`).
5. `checks` begins with `input_schema`.

Tools store no argument values, so Tool validation does not produce `parameter_type_mismatch`. Invocation checks actual arguments using the same static value validator.

---

## 8. State transitions

```
Question ──/generate──▶ Generation (in memory)
                          ├─ ambiguous     → Application asks for clarification
                          ├─ unanswerable  → Application handles the failure
                          ├─ (failed)      → Error response (see §5.3)
                          └─ ok            → Validated SQL Operation
                                               ├─ Saved Tool reused → Review and use
                                               └─ New draft
                                                    │ [Create Tool draft]
                                                    ▼
                                               /tools/draft (no LLM)
                                                    │ User review/edit
                                                    ▼
                                               /tools (validate, then save to a Tool file)
                                                    ▼
                                               Tool[valid]
                                                    │
                     Context changes → Revalidate ─┬─▶ valid (context_version updated)
                                                   └─▶ invalid → Edit and revalidate → valid
                                                    │
                                               /tools/{tool_id}/invoke → SQL Operation
```

---

## 9. Evaluation

The goal is a reproducible regression suite for Generate quality. Default scoring executes no SQL and does not ask an LLM to judge correctness. An optional development-only mode compares results in a disposable PostgreSQL database. Published suites are **regression evaluations**, not evidence of general accuracy.

### 9.1 Golden Case format

Each suite contains `evals/<suite>/context.json` and `cases.yaml`. The Context fixture uses the creation API's `name`, `dialect`, `timezone` and `definition`, with an evaluation-specific name such as `eval-commerce`. `cases.yaml` contains a shared `reference_time` and a `cases` array. Per-case reference times override the shared value. All reference times require timezone offsets.

```yaml
reference_time: "2026-10-02T09:00:00+09:00"
cases:
  - id: busan_revenue
    category: parameterization
    question: 부산 지역 매출
    expect:
      status: ok
      resources: [orders, customers]
      fields: [orders.amount, customers.region]
      joins: [[orders.customer_id, customers.id]]
      aggregates: [{ function: sum, field: orders.amount }]
      constraints:
        - { field: orders.status, op: "=", value: COMPLETED }
        - { field: customers.region, op: "=", parameter_value: 부산 }
      parameters: [{ value: 부산, type: string }]
      forbidden_parameter_values: [COMPLETED]
      forbidden_literals: [부산]
      forbidden_constructs: [relative_time_function]
```

- `expect.status` is required; other expectations are optional. `source` (`plan` | `metric` | `generated_sql`) may also be specified.
- `fields` / `forbidden_fields`: required / forbidden `resource.field` references.
- `joins`: require an equality join between two fields in WHERE or JOIN ON, or between a field and the column of an `IN` subquery, regardless of operand order.
- `aggregates`: required SELECT aggregates (`count / sum / avg / min / max`, `field` as `resource.field` or `*`, `distinct` defaults to false). Treat `COUNT(*)`, `COUNT(1)` and `COUNT(field)` on a non-null field without outer JOINs as row counts.
- `group_by`: fields required in GROUP BY.
- `constraints`: field, comparison operator and an optional target (at most one of `value`, `parameter_value` or `parameter: true`). Section 9.2 says when a condition counts.
- `parameters`: match required parameters by value, optional type and optional `name` (saved Tools, whose input names are fixed).
- `forbidden_parameter_values` / `forbidden_literals`: detect regressions that parameterize Rule constants or hard-code user values as literals.
- `forbidden_constructs`: `select_star`, `relative_time_function`.
- `parameters` values may be `null` (an omitted optional Tool input) or arrays (`type: "string[]"`); arrays match by elements, ignoring order. `= ANY(:xs)` / `= SOME(:xs)` count as an `in` constraint and `<> ALL(:xs)` as `not in`.
- Provenance: `origin` (`tool` | `generated_sql` | `metric`) requires the step's source. `tool` names the saved Tool the step must reuse, and `argument_sources` (`{input: provided | default | omitted}`, requires `tool`) checks how its inputs were filled. Constraints read a null guard (`:x IS NULL OR ...`) with the value the input had: its condition counts when the input was given and not when it was omitted.
- Optional `reference` is author-written SQL. The default AST scorer does not use it for scoring; execution-result evaluation runs it to obtain expected rows. Set `reference.ordered: true` when result order matters, and `reference.decimal_places: N` (0-12) to compare numbers rounded to N places (see §9.2). A multi-operation case uses `references` instead: one per `expect.steps` entry, in the same order.
- Empty suites, duplicate case IDs, invalid timezones or Context integrity, and contradictory comparison targets fail before execution. So do unknown keys in any object (cases, expectations, steps, constraints, aggregates, parameters, references, Tools) and expectations naming a resource, `resource.field` (case-insensitive; aggregates may also use `*`) or saved Tool input (`argument_sources`, `parameters[].name` of a `tool` step) that the suite does not define: a misspelled forbidden field would otherwise always pass.

An optional `tools.yaml` lists the saved Tools the suite needs (`name`, `description`,
`input_schema`, `statement`). Before running cases, the runner leaves the suite Context with
exactly these Tools: it creates missing ones, updates changed ones with `expected_version`,
enables disabled ones and deletes other Tools of that Context. A Tool that is not `valid`, or a
name used by another Context (Tool names are unique per server), is a setup error. Without
`tools.yaml`, the runner does not touch the Context's Tools. A case expecting a `tool` that
`tools.yaml` does not list fails when the suite loads.

For `source: plan`, a one-operation plan can use the ordinary SQL expectations above.
For multiple operations, set `expect.steps` to 1–5 objects containing those SQL expectations
and omit top-level SQL expectations. The count must match exactly. Independent steps are
matched one-to-one without requiring response order; one operation cannot satisfy two entries.
A multi-operation response without explicit step expectations fails with a setup guidance message.
Each operation is independently revalidated with its own source policy (Tool, generated SQL or metric contract). Reported validation
errors retain their step IDs. Malformed plans and invalid step IDs fail evaluation.

### 9.2 Scoring

- Compare status first. For `ok`, check the public validation result and rerun static validation.
- Extract resources, fields, joins, aggregates, group_by, constraints and forbidden constructs from the sqlglot AST; do not compare SQL strings. The scorer implements field tracking independently of the validator to avoid hiding the validator's tracking bugs.
- Supported comparisons: `= / != / <> / IN / NOT IN / >= / <= / > / <`, accounting for NOT/AND/OR, operand reversal, direct-field cast/date wrappers and BETWEEN. Compare numbers with Decimal when either side is a number (two strings compare exactly), dates at midnight in the Context timezone, and date-times by instant.
- A constraint is met when every row the answer is made of had to meet it, however the SQL says so. It speaks of the rows read from its table; `joins` checks how they belong to the others:
  - Conditions count in WHERE, HAVING and an inner join's `ON`, in a derived table or CTE, and in an `IN`/`= ANY` subquery or a correlated `EXISTS`. A condition on a column also holds for a column that a join makes equal to it, and for another read of the same row (an equal single-column primary key). `IN ('A')` is `= 'A'`, `x <> 'A' OR x IS NULL` is `x IS DISTINCT FROM 'A'`, and `active` is `active = TRUE`.
  - Conditions do not count in one branch of an OR, in `NOT IN`, `NOT EXISTS`, an uncorrelated `EXISTS` or the second query of an EXCEPT, nor in a `FILTER` or `CASE`. An exclusion written as an anti-join is therefore not recognized.
  - Every place that reads the table needs the condition: each part of a UNION, scalar subquery in the SELECT list, derived table and side of a self-join. Parts of a UNION that have a table in common, be it in the parts themselves or joined to or filtered by the UNION, answer the same question, so one that leaves the constrained table out does not meet it. A table that only decides which rows count (a semijoin, a compared subquery) needs the condition only if the answer does not read that table itself. In a recursive query the first part decides. Questions that compare a limited number with an unlimited one need execution scoring instead.
  - An outer join's `ON` limits the side whose rows may be missing, and no row of the other side; FULL limits neither. That side counts only if the SELECT list reads it (`SUM(o.amount)` over `customers c LEFT JOIN orders o ON ... AND o.status = 'COMPLETED'`), or a later join or WHERE needs its row.
  - An exclusion (`!=`/`not in` with a target) must be the only test of that field in any condition, apart from `IS NOT NULL` and tests the case expects as well: `status <> 'CANCELLED' AND status LIKE 'P%'` drops more than the question asked.
- The default evaluator checks explicit AST expectations. It does not prove complete semantic equivalence, aggregate results/row counts or Rule application on every path. Optional execution evaluation compares actual result rows with an author-written reference over synthetic data, still without proving general semantic equivalence.
- Case results include pass/fail, failed expectations with explanations, generation_id, reference_time, request latency, available token usage, validation errors and each step's provenance (`tool:<name>`, `generated_sql` or `metric`). Execution mode also records row counts and comparison status, never result rows. Request errors count as failures, and remaining cases continue, except an API without an LLM provider (`503 llm_not_configured`), which stops the run as a setup error.
- Execution mode runs reference and generated SQL in read-only transactions, once with the suite Context's timezone and once with UTC as the session `TimeZone`. The application running the SQL chooses that setting, so the rows must match under both: a `date` bound on a timestamp column or `date_trunc` that is right only in a Seoul session fails with a TimeZone message (bind timestamps as `date-time` with an offset, §4). A reference whose rows differ between the two is a setup error. It binds null and array parameters. Only a `:name` placeholder token (PostgreSQL tokenizer, as in validation) for a declared parameter is bound; `:word` in string literals, dollar quotes and comments stays text.
- Rows compare as multisets (in order with `ordered: true`), column by position with equal column counts; column names are ignored, so another column order or an extra column fails. Numbers compare by value across SQL types, booleans never equal numbers, strings compare exactly and timestamps by instant. Numbers compare exactly unless the reference sets `decimal_places`, which rounds every number on both sides half away from zero to that many places first. A plan matches when its operations' rows pair one-to-one with the references' rows in any order; a mismatch reports how many references no operation reproduced.

The commerce suite has 23 cases (`ok`: 17, `ambiguous`: 3, `unanswerable`: 3). Period cases use half-open ranges with reference time `2026-10-02T09:00:00+09:00` and timezone `Asia/Seoul`.

### 9.3 CLI

Requests go to a running Sidewit API. Provider and model follow server configuration.

```bash
docker compose run --rm --no-deps -v "$PWD/evals:/evals:ro" api sidewit-eval run /evals/commerce --api-url http://api:8000
```

For an execution-result baseline, use `bash scripts/run-execution-eval.sh [--suite
execution-workshops|tool-workshops]`. This opt-in script
uses a separate API data directory, a synthetic PostgreSQL fixture, a non-superuser read-only
role and the evaluator's development dependencies. `--execution-url` requires a
`postgresql+asyncpg` URL naming a database ending in `_eval`; all selected `ok` cases must
have a `reference`, or one `references` entry per expected step. The production API remains database-independent. See
[evaluation guidance](../evals/README.md#execution-result-baseline).

- Defaults: `--api-url http://localhost:8000`, `--timeout 120` seconds. Use `SIDEWIT_API_KEY` or `--api-key` when authentication is enabled. Select cases with `--case` and write JSON reports with `--out`.
- `--repeat N` (1-50) runs the whole selected suite N times after one Context/Tool sync. Reports keep every run (`run` on each case result; `total`/`passed`/`failed` count runs) plus `pass_rates` per case; the text output groups each case as PASS, FLAKY or FAIL with `passed/runs` and counted distinct failures. The exit code is 0 only when every run passed. `--markdown PATH` also writes a Markdown table of the same results, for pull requests or CI job summaries.
- Create the suite's Context if missing; update it with `expected_version` when it differs from the fixture. It remains after evaluation, with the suite's Tools when `tools.yaml` exists.
- Exit codes: 0 when every case run passed, 1 for case failures, 2 for setup, connection or report errors. A Generate response of `503 llm_not_configured` is a setup error and stops the run. `--out` and `--markdown` paths are checked before the first request; if writing still fails after the run, the CLI prints the summary (and the JSON report when `--out` failed) and exits 2.
- Real-provider runs call an LLM and are excluded from default CI. Do not report CI FakeProvider results as real-model quality.

---

## 10. UI

JSON numbers that the browser cannot preserve exactly are never silently rounded. API responses produce `numeric_precision_loss`. The Context and Tool lists are the exception: they only feed names, versions, statuses, counts and metric pickers, so they still load, and opening that Context or Tool reports the error. Metrics JSON retains the original text and blocks saving. Integers must be within ±9007199254740991, and decimal values must survive a string round trip unchanged. Use an API client with exact numeric handling for values outside this range.

The UI is a React SPA with three screens. Every function is available through the API; the UI is an administrative convenience.

**Context**
- List and create Contexts.
- Import DDL within Schema: paste → Preview changes → apply table additions/changes. Imports use the current draft, allowing successive imports without saving.
- Preview additions, changes (including known values and value aliases an import removes), deletions and relation changes. Add/merge is the default; full replacement is a separate Advanced action requiring preview confirmation.
- Block application if DDL, draft, pending foreign keys or server version changed after preview. Reapplying identical DDL shows no changes.
- Retain unresolved foreign keys for the editing session. Saving remains blocked until a later import resolves them or the user explicitly excludes them.
- Preserve DDL input across tab/panel changes. Confirm navigation away from unsaved Context/DDL edits, and retain edits after save failures. Reloading the latest version discards edits and imports only once it has been read.
- Edit Resources/Fields, including descriptions, `allowed_values` for enum-like fields only, and `known_values` / `value_aliases` for text fields. A repeated alias wording (compared as the server does: ignoring case, Unicode width and whitespace runs) is marked, counts as unsaved and blocks saving until the row is changed or removed.
- Edit Relations, Business Rules (optional constant: field/operator/value) and Metrics JSON. A constant's field ref resolves case-insensitively, as on the server; a ref to no field is shown as stored.
- Values are checked while typing for the field types the browser knows; those of any other type are left to the server.
- **Allow model-written SQL**(`allow_generated_sql`)
- Show versions when saving and a warning banner when revalidation finds invalid Tools.

**Playground**
- Keep Context and question visible by default. Metric/date settings and reference time live
  under collapsed **Additional options**; its summary shows active overrides even when closed.
- Keep validation badges, errors and warnings visible. Put check names and validation limits
  under **Validation details and limits** rather than repeating the full explanation per step.
- Show previous clarification answers as summaries with **Edit answer** controls. New questions
  remain expanded; submission and length/count checks include all previous answers.
- Show the submitted question, Context version, reference time, metric and date basis beside the result. Warn when inputs or Context change; label draft creation as using the previous result when appropriate.
- Select Context, enter a question and generate. Contexts with metrics offer metric selection and, when model-written SQL is allowed, **Answer only with a registered metric** (`require_metric`).
- `ok`: read-only Monaco SQL, a Parameters table, validation results/warnings, provenance badge (saved Tool / metric contract / model-written SQL), and an explanation that execution safety, access control, cost and business correctness are not guaranteed. Provide [Copy SQL], [Copy JSON] and [Copy API request]. New results offer [Create Tool draft]; reused Tools link to their name/version instead. No feedback buttons are shown.
- `ambiguous`: reason, structured questions and an answer form. Choices fill an editable answer;
  free text is always allowed. Continue resubmits the original request, accumulated answers, fixed
  reference time and expected Context version. Disable continuation after inputs/Context change;
  retain answers on request failures. A fresh Generate action starts a new request without answers.
  Model-authored reasons/questions follow the original question's language; server-generated
  contract messages remain English. `unanswerable`: reason.
- `422 generation_invalid`: show "Rejected generation". Fetch rejected SQL through `GET /generations/{id}` and show it only in a collapsed debug view, visually distinct from a valid Operation (dashed red border, "Not validated · Do not execute"). Do not provide copy buttons or Tool draft entry points for rejected SQL. Other request errors use their own error messages.
- Explain that recent generation history is held in server memory and disappears on restart.

**Tools**
- List name, Context, status badge and version, with a `metric` badge for bound Tools, plus [New Tool].
- Editor: name, description, input editor (name/type/format/list/required/default/description/enum) and Monaco SQL editor. Repeated input names block saving; reordering optional inputs is not a change, since the server keeps no order for them. Debounce `/validate` calls while editing and show errors inline. Explain that `NOW()` is allowed and validation is not a Generate-compatibility check.
- Enable [Save] only after validation against the current edits and Context version. After Context changes, do not reuse an old passing verdict while revalidation is pending or failed. An unedited form follows the saved Tool. If the Tool changes elsewhere during an edit, notify the user without discarding edits; version conflicts return 409.
- When a draft cannot be created from a generation, show the reason with **Try again** and a link to an empty Tool, not a form that a later answer would replace.
- Metric-bound Tools have read-only SQL and input names/types; **Rebuild from contract** updates them.
- Saved Tool names remain editable. Save validates the name and SQL and keeps the same
  `/tools/{tool_id}` editor address. Duplicate-name errors preserve edits and allow
  choosing another name. If another request renamed the Tool, preserve local edits and offer
  explicit reload by ID; never silently replace the editor contents.
- Test invocation panel: form initialized with `example_arguments`, with the response displayed as JSON.

- Lock inputs and SQL editing during save, delete or contract rebuild requests. On failure, unlock without discarding inputs.
- After a failed contract rebuild, re-read the saved Tool without retrying the write or replacing
  editor contents. Save, activation and rebuild conflicts offer an explicit reload even if the
  automatic read-back fails. A successful reload clears the resolved write errors; a failed
  reload preserves the editor contents.
- Confirm navigation away from unsaved Tools; while requests are pending, ask users to remain until completion. Navigation after successful save/delete needs no additional confirmation. Browser close/refresh uses the native leave-page warning.
- Invocation parameter tables use the response Operation, not the current form. Warn when the result belongs to an earlier saved Tool or Context version.

**Implementation notes**
- Route ids are encoded as one API path segment. An id that names no resource (unknown, malformed, or one that could not be a single path segment) shows a not-found state.
- Avoid labels suggesting SQL execution, such as `Run Query` or `Execute SQL`. Use "SQL operation" or "Resolved SQL operation" together with "not executed by Sidewit".
- Tool input lists and invocation forms follow the contractual input order: `input_schema.required`, then optional inputs by name. An empty optional input is omitted, but an enum choice of `""` is sent as `""`; text that does not parse as the input's type (including an incomplete date) blocks invocation with an error rather than being omitted. Invocation results and saved Tool plan steps name omitted and defaulted inputs.
- Bundle Monaco locally and load it lazily only on screens that display SQL.
- Require administrator sign-in before mounting the management UI. Use the HttpOnly session
  cookie on `/api/web` routes; never store API keys or session tokens in localStorage.
- Provide Sign out in the header. Preserve the existing unsaved-navigation confirmation before
  logout, clear cached management data on success, and return to the login screen. A later sign-in
  opens the Playground instead of immediately repeating logout.
- Block navigation while logout is pending. Background session-expiry responses must not offer
  a competing login during logout. Signing in from an unauthenticated `/logout` URL opens the
  Playground without revoking the new session.
- On session expiry, hide the management UI while preserving mounted editors and their unsaved
  contents; show sign-in and restore the editor after successful authentication. Other tabs learn
  about revocation/expiry when their next management request returns 401.

---

## 11. Storage

Sidewit uses no database. State lives in files under the data directory (`SIDEWIT_DATA_DIR`, default `/data`), mounted as a volume when deployed.

```
/data
├─ contexts/<context_id>.json
└─ tools/<tool_id>.json
```

- Files use UTF-8 JSON, sorted keys and two-space indentation for readable diffs. Numbers are preserved without precision loss.
- **At startup**, read and validate every file. Unreadable directory listings or any format/integrity error (invalid JSON, failed Context validation, duplicate names, Tools referencing missing Contexts, etc.) report the path and cause and prevent startup. Missing directories are created empty; unreadable directories are never treated as empty.
- **Writes** use a temporary file in the same directory, fsync, rename and parent-directory fsync. One API process serializes changes synchronously without intervening awaits. Save the Context before Tool revalidation results. This is not a multi-file transaction: failures or interruptions can leave partial changes, so clients must retrieve current versions. Tools tied to older Context versions are revalidated before invocation. Failed writes restore memory and validation caches; if files cannot be reloaded, the API fails closed with 503 `storage_unavailable`. The next request or health check retries the reload at most every 5 seconds (`RESTORE_INTERVAL_SECONDS`), so a transient error heals without a restart; reloads publish only a complete snapshot, and other requests in between fail at once without re-reading files.
- Files are written by the API's non-root user with the mode of a normal file creation (`0666` minus the umask); replacing a file keeps its existing mode.
- Version conflicts (`expected_version`) and name conflicts use current in-memory state.
- New Tool files use immutable UUID filenames. Existing name-based files retain their paths;
  the Tool name is read from the JSON contents. Renaming updates one file atomically without
  moving or deleting it. Duplicate Tool IDs or names prevent startup. Renames invalidate cached
  validation and in-flight plans; historical generation snapshots keep their original names.
- Tool validation caches belong to each store instance. Context/Tool saves invalidate related verdicts; recovery and shutdown clear the cache. Caching does not eliminate all SQL reparsing: invocation always checks actual input values.
- Stored records are immutable snapshots shared by readers; a save stores a new record. Each stored Context version's definition is parsed once and reused by listing, validation, invocation and generation until that Context is saved again.
- **Use one instance and one API worker.** Hold the data directory's `.lock` for the process lifetime; a second process opening the same directory refuses to start. Use a local filesystem. Network shares and multiple instances are unsupported.
- Manual file changes take effect only after restart, and a running Sidewit may overwrite them. Stop Sidewit before editing files directly.
- Back up by copying the directory. Restrict access because it contains Contexts with schema descriptions, business rules and allowed values.
- Generations are not stored in this directory (§3.4).

---

## 12. Config bundles

A config bundle keeps Contexts and saved Tools as files for review, CI and moving between
environments. It is a directory with one subdirectory per Context:

```
<bundle>/<context-dir>/context.yaml        name, dialect, timezone, allow_generated_sql, definition
<bundle>/<context-dir>/tools/<name>.yaml   name, description, enabled, input_schema, statement,
                                           metric_binding (only for metric-bound Tools)
```

IDs, versions, timestamps, statuses and validation results are environment-specific and are not
stored. Names identify Contexts (unique per server) and Tools (unique per server); a Tool file
must be named `<name>.yaml`. Any other YAML file (`.yml`, a Tool outside `tools/`, a Context at
the root or one level too deep) and anything else inside `tools/` is an error rather than
ignored, so a misplaced file is never left unchecked and `--prune` cannot delete its Tool by
accident. Hidden files and directories (`.git`, `.github`) are not part of the bundle, and
other files, such as a README, are left alone. `dialect` is required.

Descriptions are compared and validated stripped, as the API stores them. Context directory
names are derived from the name for readability and carry no meaning. Unknown keys, invalid
YAML, invalid values, symlinks and a Context name in two directories fail with the file's path.
So do a repeated key in one mapping (YAML would silently keep the last one), aliases (`*name`,
which can expand exponentially), merge keys (`<<`) and keys that are not strings (`1:`; quote
it).

Unquoted values are read by the YAML 1.2 core schema, as they look: `NO`, `on`, `12:30` and
`2026-01-01` are text, `010` is 10, and only `true` and `false` are booleans. Multi-line SQL is
written as a YAML literal block (SQL containing tabs or carriage returns is quoted instead, as
is text with other YAML line breaks such as U+0085).

The `sidewit` command (in the API image and the Python package):

- `sidewit validate <bundle> [--strict]` runs the checks the API applies on save — Context
  integrity, size and generation policy, then each Tool's `input_schema`, SQL validation,
  allowed-value conflicts and metric binding against its bundled Context — with no server,
  database or LLM. Context and Tool names must be unique across the bundle
  (`duplicate_context`, `duplicate_tool`). Tools of a Context with errors are not checked. A disabled Tool that fails these checks is a warning, not an error: that
  is how the server parks a Tool a Context change broke, so its export must validate (and
  `--strict` fails on it). Exit 0
  without errors (warnings allowed unless `--strict`), 1 with findings, 2 for unreadable bundles. Findings print as `severity: path: code: message`.
- `sidewit export <bundle> --api-url URL [--context NAME ...]` writes the server's Contexts
  and Tools through the public API (`SIDEWIT_API_KEY` or `--api-key`). Rewriting an existing
  bundle updates its Context and Tool files in place and removes the files of Tools that no
  longer exist; a full export (no `--context`) also removes Contexts that no longer exist,
  while a partial export leaves other Contexts alone. Other files are left alone, new
  Contexts never reuse an existing directory (compared without case, as on macOS and
  Windows), and a bundle with an unreadable `context.yaml` is not written to. A redirect or
  a response that is not the Sidewit API stops it with an error; redirects are not followed,
  so the API key is not sent elsewhere.
- `sidewit import <bundle> --api-url URL [--context NAME ...] [--dry-run] [--prune]` first
  validates the bundle offline (any error stops it before a request), then checks for
  conflicts before any write: a Tool name owned by another Context, a changed
  `metric_binding` (which cannot change in place), or a disabled Tool that fails validation
  and that the server does not already hold unchanged (the server cannot save it). It then creates or updates each Context
  (`expected_version` from the current read), re-reads that Context's Tools, and creates,
  updates (`expected_version`), enables or disables Tools to match. Tools of a bundled
  Context missing from the bundle are deleted only with `--prune`; Contexts missing from the
  bundle are never changed. Each action prints as it is applied; `--dry-run` prints the same
  actions without writing. An API error stops the import and names the request; the actions
  printed before it stay applied. Afterwards it warns about enabled Tools of the bundled
  Contexts that are invalid on the server (for example ones the bundle does not list that a
  Context change broke); disabled Tools are left out. Exit 0 on success (warnings
  included), 1 for findings, conflicts or API errors, 2 for usage, connection or file errors.

Import uses the same validation as the UI and API, so a bundle that passes `validate`
normally imports; the server still decides (for example after a concurrent change, which
returns `version_conflict`).

