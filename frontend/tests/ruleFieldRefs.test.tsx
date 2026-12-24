// @vitest-environment jsdom
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, test } from "vitest";
import { type DraftDefinition, draftErrors, setFieldType } from "@/pages/context/draft";
import { RulesEditor } from "@/pages/context/RulesEditor";

afterEach(cleanup);

function definitionWith(field: string, value: string | number): DraftDefinition {
  return {
    resources: [
      {
        name: "orders",
        fields: [
          { name: "id", type: "bigint" },
          { name: "state", type: "text", allowed_values: ["PAID", "CANCELLED"] },
          { name: "amount", type: "integer" },
        ],
      },
    ],
    relations: [],
    rules: [{ id: "r1", text: "rule", condition: { field, op: "=", value } }],
  };
}

test("a constant whose field ref differs only in case selects that field", () => {
  render(<RulesEditor definition={definitionWith("Orders.State", "PAID")} onChange={() => {}} />);
  const field = screen.getByLabelText("Constant field") as HTMLSelectElement;
  expect(field.selectedOptions[0].value).toBe("orders.state");
  // The field's allowed values apply too.
  const value = screen.getByLabelText("Constant value") as HTMLSelectElement;
  expect(value.selectedOptions[0].textContent).toBe("PAID");
});

test("a constant on a field missing from the schema shows its own ref", () => {
  render(<RulesEditor definition={definitionWith("orders.gone", "x")} onChange={() => {}} />);
  const field = screen.getByLabelText("Constant field") as HTMLSelectElement;
  expect(field.selectedOptions[0].value).toBe("orders.gone");
  expect(field.selectedOptions[0].textContent).toContain("orders.gone");
});

test("a constant that does not fit its field says why next to it", () => {
  render(<RulesEditor definition={definitionWith("orders.amount", "abc")} onChange={() => {}} />);
  expect(screen.getByRole("alert").textContent).toBe("Enter a finite decimal number.");
});

test("value checks resolve the rule's field case-insensitively", () => {
  expect(draftErrors(definitionWith("ORDERS.AMOUNT", "abc"))).toEqual([
    "Rule r1: Enter a finite decimal number.",
  ]);
});

test("changing a field's type re-types constants that reference it in another case", () => {
  const next = setFieldType(definitionWith("Orders.Amount", 5), 0, 2, "text");
  expect(next.rules[0].condition?.value).toBe("5");
});
