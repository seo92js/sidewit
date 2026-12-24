// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { useState } from "react";
import { afterEach, describe, expect, test, vi } from "vitest";

import type { DraftDefinition, DraftField } from "@/pages/context/draft";
import { SchemaEditor } from "@/pages/context/SchemaEditor";

afterEach(cleanup);

function Harness({
  field,
  onChange,
}: {
  field: DraftField;
  onChange: (d: DraftDefinition) => void;
}) {
  const [definition, setDefinition] = useState<DraftDefinition>({
    resources: [{ name: "workshops", fields: [field] }],
    relations: [],
    rules: [],
  });
  return (
    <SchemaEditor
      definition={definition}
      onChange={(next) => {
        setDefinition(next);
        onChange(next);
      }}
    />
  );
}

function edit(field: DraftField) {
  const onChange = vi.fn();
  render(<Harness field={field} onChange={onChange} />);
  return (): DraftField => onChange.mock.lastCall![0].resources[0].fields[0];
}

describe("known values and aliases", () => {
  test("a text field gets known values and aliases", () => {
    const edited = edit({ name: "title", type: "text" });
    // The first "Add value" belongs to allowed values; the second to known values.
    fireEvent.click(screen.getAllByRole("button", { name: /Add value/ })[1]);
    fireEvent.change(screen.getByLabelText("Known value 1"), { target: { value: "AI 입문" } });
    fireEvent.click(screen.getByRole("button", { name: /Add alias/ }));
    fireEvent.change(screen.getByLabelText("Alias wording 1"), {
      target: { value: "AI 입문 워크숍" },
    });
    fireEvent.change(screen.getByLabelText("Alias stored value 1"), {
      target: { value: "AI 입문" },
    });
    expect(edited().known_values).toEqual(["AI 입문"]);
    expect(edited().value_aliases).toEqual([["AI 입문 워크숍", "AI 입문"]]);
  });

  test("an enum field offers aliases but not known values", () => {
    edit({ name: "state", type: "text", allowed_values: ["PAID", "CANCELLED"] });
    expect(screen.queryByLabelText("Known value 1")).toBeNull();
    expect(screen.getAllByRole("button", { name: /Add value/ })).toHaveLength(1);
    expect(screen.getByRole("button", { name: /Add alias/ })).toBeTruthy();
  });

  test("only one blank alias row at a time; removing keeps the others", () => {
    const edited = edit({
      name: "state",
      type: "text",
      value_aliases: [
        ["취소", "CANCELLED"],
        ["대기", "PENDING"],
      ],
    });
    fireEvent.click(screen.getByRole("button", { name: /Add alias/ }));
    expect(screen.getByRole("button", { name: /Add alias/ })).toHaveProperty("disabled", true);
    fireEvent.click(screen.getByLabelText("Remove alias 1"));
    expect(edited().value_aliases).toEqual([
      ["대기", "PENDING"],
      ["", ""],
    ]);
  });

  test("typing a wording that matches a saved alias never overwrites it", () => {
    const edited = edit({ name: "title", type: "text", value_aliases: [["AI", "AI 입문"]] });
    fireEvent.click(screen.getByRole("button", { name: /Add alias/ }));
    const second = screen.getByLabelText("Alias wording 2");
    fireEvent.change(second, { target: { value: "AI" } });
    expect(second.getAttribute("aria-invalid")).toBe("true");
    fireEvent.change(second, { target: { value: "AI 워크숍" } });
    expect(second.getAttribute("aria-invalid")).toBeNull();
    expect(edited().value_aliases).toEqual([
      ["AI", "AI 입문"],
      ["AI 워크숍", ""],
    ]);
  });

  test("rows without a wording do not repeat each other", () => {
    edit({
      name: "title",
      type: "text",
      value_aliases: [
        ["", "AI 입문"],
        ["", "AI 심화"],
      ],
    });
    // What they lack is a wording, which the server asks for.
    expect(screen.getByLabelText("Alias wording 2").getAttribute("aria-invalid")).toBeNull();
  });

  test.each(["integer", "numeric(8,2)", "boolean", "date", "timestamp with time zone"])(
    "a field of type %s hides known values and aliases",
    (type) => {
      edit({ name: "capacity", type });
      expect(screen.queryByRole("button", { name: /Add alias/ })).toBeNull();
    },
  );

  test("a type the browser does not know may hold text", () => {
    edit({ name: "mood", type: "mood" });
    expect(screen.getByRole("button", { name: /Add alias/ })).toBeTruthy();
  });
});
