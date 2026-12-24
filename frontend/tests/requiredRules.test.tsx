// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { useState } from "react";
import { afterEach, expect, test } from "vitest";
import type { Rule } from "@/api/types";
import { type DraftDefinition, draftErrors, setFieldType } from "@/pages/context/draft";
import { RulesEditor } from "@/pages/context/RulesEditor";

afterEach(cleanup);

function definitionWith(rule: Partial<Rule>): DraftDefinition {
  return {
    resources: [
      {
        name: "orders",
        fields: [
          { name: "status", type: "text", allowed_values: ["PAID", "CANCELLED"] },
          { name: "deleted_at", type: "timestamptz" },
        ],
      },
    ],
    relations: [],
    rules: [{ id: "r1", text: "rule", ...rule }],
  };
}

/** Renders the editor over its own state; returns the rule as it is now. */
function edit(rule: Partial<Rule>): () => Rule {
  let current = definitionWith(rule);
  function Editor() {
    const [definition, setDefinition] = useState(current);
    current = definition;
    return <RulesEditor definition={definition} onChange={setDefinition} />;
  }
  render(<Editor />);
  return () => current.rules[0];
}

const operator = () => screen.getByLabelText("Constant operator") as HTMLSelectElement;
const choose = (label: string, value: string) =>
  fireEvent.change(screen.getByLabelText(label), { target: { value } });

test("a soft delete is an IS NULL condition that is required", () => {
  const rule = edit({ condition: { field: "orders.deleted_at", op: ">", value: "2026-01-01" } });
  choose("Constant operator", "IS NULL");
  expect(rule().condition).toEqual({ field: "orders.deleted_at", op: "=", value: null });
  expect(screen.queryByLabelText("Constant value")).toBeNull();
  expect(screen.queryByRole("alert")).toBeNull();

  const required = screen.getByLabelText("Required wherever orders is read");
  expect(required.getAttribute("aria-checked")).toBe("false");
  fireEvent.click(required);
  expect(rule().always).toBe(true);
  fireEvent.click(required);
  expect(rule().always).toBe(false);
});

test("a saved null condition shows its test and takes a value again", () => {
  const rule = edit({ condition: { field: "orders.status", op: "!=", value: null } });
  expect(operator().value).toBe("IS NOT NULL");
  choose("Constant field", "orders.deleted_at");
  expect(rule().condition).toEqual({ field: "orders.deleted_at", op: "!=", value: null });
  choose("Constant field", "orders.status");
  choose("Constant operator", "!=");
  expect(rule().condition).toEqual({ field: "orders.status", op: "!=", value: "" });
  choose("Constant value", "1");
  expect(rule().condition?.value).toBe("CANCELLED");
});

test("removing the constant also removes the requirement", () => {
  const condition = { field: "orders.deleted_at", op: "=" as const, value: null };
  const rule = edit({ condition, always: true });
  fireEvent.click(screen.getByLabelText("Remove constant"));
  expect(rule()).toMatchObject({ condition: null, always: false });
});

test("null fits every type", () => {
  const condition = { field: "orders.deleted_at", op: "=" as const, value: null };
  const definition = definitionWith({ condition });
  expect(draftErrors(definition)).toEqual([]);
  expect(setFieldType(definition, 0, 1, "integer").rules[0].condition).toEqual(condition);
});
