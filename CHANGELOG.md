# Changelog

## 0.1.0 — 2026-12-14

First release. Images: `ghcr.io/seo92js/sidewit-api:0.1.0` and
`ghcr.io/seo92js/sidewit-web:0.1.0` (linux/amd64 and linux/arm64). The breaking changes
below are relative to earlier release-candidate builds from source.

### Breaking changes

- The web image runs nginx as the unprivileged UID 101 and listens on container port 8080
  instead of 80. The bundled Compose file is updated; anything else that targets port 80 of
  the web image (`docker run -p ...:80`, a Kubernetes Service, a mounted nginx config with
  `listen 80`) must switch to 8080.

- Some SQL that used to validate is rejected (revalidate saved Tools, e.g. by saving the
  Context or calling `/validate`): text that PostgreSQL's own grammar rejects, functions called
  with a wrong number of arguments, unknown operators and `B'...'`/`X'...'` strings (see
  Validator under Fixes); array text compared via `ANY`/`ALL` on fields with allowed values or
  registered constants; a subquery in the ORDER BY/LIMIT/OFFSET/FETCH of a set operation; and
  server period bounds combined with OR or placed on different expressions. Generate Tool
  plans whose `periods` pair is not one of the Tool's `period_inputs` return 422.

- `sidewit validate` and `sidewit import` stop at a YAML file that is not where a bundle keeps
  it (`.yml`, a Tool outside `tools/` or in a subdirectory of it, a Context at the root) and at
  any other file inside `tools/`. They used to skip most of these, and `--prune` then deleted the
  skipped Tool from the server.

- New request limits (422): Context names 200 characters, Tool descriptions 4,000, Generate
  `metric_id` 64 and `date_field` 512 (bundle files too); `integer` values outside the bigint
  range; `date-time` offsets of 16 hours or more; a `period` option on a metric without
  `time_fields`. A DDL script creating the same table name in a named schema and without a
  schema returns 422.

- The API container runs as a non-root user (UID/GID 1000, configurable with `SIDEWIT_UID`
  and `SIDEWIT_GID`). On Linux, `chown` a data directory written by an earlier root container
  before upgrading, and create `./data` before the first start (see DEPLOYMENT.md). New data
  files get normal permissions (0644 with umask 022) instead of 0600.

- The bundled Compose network uses a fixed subnet (`SIDEWIT_NETWORK_PREFIX`, default
  `172.30.255`) so the API trusts forwarded client addresses only from the bundled proxy.
  Recreate the containers after upgrading.

- `date-time` parameters and arguments accept RFC 3339 with optional seconds:
  `YYYY-MM-DDThh:mm[:ss[.ffffff]]` with `Z` or a `±hh:mm[:ss]` offset (`T`/`Z` in either case).
  Week dates, hour-only times, basic format, a space instead of `T` and more than six
  fractional digits are rejected.

- The SQL function allowlist is written in PostgreSQL names and checks the name PostgreSQL
  resolves. Quoted names that differ from the built-in (`"LOWER"(x)`) and SQLGlot-only
  spellings (`median`, `timestamp_trunc`, `truncate`, `if`) are rejected. Revalidate saved
  Tools after upgrading.

- The API and web UI answer only Host headers listed in `SIDEWIT_ALLOWED_HOSTS` (default:
  `localhost`, `127.0.0.1` and `[::1]` with any port, plus `api:8000` in Compose) and return `421 host_not_allowed`
  otherwise, so a DNS-rebinding page can no longer call a loopback-bound API with the default
  empty API key or `admin/admin`. Remote deployments must add their public host, e.g.
  `SIDEWIT_ALLOWED_HOSTS=["localhost","localhost:*","api:8000","sidewit.example.com"]`.
  `/api/v1/health` is exempt, and `/mcp` keeps `SIDEWIT_MCP_ALLOWED_HOSTS`, whose entries now
  mean the same (`*`, any case, `name:*`). An entry that could never match, such as a URL as a
  Host or an Origin with a path, stops the API at startup.

- The bundled Compose file requires Docker Engine 25 or later (`healthcheck.start_interval`).

- Tool resource URLs now use the immutable UUID: `/tools/{tool_id}` and its invoke/refresh
  subpaths. Use `id` from create/list/get or `selected_tool.id`; names are editable labels.
  Name-based resource URLs are removed. Invoke responses also include `tool_id`.

- Every successful `POST /generate` response now returns `operations`, even for a single
  generated SQL or metric result. Read operation, validation, metric_binding and tool_suggestion
  from each step instead of the top level. No legacy response mode is retained.

### Config bundles

- `sidewit export` writes a server's Contexts and Tools as YAML (one file per Tool, SQL as a
  literal block) for Git review; `sidewit validate` runs the API's save-time checks offline
  for CI; `sidewit import` applies a bundle through the API after validating it and checking
  for conflicts, with `--dry-run` and opt-in `--prune`. Included in the API image.

