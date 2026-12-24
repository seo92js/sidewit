// Public API DTOs (SPEC §3, §5). Mirrors backend response/request models.

export type Dialect = "postgresql";
export type ParamType = "string" | "integer" | "number" | "boolean" | "date" | "date-time";
export type ScalarValue = string | number | boolean;
/** Saved Tool inputs may bind an array of one scalar type (SPEC §4.1). */
export type InputType = ParamType | `${ParamType}[]`;
/** Whether a Tool input was provided, took its default or was omitted (bound as null). */
export type ArgumentSource = "provided" | "default" | "omitted";

export interface Issue {
  code: string;
  message: string;
  ref: string | null;
}

export interface ContextField {
  name: string;
  type: string;
  description?: string | null;
  primary_key?: boolean;
  nullable?: boolean;
  /** Every value an enum-like field holds; generated SQL and Tool inputs must use one exactly. */
  allowed_values?: ScalarValue[];
  /** Values a text field is known to hold, spelled as stored; others may exist. */
  known_values?: string[];
  /** User wording → stored value; applied to values Generate binds. */
  value_aliases?: Record<string, string>;
}

export interface Resource {
  name: string;
  description?: string | null;
  fields: ContextField[];
}

export interface Relation {
  from: string;
  to: string;
}

/** A business constant as data, e.g. rentals.state = 'SETTLED'. `= null` is IS NULL and
 * `!= null` IS NOT NULL. */
export interface FixedCondition {
  field: string;
  op?: Comparison;
  value: ScalarValue | null;
}

export interface Rule {
  id: string;
  text: string;
  /** Server-enforced form of the rule's constant; generated SQL keeps it a literal. */
  condition?: FixedCondition | null;
  /** The condition is required of every SELECT that reads its resource. */
  always?: boolean;
}

export interface ContextDefinition {
  resources: Resource[];
  relations: Relation[];
  rules: Rule[];
  metrics?: MetricDefinition[];
  sql_extensions?: "postgis"[];
}

export type Comparison = "=" | "!=" | ">" | ">=" | "<" | "<=";
export interface MetricDefinition {
  id: string;
  description: string;
  resource: string;
  aggregate: {
    kind: "row_count" | "non_null_count" | "sum" | "avg" | "min" | "max";
    field?: string | null;
    distinct?: boolean;
  };
  joins?: Relation[];
  group_by?: string[];
  fixed_filters?: FixedCondition[];
  inputs?: {
    name: string;
    type: ParamType;
    field: string;
    op?: Comparison;
    description?: string | null;
  }[];
  time_fields?: string[];
  default_time_field?: string | null;
}
export interface MetricBinding {
  metric_id: string;
  time_field: string | null;
}

/**
 * Where an ok operation came from. metric: built by the server from a registered metric
 * contract. generated_sql: written by the model and structurally validated; review its meaning.
 */
export type OperationSource = "metric" | "generated_sql";

export interface Context {
  id: string;
  name: string;
  dialect: Dialect;
  timezone: string;
  /** Registered metrics are tried first; this allows model-written SQL when none fits. */
  allow_generated_sql: boolean;
  definition: ContextDefinition;
  version: number;
  created_at: string;
  updated_at: string;
}

export interface ContextCreate {
  name: string;
  dialect: Dialect;
  timezone?: string;
  allow_generated_sql?: boolean;
  definition?: ContextDefinition;
}

export interface ContextUpdate {
  name: string;
  dialect: Dialect;
  timezone: string;
  allow_generated_sql: boolean;
  definition: ContextDefinition;
  expected_version: number;
}

export interface Revalidation {
  checked: number;
  valid: string[];
  invalid: { id: string; name: string; errors: Issue[] }[];
}

export interface ContextUpdateResult {
  context: Context;
  revalidation: Revalidation;
}

export type ImportMode = "merge" | "replace";

export interface PendingForeignKey {
  table: string;
  column: string;
  ref_table: string;
  ref_column: string | null;
}

export interface ImportDdlRequest {
  ddl: string;
  mode: ImportMode;
  expected_version: number;
  base_definition: ContextDefinition;
  pending_foreign_keys: PendingForeignKey[];
}

export interface ImportDdlResult {
  context_version: number;
  definition: ContextDefinition;
  warning_details: Issue[];
  pending_foreign_keys?: PendingForeignKey[];
}

export interface ValidationResult {
  valid: boolean;
  errors: Issue[];
  warnings: Issue[];
  checks: string[];
}

export interface SqlOperation {
  type: "sql";
  dialect: Dialect;
  statement: string;
  parameters: Record<string, unknown>;
  parameter_types: Record<string, InputType>;
}

export interface ToolSuggestion {
  name: string;
  description: string;
}

export interface ClarificationQuestion {
  id: string;
  question: string;
  options: string[];
}

export interface ClarificationAnswer {
  id: string;
  question: string;
  answer: string;
}

