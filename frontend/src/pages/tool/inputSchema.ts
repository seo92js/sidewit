import type {
  ArrayInputProperty,
  InputItems,
  InputProperty,
  InputSchema,
  InputType,
  ParamType,
} from "@/api/types";

/**
 * Contractual input order, as the server returns parameters: required inputs as listed, then
 * optional inputs by name. JSONB does not keep `properties` key order.
 */
export function orderedInputs(schema: InputSchema): string[] {
  const required = schema.required.filter((n) => n in schema.properties);
  const optional = Object.keys(schema.properties)
    .filter((n) => !schema.required.includes(n))
    .sort();
  return [...required, ...optional];
}

export function isArrayInput(prop: InputProperty): prop is ArrayInputProperty {
  return prop.type === "array";
}

/** The scalar contract of an input, or of each element of an array input. */
export function itemSpec(prop: InputProperty): InputItems {
  return isArrayInput(prop) ? prop.items : prop;
}

/** The scalar type of an input, or of each element of an array input. */
export function itemType(prop: InputProperty): ParamType {
  const items = itemSpec(prop);
  return items.type === "string" && items.format ? items.format : items.type;
}

export function paramType(prop: InputProperty): InputType {
  return isArrayInput(prop) ? `${itemType(prop)}[]` : itemType(prop);
}