### Distribution

- Version tags publish `sidewit-api` and `sidewit-web` images to GHCR (linux/amd64 and
  linux/arm64, with provenance and SBOM) and create the GitHub Release from this file. Compose
  runs a published release with `SIDEWIT_VERSION` (`docker compose pull`, `up --no-build`);
  building from source is unchanged. `scripts/check-release.sh` verifies the tag, versions,
  dated CHANGELOG heading and that the commit is on `main` before anything is published.

### Providers

- `SIDEWIT_OPENAI_BASE_URL` points provider `openai` at an OpenAI-compatible server (vLLM,
  Ollama, an internal gateway) with JSON-schema structured outputs, so questions, Context
  and Tool SQL can stay on infrastructure you control. `OPENAI_API_KEY` becomes optional;
  Generations record provider `openai-compatible`.

### Context values

- Text fields can declare `known_values` (stored spellings of an open-ended set, such as
  titles or cities) and `value_aliases` (user wording → stored value, such as
  `AI 입문 워크숍 → AI 입문` or `취소 → CANCELLED`). Both appear on the field's line in
  generation prompts. Values the model binds that match an alias are replaced before
  validation (`value_alias_applied` warning) when every use of the parameter is an
  equality with aliased fields; values outside `known_values` in generated SQL and metric
  operations warn with close matches (`value_not_known`). Direct Tool invocation is unchanged.
  Edit both in the Context schema editor; DDL merges drop hints that no longer fit.
- Generate warns (`value_not_in_request`) about text the model translated, reworded or guessed:
  a value compared with a text field that is neither in the question or answers nor in the
  Context, such as `'교토'` for a question about `京都`. It covers generated SQL, metric inputs
  and saved Tool calls; the SQL stays valid and is not changed.

### Required conditions

- A Context rule with a `condition` can be marked `"always": true` (**Required** in the rules
  editor): every SELECT that reads its table must have the condition, as with a soft delete or
  test accounts. Metrics get it from the server; generated SQL without it is repaired or
  rejected, and saving a Tool without it fails (`required_condition_missing`). SQL that asks only
  for the excluded rows is rejected too (`required_condition_conflict`). Adding such a rule marks
  the Context's Tools that lack the condition invalid. Rules are not required by default.
- Rule conditions and metric `fixed_filters` accept `"value": null` with `=` or `!=` for IS NULL
  and IS NOT NULL.

### Evaluation

- `sidewit-eval run --repeat N` runs a suite N times and reports per-case pass rates (PASS,
  FLAKY, FAIL with counted failure reasons); `--markdown` writes a summary table.
  `scripts/run-eval.sh` runs any suite in disposable containers with repeats, and a manual
  **Real-provider evaluation** GitHub Actions workflow runs suites with repository secrets,
  posting pass rates to the job summary.
- Golden suites can register saved Tools with an optional `tools.yaml`; the runner keeps the
  suite Context's Tools exactly in sync. Step expectations add `tool`, `origin` and
  `argument_sources`, and multi-operation cases can carry one `references` entry per step.
- The execution evaluator binds null and array parameters and matches plan operations to
  references in any order. `run-execution-eval.sh --suite tool-workshops` runs the new
  13-case saved Tool selection suite over the execution-workshops data.

### Fixes

- Config bundles and evaluation suites reject a repeated YAML key instead of silently using
  the last value, reject aliases (which could take minutes to expand) and merge keys, and read
  unquoted values as they look (the YAML 1.2 core schema): dates, `NO`, `on` and `12:30` are
  text and `010` is 10. Malformed bundle files (a key that is not a string such as `1:`, an
  integer too long to convert, deep nesting) end in a file error (exit 2) or a finding instead
  of a traceback. `sidewit export` no longer writes into an existing directory whose name differs
  only in case (on macOS and Windows that deleted hand-made `tools/*.yaml` files there) or
  whose name matches the hashed fallback. Text with U+0085, U+2028 or U+2029 survives a round
  trip. Redirects, non-JSON or unexpected API responses and a non-ASCII `--api-key` are
  reported instead of crashing, and `sidewit import` warns about enabled Tools of the
  bundled Contexts that are invalid on the server. A timezone name of 256 or more characters
  is rejected as unknown instead of returning `500` from the API. Evaluation suites: a date
  written unquoted (`value: 2026-09-01`) is now compared as the string it is, so such
  expectations can match; `reference_time` must be ISO 8601.

