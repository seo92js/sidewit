# Evaluation suites

Golden suites for Generate regressions. Each directory holds a `context.json` (the Context to
create or update), `cases.yaml` (questions, expected status and deterministic AST
expectations) and optionally `tools.yaml` (the saved Tools the Context must hold; see
[suites with saved Tools](#suites-with-saved-tools)). Default scoring never compares SQL strings, executes SQL or asks an LLM to judge.
The optional execution-result suite compares rows in a disposable PostgreSQL instance.

| Suite | Role | Generate path |
|---|---|---|
| [`commerce`](commerce/cases.yaml) | **Development set.** The SQL prompt was iterated against its failures, and the prompt's illustrations cover the same kinds of decisions. A high score here shows the prompt works on what it was tuned for, not that it generalizes. | model-written SQL |
| [`library`](library/cases.yaml) | **Separate-schema regression set.** Different schema, values and periods, including joins, business-rule constants, date selection and unavailable data. | model-written SQL |
| [`metric-library`](metric-library/cases.yaml) | **Separate-schema regression set**, metrics only: the library questions answered through registered metric contracts. | metrics only (`allow_generated_sql: false`) |
| [`hybrid-library`](hybrid-library/cases.yaml) | **Separate-schema regression set** for hybrid routing: questions a metric answers (`source: metric`), questions none does (`source: generated_sql`), and near misses — a metric plus an extra condition — where the generated SQL must still apply the metric's fixed filters. | hybrid (`allow_generated_sql: true`) |
| [`execution-workshops`](execution-workshops/cases.yaml) | **Execution-result baseline.** 24 new questions over synthetic workshops, bookings and check-ins. Reference SQL supplies expected rows, including duplicate-sensitive and ordered cases. | model-written SQL |
| [`tool-workshops`](tool-workshops/cases.yaml) | **Saved Tool selection set.** 16 cases over the execution-workshops data with five saved Tools ([`tools.yaml`](tool-workshops/tools.yaml)) covering required, optional, defaulted, array and period inputs: single and repeated Tool calls, mixed plans, near misses that need new SQL, ambiguity and unavailable data. Reference SQL supplies expected rows. | saved Tools + generated SQL |

Report all suite results and their exposure history when describing quality. These suites
were initially held out from prompt tuning, but cases have since appeared in reviews and
regressions. They are not a fresh independent benchmark. Every `ok` case may carry an authored
`reference` answer; backend tests check that each reference satisfies its own expectations in
every structural suite, which proves those cases are satisfiable. Structural scoring ignores
references; execution scoring uses their result rows as the oracle.

Suites fail to load, before any request, when an expectation uses an unknown key (every
object rejects extra keys, including steps, constraints, aggregates and references) or names a
resource, `resource.field` or saved Tool input that the suite does not define. Field names
match case-insensitively; an aggregate's `field` may also be `*`.

## Coverage

- `commerce`: development cases used during prompt tuning.
- `library`: 9 cases covering value preservation, joins, fixed rules, date-field selection,
  ambiguity and unavailable data. Bookkeeping timestamps must not introduce false ambiguity.
- `metric-library`: 14 cases using registered contracts, including nullable-ID counting,
  non-null counts, grouping, calendar periods and two periods metrics do not support. Model
  selection and input extraction remain probabilistic.
- `hybrid-library`: 12 cases covering 4 metric routes, 6 generated-SQL routes (including
  4 near misses), one ambiguous question and one unanswerable question.

Four suites cover [server-computed calendar periods](../docs/METRIC_CONTRACTS.md#period-selection)
on each route: commerce (this month, last quarter, this year, today), metric-library (last
quarter), hybrid-library (this year) and tool-workshops (this month). Each also asks for the
month before last, which no period kind covers: answering with last month's dates fails.
metric-library and tool-workshops also ask for this year up to now; in tool-workshops the
whole year would count workshops that have not started. metric-library and hybrid-library also
ask for the last fiscal year, which a rule in their Contexts runs from April through March:
answering with last calendar year's dates fails.
These 15 cases were added on 2026-12-23; see [their first run](#calendar-periods-2026-12-23-kst).
Earlier results below predate them and the current prompts.

Use the separate-schema suites to detect regressions rather than repeatedly tuning prompts
to their expected answers. Compiler guarantees and limits are described in
[metric contracts](../docs/METRIC_CONTRACTS.md).

## Run

The provider and model are the API server's configuration (`SIDEWIT_LLM_*`). From the
repository root, with the stack running:

```bash
mkdir -p eval-results
docker compose run --rm -T --no-deps -v "$PWD/evals:/evals:ro" -v "$PWD/eval-results:/results" \
  api sidewit-eval run /evals/library --api-url http://api:8000 --out /results/library.json
```

Exit code: 0 all passed, 1 some case failed, 2 setup error. An API without a configured
provider (`503 llm_not_configured`) is a setup error, not a failure of every case. `--out`
and `--markdown` paths are checked before the first request; if a report still cannot be
written after the run, the summary is printed, the JSON report follows on standard output
when `--out` failed, and the exit code is 2. The default run executes no SQL.
Run results are not committed to the repository.

`--repeat N` runs every case N times and reports pass rates (`PASS 5/5`, `FLAKY 3/5`,
`FAIL 0/5`, with counted failure reasons); `--markdown PATH` writes the same results as a
table. Provider answers vary between calls, so measure prompt or model changes with 3-5 runs.
`bash scripts/run-eval.sh --suite <name> [--repeat N] [case_id ...]` does all of this in
disposable containers (row checks for execution-workshops and tool-workshops), and the
manual **Real-provider evaluation** GitHub Actions workflow runs it with repository secrets
(see [contributing](../CONTRIBUTING.md#real-provider-evaluation)).

## Execution-result baseline

Configure a real provider in `.env`, then run from the repository root:

```bash
bash scripts/run-execution-eval.sh
# Or one case while developing:
bash scripts/run-execution-eval.sh seoul_member_count
# The saved Tool suite over the same data:
bash scripts/run-execution-eval.sh --suite tool-workshops
```

The script creates a separate Compose project with a disposable Sidewit API and PostgreSQL
database. It does not mount `./data` or publish a database port. PostgreSQL receives only
[synthetic fixture data](execution-workshops/init.sql); Sidewit receives the Context and questions,
not the reference SQL. A non-superuser role with `SELECT` grants executes both reference and
generated SQL in read-only transactions with a five-second statement timeout, a 1,000-row
limit, once with the suite Context's timezone (`Asia/Seoul`) and once with UTC as the session
`TimeZone`; generated rows must match under both, so SQL that relies on the session TimeZone
fails. Fixture rows near midnight in Seoul make a month bounded in UTC, or with an inclusive
end, return other rows. Containers and the temporary database are removed when the command exits.

The timestamped report under `eval-results/execution-workshops-*.json` includes status, structural checks,
execution row counts and match/failure, request latency and provider-reported token counts.
It does not contain result rows, database credentials or a dollar-cost estimate. A case
passes only when both structural expectations and result rows match. A missing or failing
reference query is a setup error; an invalid generated query is a case failure.

Row comparison is deliberately strict, so a failure may be a harmless difference; read it
before counting it as a wrong answer:

- Rows are compared as a multiset (duplicates count), in order only when the reference sets
  `ordered: true`.
- Columns are compared **by position**, and the column count must match. Column names are
  ignored, but a different column order or an extra column (say an ID next to the requested
  title) fails. Write the reference with the columns the question asks for, in the most
  natural order.
- Values must be equal. Numbers compare by value whatever their SQL type (`2`, `2.0` and
  `2.00` match); booleans never match numbers; strings compare exactly (`'007'` is not `'7'`);
  timestamps compare as instants.
- Averages and other computed decimals are compared exactly by default, so
  `ROUND(AVG(price), 2)` or a `double precision` average does not match `AVG(price)`. A
  reference can opt in with `decimal_places: N` (0-12): every number on both sides is then
  rounded half away from zero, like PostgreSQL's `round`, to N places before comparing.
  `ROUND(AVG(price), 1)` still fails at `decimal_places: 2`. Use it only where that rounding
  is an acceptable answer; it applies to every numeric column of that reference.

Statements are bound like Sidewit binds them: only a `:name` placeholder token for a declared
parameter is a bind parameter, so `:word` inside string literals, dollar quotes or comments
stays text.

These published, authored cases are a reproducible baseline, **not an independent accuracy
benchmark**. One small dataset can let semantically different SQL return the same rows; review
failures and add discriminating data before drawing broader conclusions. This optional evaluator
connects to PostgreSQL only during development; the Sidewit API does not execute SQL.
The first suite has no saved Tools, so it measures generated SQL rather than Tool selection or
mixed plans.

### First real-provider run (2026-11-03 KST)

OpenAI `gpt-6-luna` passed **23/24** new execution cases. All 24 returned structurally valid
SQL; one produced the wrong result. For `intro_paid_booking_count`, the model bound the title
`AI 입문 워크숍` although the stored workshop title is `AI 입문`. The query therefore counted no
matching bookings. This is a semantic value-extraction failure, not a database or evaluator
error. The run reported 57,742 input and 6,030 output tokens; summed Generate request latency
was 94.4 seconds. Results can vary across model calls. The local JSON report is ignored by Git.

### Structural suites and repeats (2026-12-14 KST)

First runs with `scripts/run-eval.sh`, one run per suite on the prompts of that date
(`generate_v11`, `hybrid_v6`, `metric_plan_v3`):

| Provider / model | commerce | library | metric-library | hybrid-library |
|---|---:|---:|---:|---:|
| OpenAI / `gpt-6-luna` | 18/18 | 8/9 | 9/10 | 9/9 |
| Gemini / `gemini-3.1-flash-lite` | 15/18 | 7/9 | 10/10 | 9/9 |

Repeating the failures shows which were noise:

- Gemini commerce `revenue_by_region`, `total_revenue` and `order_count_excludes_cancelled`
  (rule constants bound as parameters) passed **3/3** each on repeat; OpenAI library
  `rentals_over_fee` (missing the `VOID` exclusion) passed **3/3**. Intermittent.
- The `京都` value translation persists with OpenAI: hybrid-library
  `metric_route_regional_fees` passed **3/5** (twice bound as a translation, not `京都`), and
  metric-library `kyoto_fees_join` failed the same way. Gemini passed it **5/5**. These
  fixture Contexts declare no `known_values` or `value_aliases` for the zone field.
- Gemini library `members_in_sapporo` and `parcels_explicit_registered_at` failed the
  `COUNT(*)` expectation once; not repeated yet.

Single runs both hide and invent failures: compare prompt or model changes with `--repeat`.

### Release check — 0.1.0 (2026-12-14 KST)

Both providers, on the release commit, with execution row checks:

| Provider / model | tool-workshops | execution-workshops |
|---|---:|---:|
| OpenAI / `gpt-6-luna` | 13/13 | 24/24 |
| Gemini / `gemini-3.1-flash-lite` | 13/13 (45,345 / 1,525 tokens) | 24/24 (62,388 / 3,929 tokens) |

The ecommerce quickstart (DDL → Context → Generate → Tool draft → save → invoke) completed
with both providers, binding `서울` and the server-computed 30-day period. tool-workshops
covers saved Tools, a mixed plan, `ambiguous` and `unanswerable`. Not re-run for this
release: commerce, library, metric-library and hybrid-library (last full runs in October and
November above), browser click-through, and OpenAI-compatible servers other than the official
API. One run per suite; these are exposed regression cases, not an accuracy benchmark.
Row checks in this and earlier runs used a UTC oracle session and the fixture before its
midnight-boundary rows, so a few wrong answers could pass; re-run before comparing.

### Known values (2026-12-14 KST)

The workshops Context now lists the eight workshop titles as `workshops.title` `known_values`
(no alias). On `main` without them, `intro_paid_booking_count` (`AI 입문 워크숍의 PAID 예약
건수는?`) failed **5/5**: the model bound `AI 입문 워크숍` instead of the stored `AI 입문`.
With the titles listed it passed **5/5**, and a full execution-workshops run passed **24/24**
with row checks (70,708 input and 5,823 output tokens). One model on exposed cases; the
titles were added because the Context author would know them, not tuned per question.

### Calendar periods (2026-12-23 KST)

OpenAI `gpt-6-luna`, one run per suite with `generate_v12`, `hybrid_v7`, `metric_plan_v4` and
`tool_plan_v6` (252,005 input and 17,521 output tokens):

| commerce | library | metric-library | hybrid-library | tool-workshops (row checks) |
|---:|---:|---:|---:|---:|
| 23/23 | 9/9 | 14/14 | 12/12 | 15/16 |

All 15 calendar-period cases passed. The failure, `mixed_tool_and_generated`, has no period:
the generated step joined a `VALUES` list of the categories instead of grouping by
`workshops.category`. Its rows equal the reference's, and the case passed **5/5** on repeat.

A report does not show who computed the dates, so nine questions were also run while recording
the model's raw answers:

- Writing SQL, the model named `current_month`, `previous_quarter`, `current_year`,
  `current_day` and `year_to_date` and left both values to the server. For the month before
  last, which has no kind, it wrote the right dates itself.
- Asked for this month, this quarter and this year so far, it called one saved Tool three
  times. In October the first two have the same dates; both steps are returned.
- With a temporary rule that a closing month runs from the 26th through the 25th, `지난 정산월`
  got those dates, not `previous_month`; `9월 정산월` was answered by asking for the year.

Repeats the next day found a wrong refusal: metric-library's Context defines a fiscal year, and
`fees_year_to_date` ("올해 지금까지") was refused as a fiscal period in **3 of 11** runs. The
shared period wording now says that such a definition covers only the period it names. With it
the case passed **20/20**, `지난 회계연도` still never got calendar dates (metrics only 10/10,
hybrid 8/8), and one run of every suite passed (330,725 input and 21,911 output tokens):

| commerce | library | metric-library | hybrid-library | tool-workshops (row checks) | execution-workshops (row checks) |
|---:|---:|---:|---:|---:|---:|
| 23/23 | 9/9 | 14/14 | 12/12 | 16/16 | 24/24 |

A clean run is not a guarantee. Ten runs each, on the previous prompts (`generate_v11`,
`hybrid_v6`, `tool_plan_v5`) and on these (before that wording), show answers that vary on both:

| Case | Previous | These | What a failure is |
|---|---:|---:|---|
| `metric_route_regional_fees` | 8/10 | 9/10 | `京都` bound as `교토`: valid SQL, wrong rows |
| `near_miss_regional_fees_with_minimum` | 8/10 | 10/10 | the same |
| `rentals_over_fee` | 8/10 | 9/10 | `COUNT(id)` instead of `COUNT(*)` |
| `mixed_tool_and_generated` | 9/10 | 8/10 | the `VALUES` list above |

The first two are valid SQL, so nothing rejected them. Generate now reports such a value with a
`value_not_in_request` warning. Replayed offline over the 81 operations of one saved run of every
suite, it fired twice, on the only two that bound `교토`, and on no other. `known_values` or
`allowed_values` on the field tell the model the stored spelling.

One model on exposed cases. Not run with these prompts: Gemini.

## Suites with saved Tools

A suite may add `tools.yaml`. Before the cases run, the runner leaves the suite Context with
exactly those Tools (created, updated, enabled; other Tools of that Context deleted), so
selection always sees the same catalog. Without `tools.yaml` the Context's Tools are left alone.
Tool names are unique per server; a name owned by another Context is a setup error.

Step expectations can require provenance:

```yaml
expect:
  status: ok
  source: plan
  steps:
    - tool: member_count_by_city          # must reuse this saved Tool
      argument_sources: {city: provided}  # provided | default | omitted
      parameters: [{value: 서울}]
    - origin: generated_sql               # tool | generated_sql | metric
      group_by: [workshops.category]
references:                               # one per step, same order (execution only)
  - {statement: "SELECT COUNT(*) FROM members WHERE city = :city", parameters: {city: 서울}, parameter_types: {city: string}}
  - {statement: "SELECT category, COUNT(*) FROM workshops GROUP BY category"}
```

A saved Tool step's SQL is the Tool's own. `constraints` see the condition in an optional input's
null guard when the input was given, and none when it was omitted.
Array values match by elements in any order, and `null` matches an omitted optional input.
The report lists each step's provenance (`tool:<name>`, `generated_sql`, `metric`).

Run it with row checks against the same synthetic database:

```bash
bash scripts/run-execution-eval.sh --suite tool-workshops
```

### First real-provider run (2026-12-14 KST)

OpenAI `gpt-6-luna` with `tool_plan_v5` passed **11/13** with row checks: every saved Tool
case (required, repeated, optional omitted/provided, array, default override, previous-month
period), the mixed plan, ambiguity and unavailable data. 41,290 input and 1,458 output tokens.

Both failures were `422 invalid_tool_plan` on questions no saved Tool answers
(`near_miss_extra_condition`, `no_tool_fits`). The model chose `route: generate` but also
restated the whole question in `generated_tasks`, which the server rejects as an inconsistent
fallback. Re-running those two cases (five runs each) failed 3/5 and 2/5. Once a Context has
saved Tools, questions they do not cover can therefore fail intermittently with this model.

The server now ignores `generated_tasks` on the `generate` route and generates the original
question. After that fix the same two cases passed 5/5 each and a full run passed **13/13**
with row checks (46,830 input and 1,898 output tokens). This is one model on exposed cases,
not an accuracy benchmark.

## Evaluating operation plans

A successful saved Tool or mixed plan returns `source: plan` and `operations`. One-operation
plans use the usual SQL expectations. For multiple operations, define expectations per step:

```yaml
expect:
  status: ok
  source: plan
  steps:
    - resources: [customers]
      constraints:
        - {field: customers.region, op: "=", parameter_value: Seoul}
    - resources: [customers]
      constraints:
        - {field: customers.region, op: "=", parameter_value: Busan}
```

Do not mix `steps` with top-level SQL expectations. The evaluator requires the exact number
of operations and matches them one-to-one regardless of order. Each step is independently
validated using its Tool, generated-SQL or metric policy; failures identify the expected step and returned step ID. A suite's
saved Tools come from its `tools.yaml` (see [suites with saved Tools](#suites-with-saved-tools));
when the Context has no saved Tools, Generate uses the normal generation path.

## File-storage acceptance (2026-10-12 KST)

One run per suite against the file-storage candidate, using real provider calls through the
Docker web proxy. Both providers also passed the ecommerce DDL → Generate → Tool draft →
save → invoke flow, and saved Tools still invoked after restart and backup restoration.

| Provider / model | commerce | library | metric-library | hybrid-library |
|---|---:|---:|---:|---:|
| OpenAI / `gpt-6-luna` | 18/18 | 9/9 | 10/10 | 8/9 |
| Gemini / `gemini-3.1-flash-lite` | 18/18 | 8/9 | 10/10 | 9/9 |

Known failures: OpenAI's hybrid metric route changed the requested value `京都` to `교토`;
Gemini's generated SQL route changed it to `Kyoto`. Both results passed static validation,
but failed the authored value expectation. Review parameter values as well as SQL before
using a generated Operation. Compiling a metric contract does not prove the model selected
the intended parameter value.

These are exposed regression cases, not an independent accuracy benchmark. The repair check
used an injected invalid first response followed by a real provider repair response; it is a
mixed fixture/real-provider test. Browser click-through was not verified in this run.

## Saved Tool selection smoke check — 2026-10-13

Using `gemini-3.5-flash-lite` with `tool_selection_v1` and one synthetic
`count_stores_by_region` Tool (Store.id, Store.regionSido; allowed regions 서울/부산):

| Question | Observed result |
|---|---|
| 서울 매장 개수 | `source: tool`, saved SQL with region 서울; one model call |
| 부산 매장의 id 목록 | `source: generated_sql`, ID projection; two model calls |
| 지역별 매장 개수를 알려줘 | `source: generated_sql`, grouped count; two model calls |
| 그 지역 매장 개수 | `ambiguous`, asks for the region; one model call |

All four requests returned HTTP 200 with the expected route. This is a small synthetic smoke
check, not a routing accuracy benchmark. OpenAI Tool selection has not been tested with a real
provider. Selection correctness and argument meaning still require application review.

### Stateless clarification smoke check (2026-10-13)

A real `gemini-3.5-flash-lite` check used a temporary synthetic Store Context with region values
`서울`/`부산`, two timestamp fields (`opened_at`, `closed_at`) and a saved region-count Tool.
No application database was connected and no SQL was executed.

- `그 지역 매장 개수` returned Korean clarification choices `서울` and `부산`.
  Answering `서울` reused the saved Tool with that exact bound argument.
- `지난달 매장 개수` asked which date to use. Answering `Store.opened_at 기준, 지역 조건 없이 전체 매장`
  produced new SQL using `opened_at` and the range September 1 inclusive to October 1 exclusive
  in Asia/Seoul, with an October 13 reference time.
- Generation history was cleared between each question and answer. Both continuations still
  succeeded using the original request, answers, reference time and expected Context version.

This is a small smoke check, not a routing-accuracy benchmark. Regression tests additionally
cover accumulated answers, metric date choices, request-literal validation, stale Contexts,
input limits and Playground failure/retry behavior. Real OpenAI continuation calls were not run.

The follow-up Metric date-choice review also used real `gemini-3.5-flash-lite` calls with a
synthetic order-count metric, `paid_at` as its default, and descriptions for `paid_at` and
`ordered_at`. In both metric-only and hybrid modes, `주문 생성일 기준` and
`orders.paid_at은 사용하지 마세요` selected `orders.ordered_at` (four successful requests).
The compiler now validates structured date intent instead of extracting names from answer text.
These observations do not guarantee semantic accuracy for arbitrary phrasing or other models.

## Small-model prompt and server-period check — 2026-11-19

`gemini-3.5-flash-lite` asked needless clarification questions where descriptions or the data
already settled the answer, and miscomputed calendar ranges. Five repeats per case, before
(`generate_v10`/`hybrid_v5`) and after (`generate_v11`/`hybrid_v6`, server-computed periods):

| Case | Before | After |
|---|---:|---:|
| library `fees_last_14_days` | 1/5 | 5/5 |
| hybrid `near_miss_regional_fees_with_minimum` | 4/5 | 5/5 |
| hybrid `near_miss_average_settled_fee` | 0/5 | 5/5 |
| commerce `order_count_last_week_uses_ordered_at` | 3/5 | 5/5 |
| hybrid `sql_route_rental_count_by_zone` | 4/5 | 3/5 |

The last-week case had chosen the right date but the wrong week; the server now computes
relative periods. A full run with the final prompts passed commerce 18/18, library 9/9,
metric-library 10/10 and hybrid-library 8/9 (`sql_route_rental_count_by_zone`, which also
fluctuates with the old prompts). Every case expecting `ambiguous` or `unanswerable` passed.

Prompt wording moved lite results sharply, so each change was measured:

- An example presenting the SQL route as "metric plus extra conditions" made
  `sql_route_rental_count_by_zone` fail 10/10; it was dropped.
- An instruction to ask about undescribed dates, scoped to its resource, still made
  `shipment_carriers_with_amount` (no date involved) ask 5/5. The Context now lists those
  dates as a fact; when to ask stays in the system prompt. The join passed 5/5 and the
  date-ambiguity cases still asked 5/5.
- Lite wrote `date_field: "settled_at"` for `rentals.settled_at` even after repair. An
  unqualified name now resolves when exactly one of the metric's time fields has it.

`gemini-3.5-flash` passed the first three cases 13/13 with the old prompts.
