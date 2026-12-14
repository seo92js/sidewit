// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { useState } from "react";
import { afterEach, describe, expect, test, vi } from "vitest";

import type { ContextDefinition } from "@/api/types";
import { AliasListInput } from "@/components/app/AliasListInput";
import { SchemaEditor } from "@/pages/context/SchemaEditor";

afterEach(cleanup);

function definitionWith(field: ContextDefinition["resources"][number]["fields"][number]) {
  return { resources: [{ name: "workshops", fields: [field] }], relations: [], rules: [] };
}

function Harness({
  initial,
  onChange,
}: {
  initial: ContextDefinition;
  onChange: (d: ContextDefinition) => void;
}) {
  const [definition, setDefinition] = useState(initial);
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

describe("known values and aliases", () => {
  test("a text field gets known values and aliases", () => {
    const onChange = vi.fn();
    render(
      <Harness
        initial={definitionWith({ name: "title", type: "text" }) as ContextDefinition}
        onChange={onChange}
      />,
    );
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
    const field = onChange.mock.lastCall![0].resources[0].fields[0];
    expect(field.known_values).toEqual(["AI 입문"]);
    expect(field.value_aliases).toEqual({ "AI 입문 워크숍": "AI 입문" });
  });

  test("an enum field offers aliases but not known values", () => {
    render(
      <Harness
        initial={
          definitionWith({
            name: "state",
            type: "text",
            allowed_values: ["PAID", "CANCELLED"],
          }) as ContextDefinition
        }
        onChange={vi.fn()}
      />,
    );
    expect(screen.queryByLabelText("Known value 1")).toBeNull();
    expect(screen.getAllByRole("button", { name: /Add value/ })).toHaveLength(1);
    expect(screen.getByRole("button", { name: /Add alias/ })).toBeTruthy();
  });

  test("only one blank alias row at a time; removing keeps the others", () => {
    let aliases: Record<string, string> = { 취소: "CANCELLED", 대기: "PENDING" };
    const onChange = vi.fn((next: Record<string, string>) => (aliases = next));
    const { rerender } = render(<AliasListInput aliases={aliases} onChange={onChange} />);
    fireEvent.click(screen.getByRole("button", { name: /Add alias/ }));
    rerender(<AliasListInput aliases={aliases} onChange={onChange} />);
    expect(screen.getByRole("button", { name: /Add alias/ })).toHaveProperty("disabled", true);
    fireEvent.click(screen.getByLabelText("Remove alias 1"));
    expect(onChange).toHaveBeenLastCalledWith({ 대기: "PENDING", "": "" });
  });

  test("typing a wording that matches a saved alias never overwrites it", () => {
    let aliases: Record<string, string> = { AI: "AI 입문" };
    const onChange = vi.fn((next: Record<string, string>) => (aliases = next));
    const { rerender } = render(<AliasListInput aliases={aliases} onChange={onChange} />);
    fireEvent.click(screen.getByRole("button", { name: /Add alias/ }));
    rerender(<AliasListInput aliases={aliases} onChange={onChange} />);
    fireEvent.change(screen.getByLabelText("Alias wording 2"), { target: { value: "AI" } });
    rerender(<AliasListInput aliases={aliases} onChange={onChange} />);
    expect(aliases).toEqual({ AI: "AI 입문" });
    expect(screen.getAllByRole("textbox")).toHaveLength(4);
    fireEvent.change(screen.getByLabelText("Alias wording 2"), {
      target: { value: "AI 워크숍" },
    });
    expect(aliases).toEqual({ AI: "AI 입문", "AI 워크숍": "" });
  });

  test("integer-like wordings keep their row order while editing", () => {
    let aliases: Record<string, string> = { 하나: "one" };
    const onChange = vi.fn((next: Record<string, string>) => (aliases = next));
    const { rerender } = render(<AliasListInput aliases={aliases} onChange={onChange} />);
    fireEvent.click(screen.getByRole("button", { name: /Add alias/ }));
    rerender(<AliasListInput aliases={aliases} onChange={onChange} />);
    fireEvent.change(screen.getByLabelText("Alias wording 2"), { target: { value: "2" } });
    rerender(<AliasListInput aliases={aliases} onChange={onChange} />);
    expect(screen.getByLabelText("Alias wording 1")).toHaveProperty("value", "하나");
    expect(screen.getByLabelText("Alias wording 2")).toHaveProperty("value", "2");
  });

  test("an outside change resets the rows", () => {
    const { rerender } = render(<AliasListInput aliases={{ a: "A" }} onChange={vi.fn()} />);
    rerender(<AliasListInput aliases={{ b: "B" }} onChange={vi.fn()} />);
    expect(screen.getByLabelText("Alias wording 1")).toHaveProperty("value", "b");
  });

  test("number fields hide known values and aliases", () => {
    render(
      <Harness
        initial={definitionWith({ name: "capacity", type: "integer" }) as ContextDefinition}
        onChange={vi.fn()}
      />,
    );
    expect(screen.queryByRole("button", { name: /Add alias/ })).toBeNull();
  });
});