- Config bundles: a disabled Tool that a Context change made invalid (how the server parks
  one) now exports and validates with a warning instead of an error, and re-imports as a
  no-op; an import that would have to create or change such a Tool stops before any write.
  Validator messages show numbers compared with numeric fields unquoted (`3`, not `'3'`),
  check the rows of a bare `ARRAY(VALUES ...)` as values, and treat an array-cast element or
  array-looking text (`'{A,B}'`) inside an array constructor as array text, which PostgreSQL
  decodes when another element is an array. DDL import says when it ignores `SET search_path`.

- Generation: Tool calls accept only the `periods` pairs listed as `period_inputs`; a metric
  answer with `date_field` but no period requests repair instead of answering over all time;
  Tool drafts and contract rebuilds keep the allowed values of a placeholder behind a text
  cast; prompts and repair messages write values as PostgreSQL literals (`'O''Reilly'`)
  instead of Python reprs; token totals include Gemini thinking tokens and the usage of
  rejected provider responses; Generation records list Tools too large for the catalog in
  `tool_catalog.oversized`; concurrent first requests share one store and history instance;
  `previous_day`/`week`/`month` start at the first local midnight where DST changes at
  midnight (e.g. America/Havana).

- Generation: a number counts as a period only before a whole word for a unit of time
  (`30일간의`, `7-day`), so the 10 of `재고 10 초과` and the 7 of `7 주문` written into the SQL ask
  for a repair again. Prompts leave out bookkeeping timestamps in any naming style (`updatedAt`,
  `LAST_MODIFIED_DATE`), not only `updated_at`. When two tasks of one plan are repaired at the
  same time, each gets the message about its own answer.

- Field types are recognized in all of PostgreSQL's spellings (`pg_catalog.int4`, `dec(5,2)`,
  `bpchar`, `timestamp (3) with time zone`). Allowed values, Rule conditions and metrics treated
  such fields as having an unknown type, and the web UI has the same list.

- Validator: `DISTINCT ON (alias)` accepts output column names and rejects positions outside
  the select list, as PostgreSQL does; whole-row references (`SELECT o FROM orders o`) are
  still rejected, now with a clear message. DDL import case-folds schema names (`Public` and
  `public` no longer collide) and warns with `rule_condition_invalid` when the imported
  schema breaks a Business Rule condition.

- Evaluation: an API without an LLM provider is a setup error (exit 2); `--out`/`--markdown`
  paths are checked before a paid run and a failed write still prints the report; suites
  reject expectations naming resources, fields or Tool inputs they do not define; the
  execution oracle binds only real `:name` placeholders (not `:word` in strings or
  comments); references can set `decimal_places` for rounded numeric comparison, and row
  comparison rules are documented. `scripts/check-backend.sh` passes pytest arguments intact.

- Web UI: an optional enum's "(empty string)" is sent as `""`; unparseable number and partial
  date inputs block Invoke instead of being omitted; Rule constants resolve field refs
  case-insensitively; route ids are encoded in API paths and unknown or malformed ids show
  "not found" instead of crashing.

- DDL import reads primary keys that pg_dump writes as `ALTER TABLE ONLY ... ADD CONSTRAINT
  ... PRIMARY KEY` (they were all dropped, so foreign keys without a column could not
  resolve either), including for tables created by an earlier import (pg_dump
  `--section=post-data`), and reports other changes mixed into an `ALTER TABLE` instead of
  dropping them silently. A merge keeps hand-set primary keys when the DDL declares none for
  that table, and drops them when it declares one.

- DDL import splits a script into statements as psql does and reads tables, enums and
  constraints by PostgreSQL's grammar, so a pg_dump file imports as it is. `COPY` data, psql
  commands, functions and `CREATE INDEX ... ON ONLY` no longer fail the whole script, and
  nothing is lost without a warning:
  - A foreign key to a table of another schema (`auth.users`) is skipped (`schema_mismatch`)
    instead of pointing at a table that only has the same name.
  - `LIKE` and `INHERITS` take over the columns of a table in the script; for any other table a
    `missing_source_table` warning says that they are missing. They used to be left out.
  - Allowed values follow `ALTER TYPE ... ADD VALUE`/`RENAME VALUE`, and CHECKs with
    `OR ... IS NULL` or several conditions joined by AND. A clause or CHECK that cannot be read
    is reported (`ignored_clause`, `unsupported_check`), and a `NOT ENFORCED` one is not used.
  - A merge drops an alias that became a stored value, which made the preview impossible to
    save.

- Web UI: the DDL import preview lists the known values and value aliases it removes; a
  repeated alias row (as the server matches aliases) is marked, counts as unsaved and blocks saving instead of showing
  "Saved" while it would be dropped; one Context or Tool holding a number the browser cannot
  keep exactly no longer hides the whole list (opening it still reports the number); the
  Tool editor names new inputs without repeating an existing name, blocks saving repeated
  input names (they were merged into one), and no longer stays dirty and saves identical
  versions after optional inputs are reordered.

