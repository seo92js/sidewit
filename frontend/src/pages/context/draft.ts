import type {
  ContextDefinition,
  ContextField,
  ParamType,
  Resource,
  ScalarValue,
} from "@/api/types";
import {
  fieldInputType,
  parseScalarExact,
  parseScalarInput,
  scalarValueError,
} from "@/lib/scalars";

export type AliasRow = [wording: string, value: string];
export type DraftField = Omit<ContextField, "value_aliases"> & { value_aliases?: AliasRow[] };
export type DraftResource = Omit<Resource, "fields"> & { fields: DraftField[] };

/**
 * A Context definition as it is edited. The draft holds everything the user typed, so aliases
 * are rows here: the saved map cannot hold a wording twice, not even while it is being typed.
 */
export type DraftDefinition = Omit<ContextDefinition, "resources"> & {
  resources: DraftResource[];
};

export function toDraft(definition: ContextDefinition): DraftDefinition {
  const field = ({ value_aliases, ...rest }: ContextField): DraftField =>
    value_aliases ? { ...rest, value_aliases: Object.entries(value_aliases) } : rest;
  return {
    ...definition,
    resources: definition.resources.map((r) => ({ ...r, fields: r.fields.map(field) })),
  };
}

export function fromDraft(definition: DraftDefinition): ContextDefinition {
  const field = ({ value_aliases, ...rest }: DraftField): ContextField =>
    value_aliases ? { ...rest, value_aliases: Object.fromEntries(value_aliases) } : rest;
  return {
    ...definition,
    resources: definition.resources.map((r) => ({ ...r, fields: r.fields.map(field) })),
  };
}

/** How the server matches aliases (`value_key`): Unicode width, case and whitespace runs
 * are ignored, so `X ` repeats `x`. */
function aliasKey(wording: string): string {
  return wording.normalize("NFKC").replace(/\s+/g, " ").trim().toLowerCase();
}

/** For each row, whether an earlier one has the same wording. */
export function repeatedAliases(rows: readonly AliasRow[]): boolean[] {
  const keys = rows.map(([wording]) => aliasKey(wording));
  return keys.map((key, index) => key !== "" && keys.indexOf(key) < index);
}

/**
 * The field a `resource.field` ref names, matched case-insensitively like the server
 * (ContextDefinition.find_field). `ref` is the stored spelling.
 */
export function findField(
  definition: DraftDefinition,
  ref: string,
): { ref: string; field: DraftField } | null {
  const dot = ref.indexOf(".");
  const resourceName = (dot < 0 ? ref : ref.slice(0, dot)).toLowerCase();
  const fieldName = (dot < 0 ? "" : ref.slice(dot + 1)).toLowerCase();
  const resource = definition.resources.find((r) => r.name.toLowerCase() === resourceName);
  const field = resource?.fields.find((f) => f.name.toLowerCase() === fieldName);
  return resource && field ? { ref: `${resource.name}.${field.name}`, field } : null;
}

/** Converts a value to `type` when that is lossless ("1" → 1, 1 → "1"); otherwise keeps it. */
function coerceScalar(value: ScalarValue, type: ParamType): ScalarValue {
  const coerced = parseScalarExact(String(value), type);
  return scalarValueError(coerced, type) ? value : coerced;
}

/**
 * Changes a field's type and re-types its allowed values and rule constants where lossless,
 * so values entered for the old type do not block Save.
 */
export function setFieldType(
  definition: DraftDefinition,
  resourceIndex: number,
  fieldIndex: number,
  fieldType: string,
): DraftDefinition {
  const resource = definition.resources[resourceIndex];
  const field = resource.fields[fieldIndex];
  const type = fieldInputType(fieldType);
  const retyped: DraftField = { ...field, type: fieldType };
  const fields = resource.fields.map((f, i) => (i === fieldIndex ? retyped : f));
  const next = {
    ...definition,
    resources: definition.resources.map((r, i) => (i === resourceIndex ? { ...r, fields } : r)),
  };
  if (type === null || type === fieldInputType(field.type)) return next;
  if (field.allowed_values)
    retyped.allowed_values = field.allowed_values.map((v) => coerceScalar(v, type));
  next.rules = definition.rules.map((rule) => {
    const { condition } = rule;
    if (!condition || condition.value === null) return rule;
    if (findField(definition, condition.field)?.field !== field) return rule;
    return { ...rule, condition: { ...condition, value: coerceScalar(condition.value, type) } };
  });
  return next;
}

/** Why a value does not fit its field, also for text that did not convert while typing. A
 * type the browser does not know is left to the server, and any field can be null. */
export function fieldValueError(value: ScalarValue | null, fieldType: string): string | null {
  const type = fieldInputType(fieldType);
  if (type === null || value === null) return null;
  const parsed = typeof value === "string" ? parseScalarInput(value, type) : null;
  return parsed?.error ?? scalarValueError(value, type);
}

/** What must be corrected before saving, also in values loaded from JSON. */
export function draftErrors(definition: DraftDefinition): string[] {
  const errors: string[] = [];
  for (const resource of definition.resources) {
    for (const field of resource.fields) {
      const ref = `${resource.name}.${field.name}`;
      for (const value of field.allowed_values ?? []) {
        const error = fieldValueError(value, field.type);
        if (error) errors.push(`${ref}: ${error}`);
      }
      const rows = field.value_aliases ?? [];
      const repeated = rows[repeatedAliases(rows).indexOf(true)];
      if (repeated)
        errors.push(
          `Alias "${repeated[0]}" on ${ref} is listed twice; remove or change the repeated row.`,
        );
    }
  }
  for (const rule of definition.rules) {
    const field = rule.condition && findField(definition, rule.condition.field)?.field;
    const error = field && fieldValueError(rule.condition!.value, field.type);
    if (error) errors.push(`Rule ${rule.id}: ${error}`);
  }
  return [...new Set(errors)];
}
