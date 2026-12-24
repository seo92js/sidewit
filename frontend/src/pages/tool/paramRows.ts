import type { InputItems, InputProperty, InputSchema, ParamType, ScalarValue } from "@/api/types";
import { isArrayInput, itemSpec, itemType, orderedInputs } from "./inputSchema";

/** Input rows as the Tool editor edits them, converted to and from `input_schema`. */

export const PARAM_TYPES: ParamType[] = [
  "string",
  "integer",
  "number",
  "boolean",
  "date",
  "date-time",
];

export interface ParamRow {
  name: string;
  /** Scalar type of the input, or of each element when `list` is set. */
  type: ParamType;
  description: string;
  /** Allowed values (`takesEnum`), kept exactly as saved until edited. */
  enum: string[];
  required: boolean;
  /** Binds an array; the SQL compares it with `= ANY(:name)`. */
  list: boolean;
  /** Optional inputs only: one value, or the elements of a list default. */
  defaults: ScalarValue[];
  /** Array bounds set through the API; kept unchanged by the editor. */
  bounds: { minItems?: number; maxItems?: number };
}

/** Dates are strings in the schema, so they take allowed values as well. */
export function takesEnum(type: ParamType): boolean {
  return type === "string" || type === "date" || type === "date-time";
}

export function newRow(name: string): ParamRow {
  return {
    name,
    type: "string",
    description: "",
    enum: [],
    required: true,
    list: false,
    defaults: [],
    bounds: {},
  };
}

/** `input_N` for a new row, skipping names already in use. */
export function unusedInputName(rows: ParamRow[]): string {
  const names = new Set(rows.map((r) => r.name));
  let n = rows.length + 1;
  while (names.has(`input_${n}`)) n++;
  return `input_${n}`;
}

/** Names used by more than one row; `input_schema` would keep only the last of them. */
export function duplicateNames(rows: ParamRow[]): string[] {
  const seen = new Set<string>();
  const repeated = new Set<string>();
  for (const { name } of rows) if (name) (seen.has(name) ? repeated : seen).add(name);
  return [...repeated];
}

/** The schema as the server stores it: optional inputs have no order (JSONB keys). */
export function canonicalSchema(schema: InputSchema): InputSchema {
  return schemaFromRows(rowsFromSchema(schema));
}

export function rowsFromSchema(schema: InputSchema): ParamRow[] {
  return orderedInputs(schema).map((name) => {
    const prop = schema.properties[name];
    const array = isArrayInput(prop) ? prop : null;
    const scalarDefault = array ? undefined : (prop.default as ScalarValue | undefined);
    return {
      name,
      type: itemType(prop),
      description: prop.description ?? "",
      enum: itemSpec(prop).enum ?? [],
      required: schema.required.includes(name),
      list: array !== null,
      defaults: array ? (array.default ?? []) : scalarDefault === undefined ? [] : [scalarDefault],
      bounds: array ? { minItems: array.minItems, maxItems: array.maxItems } : {},
    };
  });
}

export function schemaFromRows(rows: ParamRow[]): InputSchema {
  const properties: Record<string, InputProperty> = {};
  for (const row of rows) {
    const items: InputItems =
      row.type === "date" || row.type === "date-time"
        ? { type: "string", format: row.type }
        : { type: row.type };
    if (takesEnum(row.type) && row.enum.length) items.enum = row.enum;
    const prop: InputProperty = row.list
      ? {
          type: "array",
          items,
          ...(row.bounds.minItems !== undefined && { minItems: row.bounds.minItems }),
          ...(row.bounds.maxItems !== undefined && { maxItems: row.bounds.maxItems }),
        }
      : { ...items };
    if (row.description.trim()) prop.description = row.description.trim();
    // A scalar default with extra values is sent as a list so the server reports it.
    if (!row.required && row.defaults.length)
      prop.default = (
        row.list || row.defaults.length > 1 ? row.defaults : row.defaults[0]
      ) as never;
    properties[row.name] = prop;
  }
  return {
    type: "object",
    properties,
    required: rows.filter((r) => r.required).map((r) => r.name),
    additionalProperties: false,
  };
}