- Web UI: saving a Tool keeps the allowed values of its date inputs. They were dropped, and
  invoking the Tool then accepted any date. **Reload latest** discards edits only once the new
  version has been read. A draft that cannot be loaded shows the reason with a link to an empty
  Tool, not a form that signing in again wiped. An unedited form follows the saved Tool, and a
  duplicate Tool name no longer suggests a reload that would discard the edits. Unfinished
  alias rows stay with their field when another table or field is removed, descriptions keep
  their line breaks, and values of a field type the browser does not know are left to the
  server instead of blocking the Context.

- The evaluator no longer scores some wrong answers as PASS. The execution-workshops fixture
  moves some timestamps next to midnight in Seoul and adds rows at the month boundary, so a
  month bounded in UTC or with an inclusive end returns other rows, plus a workshop whose
  bookings are all unpaid. The execution oracle runs SQL with both the suite Context's
  timezone and UTC as the session `TimeZone` and requires the same rows from each, so SQL
  that is right only in one session (a `date` bound on a timestamp column) fails; a reference
  that differs is a setup error, as is a timezone PostgreSQL does not know. Structural scoring
  counts a condition only if every row the answer is made of had to meet it (SPEC §9.2): not
  inside `NOT IN`, `NOT EXISTS` or one branch of an OR, not in one part of a UNION only, and in
  an outer join only for the side it limits and the query reads. It no longer lets
  `NOT IN (a, b)`, `<> ALL(:xs)`, `= b` or `<> a AND status LIKE 'P%'` satisfy "exclude a", or
  `IN (a, b)`/`IN (a, :p)` satisfy "= a"; reads every spelling of a condition alike
  (`<> ALL (ARRAY['a'])` is `<> 'a'`); compares two strings as strings (`'007'` is not `'7'`) while `forbidden_literals` still
  catches quoted numbers; and parameter expectations can name the parameter (saved Tool
  period bounds can no longer be swapped). Result rows no longer treat `true` as `1`.
  Execution results recorded before this change were measured on the earlier fixture.

- The validator reads SQL by PostgreSQL's own rules (the keywords, SELECT grammar, operator
  precedence, type names and function argument counts of versions 14 to 18) before SQLGlot, a
  parser for many databases, builds the tree. Development tests compare the verdicts with a
  real PostgreSQL.
  - Rejected now, with the line: `SELECT id, status, FROM orders`, `LIMIT 10, 20`,
    `INTERVAL 1 DAY`, `GROUP BY ALL`, `... LIMIT 1 UNION ALL ...`, `id = 1 = 2`,
    `extract(foo FROM x)`, the unknown operator in `a|-1`, `X'41'`, and a row lock after
    parentheses, `(SELECT ...) FOR UPDATE`. A data change in WITH, SELECT INTO and a row lock
    are the only error reported, without a missing table or column that follows from them.
  - Accepted now: `VALUES` as a statement, `FROM ((SELECT ...) a JOIN b ON ...)`, subqueries in
    the ON of an aliased join, `ROWS FROM (...)` without an alias, and the column that
    `WITH ORDINALITY` adds.
  - `t.* AS x` selects the columns of `t`, not one named `x`.
  - Values compared with a field that has allowed values are followed through `unnest(...)`,
    `(ARRAY[...])[1]` and `ARRAY(SELECT x FROM (...) q)`, which used to be unverifiable.
  - A name in ORDER BY, GROUP BY or DISTINCT ON means what it means to PostgreSQL. A selected
    column that two tables have (`SELECT o.id ... ORDER BY id`) is no longer ambiguous, and
    `GROUP BY 2` of an aggregate is an error.
  - Errors quote a part of the statement in PostgreSQL's words: `:name` instead of `%(name)s`,
    `CURRENT_TIME` instead of `CURRENT_TIME()`, `a ^ 2` instead of `POWER(a, 2)`.

- Generate finds the database clock by where PostgreSQL reads text as a date instead of by a
  list of query shapes. `created_at + 7 * interval '1 day'` and
  `(extract(year FROM created_at) || '-01-01')::date` are no longer
  `relative_time_unverifiable`; `greatest(created_at, paid_at) > 'today'`,
  `lag(created_at, 1, 'today')` and `'{today}'` compared with a date array no longer pass.

- An optional Tool input can guard several conditions
  (`:q IS NULL OR name ILIKE :q OR email ILIKE :q`, in any order). `:name` inside a string is
  `placeholder_in_literal` only where it was meant as a placeholder: `'{"active":true}'` is text.