export interface GenerateRequest {
  context_id: string;
  question: string;
  reference_time?: string;
  expected_context_version?: number;
  clarification_answers?: ClarificationAnswer[];
  metric_id?: string | null;
  date_field?: string | null;
  period?: {
    kind:
      | "rolling_days"
      | "current_day"
      | "previous_day"
      | "day_to_date"
      | "current_week"
      | "previous_week"
      | "week_to_date"
      | "current_month"
      | "previous_month"
      | "month_to_date"
      | "current_quarter"
      | "previous_quarter"
      | "quarter_to_date"
      | "current_year"
      | "previous_year"
      | "year_to_date";
    days?: number | null;
  } | null;
  /** Answer only with a registered metric for this request. */
  require_metric?: boolean;
}

interface PlannedOperationBase {
  id: string;
  operation: SqlOperation;
  validation: ValidationResult;
  metric_binding?: MetricBinding | null;
}

export type PlannedOperation = PlannedOperationBase &
  (
    | {
        source: "tool";
        selected_tool: { id: string; name: string; version: number };
        argument_sources?: Record<string, ArgumentSource>;
      }
    | { source: "generated_sql" | "metric"; task: string; tool_suggestion?: ToolSuggestion | null }
  );

export interface GenerateOk {
  status: "ok";
  source: OperationSource | "plan";
  execution: "independent";
  generation_id: string;
  context_version: number;
  operations: PlannedOperation[];
}

export type GenerateResponse =
  | GenerateOk
  | {
      status: "ambiguous";
      generation_id: string;
      context_version: number;
      reason: string;
      clarification_questions: ClarificationQuestion[];
      reference_time: string;
      continuation_request: GenerateRequest;
    }
  | {
      status: "unanswerable";
      generation_id: string;
      context_version: number;
      reason: string;
    };

export interface GenerationDetail {
  tool_selection?: Record<string, unknown> | null;
  /** Enabled Tool count and the Tools the planner saw (a shortlist for large catalogs). */
  tool_catalog?: { total: number; included: string[]; oversized?: string[] } | null;
  id: string;
  source: OperationSource | "plan" | null;
  operations?: PlannedOperation[] | null;
  context_id: string;
  context_version: number;
  question: string;
  status: "ok" | "ambiguous" | "unanswerable" | "failed";
  provider: string;
  model: string;
  prompt_version: string;
  attempts: number;
  latency_ms: number;
  created_at: string;
  reference_time: string;
  operation: SqlOperation | null;
  reason: string | null;
  clarification_questions: ClarificationQuestion[];
  clarification_answers?: ClarificationAnswer[];
  tool_suggestion: ToolSuggestion | null;
  validation: ValidationResult | null;
  input_tokens: number | null;
  output_tokens: number | null;
  metric_binding?: MetricBinding | null;
}

// Tool input contract (SPEC §4.1).
export interface InputItems {
  type: "string" | "integer" | "number" | "boolean";
  format?: "date" | "date-time";
  enum?: string[];
}

export interface ScalarInputProperty extends InputItems {
  description?: string;
  /** Optional inputs only: used when the argument is omitted. */
  default?: ScalarValue;
}

export interface ArrayInputProperty {
  type: "array";
  items: InputItems;
  minItems?: number;
  maxItems?: number;
  description?: string;
  default?: ScalarValue[];
}

export type InputProperty = ScalarInputProperty | ArrayInputProperty;

export interface InputSchema {
  type: "object";
  properties: Record<string, InputProperty>;
  required: string[];
  additionalProperties: false;
}

export interface ToolOperation {
  type: "sql";
  statement: string;
}

export type ToolStatus = "valid" | "invalid" | "stale";

export interface Tool {
  enabled: boolean;
  id: string;
  context_id: string;
  name: string;
  description: string;
  input_schema: InputSchema;
  operation: ToolOperation;
  version: number;
  context_version: number;
  status: ToolStatus;
  validation_errors: Issue[];
  validation: ValidationResult | null;
  source_generation_id: string | null;
  source_step_id?: string | null;
  metric_binding?: MetricBinding | null;
  created_at: string;
  updated_at: string;
}

export interface ToolCreate {
  enabled?: boolean;
  context_id: string;
  name: string;
  description: string;
  input_schema: InputSchema;
  operation: ToolOperation;
  source_generation_id?: string | null;
  source_step_id?: string | null;
  metric_binding?: MetricBinding | null;
}

export interface ToolUpdate {
  expected_version: number;
  name?: string;
  description: string;
  input_schema: InputSchema;
  operation: ToolOperation;
}

export interface ToolDraft {
  context_id: string;
  name: string | null;
  description: string;
  input_schema: InputSchema;
  operation: ToolOperation;
  example_arguments: Record<string, unknown>;
  source_generation_id: string;
  source_step_id?: string | null;
  metric_binding?: MetricBinding | null;
}

export interface InvokeResult {
  tool_id: string;
  validation: ValidationResult;
  tool: string;
  tool_version: number;
  context_version: number;
  operation: SqlOperation;
  argument_sources: Record<string, ArgumentSource>;
}

export interface ValidateRequest {
  context_id: string;
  operation: ToolOperation;
  input_schema?: InputSchema;
  metric_binding?: MetricBinding | null;
}

export interface Health {
  status: string;
  storage: string;
}

export interface ListResponse<T> {
  items: T[];
}

// Error envelope (SPEC §5).
export interface ApiErrorBody {
  error: string;
  message: string;
  details: Record<string, unknown>;
}
