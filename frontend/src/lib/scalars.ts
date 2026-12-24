import type { ParamType, ScalarValue } from "@/api/types";

/** PostgreSQL's names for the types whose kind of value the server knows (`scalar_type`). The
 * tests of both sides read one list of spellings, backend/tests/data/field_types.json. */
const TYPE_NAMES: Record<ParamType, string> = {
  integer:
    "smallint|int2|integer|int|int4|bigint|int8|" +
    "smallserial|serial2|serial|serial4|bigserial|serial8",
  number: "numeric|decimal|dec|real|float|float4|float8|double precision",
  boolean: "boolean|bool",
  string: "text|varchar|character varying|char|character|nchar|bpchar|uuid",
  date: "date",
  "date-time": "timestamp|timestamp without time zone|timestamptz|timestamp with time zone",
};
const KINDS = new Map(
  Object.entries(TYPE_NAMES).flatMap(([kind, names]) =>
    names.split("|").map((name) => [name, kind as ParamType]),
  ),
);

/** The kind of value a field of this type holds. Null for any other type (an array, json, a
 * user-defined type): only the server can judge its values. */
export function fieldInputType(fieldType: string): ParamType | null {
  const name = fieldType
    .toLowerCase()
    .replace(/\([^()]*\)/g, " ")
    .replace(/\s+/g, " ")
    .trim();
  return KINDS.get(name) ?? null;
}

export function scalarValueError(value: ScalarValue, type: ParamType): string | null {
  if (type === "integer" || type === "number") {
    if (typeof value !== "number" || !Number.isFinite(value))
      return "Enter a finite decimal number.";
    if (type === "integer" && !Number.isInteger(value)) return "Enter a whole number.";
    if (Number.isInteger(value) && !Number.isSafeInteger(value))
      return "This integer exceeds the browser's exact range (±9007199254740991). Use the API with an exact integer.";
  } else if (type === "boolean") {
    if (typeof value !== "boolean") return "Enter true or false.";
  } else if (typeof value !== "string") return "Enter a text value.";
  return null;
}

const DECIMAL = /^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$/;

/** Canonical form of a decimal literal, so "1.50", "15e-1" and "1.5" compare equal. */
function decimalKey(text: string): string {
  const match = /^([+-]?)(\d*)(?:\.(\d*))?(?:[eE]([+-]?\d+))?$/.exec(text);
  if (!match) return text;
  const [, sign, whole, fraction = "", exponent = "0"] = match;
  let digits = (whole + fraction).replace(/^0+/, "");
  let scale = Number(exponent) - fraction.length;
  if (!digits) return "0";
  const trailing = digits.length - digits.replace(/0+$/, "").length;
  digits = digits.slice(0, digits.length - trailing);
  scale += trailing;
  return `${sign === "-" ? "-" : ""}${digits}e${scale}`;
}

export function parseScalarInput(
  text: string,
  type: ParamType,
): { value: ScalarValue; error: string | null } {
  let value: ScalarValue = text;
  if (type === "integer" || type === "number") {
    if (DECIMAL.test(text.trim())) value = Number(text);
  } else if (type === "boolean") {
    value = text === "true" ? true : text === "false" ? false : text;
  }
  let error = scalarValueError(value, type);
  // Number() rounds silently ("1.0000000000000001" → 1); the value must equal the text.
  if (!error && typeof value === "number" && decimalKey(text.trim()) !== decimalKey(String(value)))
    error = "This number cannot be represented exactly; use fewer digits.";
  // Keep invalid text intact for correction. Never commit a rounded integer to editor state.
  return { value: error ? text : value, error };
}

/**
 * Parses `text` only if printing the result gives the same text back, so "0.", "1e5" or "001"
 * stay text. Used while the user is typing and for coercion that must never change a value.
 */
export function parseScalarExact(text: string, type: ParamType): ScalarValue {
  const { value, error } = parseScalarInput(text, type);
  return !error && String(value) === text ? value : text;
}