- The validator closes query shapes that slipped past its checks, and now rejects SQL that
  PostgreSQL rejects (each verified against PostgreSQL 16; revalidate saved Tools):
  - Casts to catalog-lookup types (`'pg_authid'::regclass`, `regrole`, `regproc` and the other
    `reg*` types) are `function_not_allowed`; they revealed objects outside the Context.
  - Allowed values, registered constants and relative-time checks now follow column lists on
    a CTE reference (`FROM cte AS x(region, status)`), joins inside several parentheses,
    the equality `JOIN ... USING` / `NATURAL JOIN` implies (including a bare merged column),
    every arm of `A UNION B UNION C`, and `ROW(...)` comparisons.
  - Generate rejects literals PostgreSQL reads as the database clock through another
    operand: `greatest(created_at, 'today')`, `coalesce`, `CASE`, `ARRAY[...]`, a UNION
    column, a VALUES column, `OVERLAPS`, `created_at - 'today'`, `coalesce(max(created_at),
    'today')`, `generate_series('yesterday', 'today', interval '1 hour')` and `'to'` joined
    to `'day'` across a newline.
  - `sql_parse_error`: JOIN without ON/USING, ON/USING on CROSS or NATURAL JOIN, a comma
    inside a join, parentheses around a single FROM item, `'a' 'b'` on one line.
    `sql_analysis_error`: a repeated WITH name, an ORDER BY/GROUP BY position outside the
    select list, a scalar, ARRAY, IN or row-comparison subquery with the wrong number of
    columns. `unknown_resource`: `schema.table.column`.
  - `&&`, `<@`, `~*`, `!~*` and `ROW(...)` are no longer rejected as functions.

- SQL the validator cannot analyze is reported as `sql_analysis_error` instead of failing the
  request with `500 internal_error`. This covers `/validate`, saving and invoking Tools, and
  Generate, which now repairs such SQL once and records a failed Generation as usual.
  `ROWS FROM (...)` and a scalar subquery with an empty select list no longer crash it. A 2xx
  provider response that cannot be read (an HTML
  page from a proxy, truncated JSON, `"choices": null` from an OpenAI-compatible server, a
  Gemini body of the wrong shape) is now `502 llm_error` with a recorded Generation.

- The frontend pins Node 24 LTS (`frontend/.nvmrc`, also read by CI; `engines` with
  `engine-strict`, also in the image build), so `npm ci` on another major version stops with
  a clear message instead of failing tests later (Node 25+ enables Web Storage by default and
  its global `localStorage` shadows jsdom's).

- A Context whose saved Tool catalog exceeds 100,000 characters no longer fails every Generate
  with `422 tool_catalog_too_large`. The planner receives the Tools most relevant to the
  request (deterministic BM25 over words and character bigrams, no LLM call), each in full;
  smaller catalogs are sent unchanged. Generation details add `tool_catalog` (enabled count
  and the Tools sent). The `tool_catalog_too_large` error code is removed.

- Questions no saved Tool covers no longer fail intermittently with `422 invalid_tool_plan`
  when the model chooses the generation route but restates the question in
  `generated_tasks`. Those tasks are ignored on that route and the original question is
  generated; calls, reasons or clarifications there are still rejected. With `gpt-6-luna`
  this affected 5 of 10 repeated runs of two tool-workshops cases.

- Generation prompts `generate_v11` and `hybrid_v6` cut needless clarification questions from
  smaller models: an example where a described date settles the period, `unanswerable` limited
  to missing resources and fields, an explicit SQL route when no metric fits, and undescribed
  dates listed as a fact instead of an instruction to ask.

- The server computes relative periods for model-written SQL and saved Tool calls, as it
  already did for metrics. The model returns `periods` (kind and the two bound parameter
  names) instead of calculating dates; bounds must be used as `>= :start` and `< :end`
  (`period_bound_misused`), not in a row such as `(id, x) >= (5, :start)`, which lets earlier
  dates through. Prompt versions `generate_v11`, `hybrid_v6` and `tool_plan_v4`.

- Server-computed periods now include the current and previous calendar day, week, month,
  quarter and year (`current_month`, `previous_quarter`, ...) in metrics, the `period` request
  option, saved Tool calls and model-written SQL. Questions such as "이번 달" or "올해" could
  use neither a metric nor a saved Tool's date inputs before; the model wrote new SQL and its
  dates. A current period is the whole one, also after `reference_time`; `month_to_date` and
  its equivalents stop there. Prompt versions `generate_v12`, `hybrid_v7`, `metric_plan_v4`
  and `tool_plan_v6`.

- A metric `date_field` written without its resource (`settled_at`) resolves when exactly one
  of the metric's time fields has that name; the repair message lists the valid fields.

- Validator: value policies share one definition of a comparison. Allowed values, registered
  constants, relative time and request literals now cover simple CASE, NULLIF, row
  comparisons, `IS [NOT] DISTINCT FROM`, `= ANY(ARRAY[...])`, `COLLATE` and `IN (VALUES ...)`
  alike. A parameter hidden in an expression (`region = upper(:s)`) on a registered constant
  now fails closed with `value_unverifiable` under Generate.

- Validator: special date words are detected anywhere PostgreSQL reads them
  (`'00:00 yesterday'`), not only at the start of the text.

- Validator: PostgreSQL's `TABLE t` and other syntax SQLGlot misreads as a column named after a
  reserved keyword are rejected with `sql_parse_error` instead of resolving as a column.

- Validator: `unnest`, `json_agg`, `var_pop` and `@>` are accepted as documented. Output
  aliases resolve only as whole ORDER BY / GROUP BY items, `UNION ... ORDER BY` resolves
  output column names, and names inside an aliased parenthesized join resolve within that
  join, matching PostgreSQL. Subqueries SQLGlot does not scope fail closed for value policies.
  A comparison under NOT uses the negated operator, so `NOT (state = :s)` cannot bypass a
  registered `state <> 'RETIRED'` constant.

- Validator: unaliased output columns get PostgreSQL's names, so `ORDER BY count` and
  `q.count` over `count(*)` are accepted, and `q.year` over `extract(year FROM ...)` is no
  longer accepted. GROUP BY naming an aggregate or window output, and an ORDER BY name of two
  different outputs, are rejected as PostgreSQL does. A JOIN USING of two unknown tables reports them instead of
  failing with an internal error.

- Storage: a store closed after failed recovery answers 503 and retries the reload at most
  every 5 seconds, so a transient error heals without a restart and a broken directory is not
  re-read or logged on each request. Reads share stored snapshots and a parsed definition per Context
  version instead of deep-copying and re-parsing, and a field type is parsed once instead of
  on every validation.

- Mixed plans re-check only Context and Tool versions after generation instead of invoking
  every Tool twice; a Tool changed meanwhile returns 409 `tool_changed`.

- Admin sign-in limits apply per client behind the bundled proxy instead of to all clients.
  The proxy sets the forwarded address instead of appending a client-supplied one.

- The web image compresses static assets, caches hashed assets for a year, never serves
  `index.html` for a missing asset, and applies security headers on every response. Compose
  services restart automatically, and health checks run every 30 s instead of every 2 s.

- Web UI: Generate reconciles cached Context versions with the server, so a clarification no
  longer stays blocked after the Context changes elsewhere. A failed background refresh keeps
  the page and its inputs. A failed SQL editor load falls back to a plain editor with retry
  instead of replacing the app. The health indicator reflects outages and storage state.
  Version-conflict hints name the right resource.

- Require `truststore>=0.10.5` and update the lockfile. With earlier releases, connections to
  OpenAI opened at the same time could fail (502 `llm_error`) or leave certificate verification off
  on macOS and Windows (GHSA-pmqj-r2x2-vx88), and could crash the process on Linux. Rebuild API
  images.

- Require `pyasn1>=0.6.5` and update the lockfile to exclude vulnerable ASN.1 parsing
  releases used by Google Auth.

- Update DOMPurify to 3.5.1, minimatch to 11.0.12, react-router to 7.18.7, ws to 8.23.2 and
  cross-spawn to 7.1.2 for newly published npm advisories.

- Update DOMPurify to 3.4.17, Vitest to 4.1.12 and vulnerable npm transitive dependencies.
  Update the locked Python OpenTelemetry API to 1.45.1. CI now checks high/critical npm advisories.

- Treat empty OpenAI completion choices as a recorded provider failure with HTTP 502,
  instead of an unhandled indexing error.

- Handle Tool inputs named `constructor` without inheriting JavaScript object properties
  as example values or validation errors.

- Refresh saved Tool state after failed contract rebuilds without retrying writes or replacing
  editor contents. Offer manual recovery after rebuild/activation conflicts even when read-back
  fails, and clear resolved mutation errors after reloading.

- Require `certifi>=2026.10.19` and update the lockfile to exclude the compromised emSign
  certificate chain. Rebuild API images to use the corrected HTTPS trust bundle.

- Reject Context changes during standalone SQL, metric, fallback and repair generation,
  including initial requests without a pinned version. Failed snapshots cannot become Tools.

- Keep SQL-bearing parser/expression diagnostics out of public generation errors across REST,
  web and MCP while retaining detailed validation for repair and temporary history.

- Reject malformed Unicode in Tool schemas and arguments before writing files or returning
  operations, and in `/validate` parameter declarations and values before constructing
  diagnostics. Encode persisted records before creating temporary files. Return 422 for
  reference times outside the UTC/Context-local range and use consistent local prompt times.

- Remove anonymous PostgreSQL data volumes when the backend check cleans up its test container.

- Cache acyclic SQL lineage and deduplicate repeated value origins; bound analysis work
  so small repeated CTE graphs cannot expand exponentially or bypass cached Tool checks.
  Trace date inputs through parameters, casts and query outputs to reject hidden database
  clock values. Keep the Playground usable when browser storage is blocked or full.

- Apply safe JSON logging to preconfigured handlers and sanitize exported records, including
  messages, arbitrary extras and exception objects. Preserve sent HTTP statuses and original
  failure types after response start; distinguish incomplete responses and later failures.

- Keep failed MCP discovery checks out of the validation cache so later REST or MCP invocation
  persists the Tool's invalid status instead of leaving it displayed as valid.

- Protect navigation during pending logout and avoid immediately signing out a new login from
  `/logout`. Reject malformed Unicode passwords with 422 instead of an unhandled 500.

- Re-read Tool availability and versions after failed activation requests, including storage
  errors and lost responses. Preserve local edits and avoid automatically retrying writes.

- Reject contradictory generation/step sources before evaluation so generated SQL cannot
  be checked as a saved Tool. Preserve inferred step IDs in Tool drafts and saved provenance.

### Features

- Saved Tool inputs can be optional, have a default or bind an array. Omitted optional inputs
  take their default or bind null, and their SQL must use them only inside a null guard
  `(CAST(:x AS text) IS NULL OR column = :x)` (`optional_input_unguarded`). Array inputs are
  compared with `= ANY(:xs)` or `<> ALL(:xs)` (`array_input_misused`), and each element is
  checked against Context allowed values. Invoke responses and saved Tool plan steps report
  `argument_sources` (`provided`, `default` or `omitted`). Applications invoking such Tools
  must bind null and arrays. Tool selection uses `tool_plan_v5`. The Tool editor and invoke
  panel support optional, defaulted and list inputs.

- Add content-free JSON request logs across REST, web and MCP, response request IDs and MCP
  tool-call/HTTP-parent correlation. Record failure codes, versions, duration and actual LLM
  calls/reported usage, including timeouts. Rotate Docker logs and document the boundary
  between operational logs and application-owned audit records.

- Add an opt-in MCP Streamable HTTP endpoint in the API container with a separate Bearer key,
  Host/Origin checks, paginated Context/Tool discovery, generation and deterministic invocation.
  Share application processing with REST, including validation, version checks, clarification
  continuation, generation deadlines and temporary history. Document no-auth and client limits.

- Add a single environment-configured web administrator with `admin/admin` defaults, cookie
  sessions and logout. Remove browser API-key storage and the API-key dialog; public API
  authentication remains separate and unchanged. Preserve unsaved edits across session expiry
  and document credential recovery, container recreation and HTTPS deployment settings.

- Allow renaming saved Tools in the editor and update API. Preserve identity and activation,
  reject duplicate names, and keep atomic file writes independent of mutable names.

- Add persisted Tool activation, independent of SQL validity. Disabled Tools remain editable
  but are excluded from selection and invocation. Re-enabling validates against the current
  Context; version changes reject stale plans. Add list/editor controls and conflict handling.

- Return a ready-to-resubmit `continuation_request` for ambiguous generation responses,
  preserving options, prior answers, reference time and Context version. Use it in the
  Playground and document a minimal API client flow.

- Simplify the Playground with collapsed advanced options and visible active settings.
  Summarize previous clarification answers while keeping them editable. Collapse validation
  explanations and check lists while leaving errors and warnings visible.

- Reuse saved Tools and generate uncovered SQL/metric tasks in one independent plan. Reuse
  normal validation/repair, preserve original request values, and recheck versions after
  generation. No partial operations are returned on failure or clarification.
- Label generated steps in the Playground and allow saving each as a Tool draft with its
  generation/step provenance and metric binding.

- Evaluate saved Tool plans with independent validation and one-to-one step expectations;
  remove the unused Playground clarification display branch.

- Automatically select independent saved Tool plans in the API and Playground, falling back
  to metric/SQL generation when no saved Tool matches. Plans contain 1–5 validated
  operations with per-step Tool versions, SQL, parameters and validation results. Repeated
  Tools with different arguments are supported; partial success, duplicate calls, dependent
  chaining are not supported.


- Fix SQLGlot canonical names for boolean aggregates and string position; remove unreachable
  function allowlist entries. Avoid treating temporal-to-text comparisons as database-clock
  expressions. Lock Tool editing during explicit reloads and preserve drafts on reload failure.

- Add Tool conflict recovery, protect navigation after Context deletion, and allow correction
  of previous clarification answers with a client-side total-length check.
- Close dollar-string value/placeholder checks and database-clock bypasses in supported
  temporal comparisons; reject non-finite Context allowed values even for custom types.
- Render Tool-selection reference times in the Context timezone.
- Remove unused historical prompt files; previous versions remain in Git history.
- Add production CSP, framing and MIME-sniffing headers; use Node.js 24 for Docker and CI.


- Continue ambiguous requests with structured clarification choices or free-text answers in the
  Playground and API, preserving the reference time and checking the Context version.

- Select saved Tools with validated arguments, explicit provenance and no silent fallback on Tool errors. Explicit metric requests retain their existing path.

- Context management for schemas, relations, descriptions and business rules, with DDL import.
- SQL draft generation with OpenAI or Gemini, static validation, and ambiguous/unanswerable responses.
- Optional metric contracts for server-compiled SQL.
- Reviewed SQL Tools with input validation, version-conflict checks, Context revalidation and
  deterministic invocation.
- JSON file storage for Contexts and Tools, plus bounded Generation history in memory.
- Docker deployment, an optional management UI, and regression evaluation suites.
- Apache-2.0 license.

### API changes

- Generate automatically selects saved Tools without a mode option. Saved Tool success returns
  `source: "plan"`, `execution: "independent"` and `operations`, including one-call plans.
  Plans may include generated/metric steps. Whole-question generation also returns an operations
  array containing one step. Administrative generation detail retains its diagnostic fields.
- Remove legacy single-Tool response handling and duplicate text-only clarification/DDL warning
  fields. Use clarification_questions and warning_details. Unknown Generate request fields
  are rejected instead of silently ignored.

- Enforce a closed SQL function allowlist for generation, validation and Tool invocation.
  Context definitions add optional sql_extensions: ["postgis"] for supported spatial functions.
  **Compatibility:** unknown/schema-qualified functions and escape/Unicode string literals
  that previously passed validation are now rejected. Revalidate existing Tools after upgrading.
- Report stale and omit the old validation verdict when a Tool's checked Context version differs.


- Generate accepts optional `clarification_answers` and `expected_context_version`. Ambiguous
  responses add `clarification_questions` and resolved `reference_time`; text-only `clarifications` field is removed.

- Natural-language requests with saved Tools may use additional LLM calls. Direct Tool invocation remains LLM-free.

### Removed

- Removed the temporary thumbs-up/down feedback UI, its generation feedback endpoint and response field. Feedback was not persisted or used by generation.

### Fixes

- Clarify one unresolved plan task at a time and check follow-up capacity before returning
  questions. Keep the same count/text budgets for incoming answers and outgoing questions.
- Cancel and join concurrent generation workers on unexpected exceptions or request cancellation.

- Resolve metric date choices through structured planner intent instead of matching field mentions
  in clarification answers; validate membership and keep unresolved choices ambiguous.
- Preserve the continuation Context version after request failures so stale initial UI metadata
  cannot incorrectly disable retries.

- Record failed Tool selections in generation history with usage, debugging details and a generation ID in the error response, without falling back to SQL generation.

- Preserve unsaved Tool edits when background refreshes fail.
- Reset incompatible invocation inputs when a saved Tool schema changes, keeping displayed and submitted values consistent.
- Lock Context creation inputs while saving and retain them on failure.

- Provide exact quoted SQL identifiers in generation and repair prompts for mixed-case or reserved Context names.

- Render rejected SQL as plain text without loading Monaco; show explicit messages for missing generation logs or SQL.

- Ignore SQL comments and quoted contents when suggesting Tool inputs.
- Classify DDL warnings by stable codes in warning_details.
- Prevent navigation during Context saves and remove unused UI options and stale comments.

- Lock Tool editing during save, delete and contract rebuild requests; preserve input on failure and confirm unsaved navigation.
- Render invocation parameters from the returned operation, with a notice when the saved Tool has changed.
- Show the submitted Playground question and settings, and distinguish previous results after input changes.

- Merge DDL imports into the current unsaved editor contents; preserve sequential imports and descriptions.
- Preview table/column/relation changes, separate schema replacement, and retain unresolved foreign keys for subsequent imports.
- Keep DDL input across editor tabs and confirm navigation away from unsaved Context edits.

- Reject browser JSON numbers that would lose precision, including API responses and metric edits.
- Tie DDL previews to their source Context version and prevent stale preview application.
- Remove SQL and private values from SQLGlot diagnostic logs.
- Bound SQL/DDL complexity and report recursion failures as validation errors.
- Include prompt resources in Python wheels; verify all generation prompts from the built wheel.

### Operating limits

- No database connection or SQL execution. Static validation does not guarantee execution
  safety or business correctness; the application controls execution and permissions.
- One API process per local data directory. Generation history is lost on restart.
- Real-provider evaluations include known value-translation failures. See the
  [evaluation summary](evals/README.md#file-storage-acceptance-2026-10-12-kst).

See [deployment and recovery](docs/DEPLOYMENT.md) for backups and migration from development
versions that used PostgreSQL metadata storage.
