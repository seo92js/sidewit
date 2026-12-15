// @vitest-environment jsdom
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router";
import { afterEach, expect, test, vi } from "vitest";
import { request } from "@/api/client";
import type { InputSchema, InvokeResult, Tool } from "@/api/types";
import { InvokePanel } from "@/pages/tool/InvokePanel";

vi.mock("@/api/client", async (original) => ({
  ...(await original<typeof import("@/api/client")>()),
  request: vi.fn(),
}));
afterEach(() => {
  cleanup();
  vi.mocked(request).mockReset();
});

const valid = { valid: true, errors: [], warnings: [], checks: [] };

function toolWith(input_schema: InputSchema): Tool {
  return {
    id: "t",
    name: "t",
    context_id: "c",
    description: "d",
    input_schema,
    operation: { type: "sql", statement: "SELECT 1" },
    version: 1,
    context_version: 1,
    status: "valid",
    enabled: true,
    validation_errors: [],
    validation: valid,
    source_generation_id: null,
    created_at: "",
    updated_at: "",
  };
}

function panel(tool: Tool) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter>
        <InvokePanel tool={tool} dirty={false} />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const result: InvokeResult = {
  tool_id: "t",
  tool: "t",
  tool_version: 1,
  context_version: 1,
  validation: valid,
  operation: {
    type: "sql",
    dialect: "postgresql",
    statement: "SELECT 1",
    parameters: {},
    parameter_types: {},
  },
  argument_sources: {},
};

function sentArguments() {
  const body = vi.mocked(request).mock.calls[0][2] as { arguments: Record<string, unknown> };
  return body.arguments;
}

const optionalEnum = toolWith({
  type: "object",
  properties: { state: { type: "string", enum: ["", "ACTIVE"], default: "ACTIVE" } },
  required: [],
  additionalProperties: false,
});

test('choosing "(empty string)" for an optional enum input sends ""', async () => {
  vi.mocked(request).mockResolvedValue(result);
  panel(optionalEnum);
  const select = screen.getByLabelText(/state/) as HTMLSelectElement;
  fireEvent.change(select, { target: { value: "0" } });
  expect(select.selectedOptions[0].textContent).toBe("(empty string)");
  await userEvent.setup().click(screen.getByRole("button", { name: /Invoke Tool/ }));
  expect(sentArguments()).toEqual({ state: "" });
});

test('leaving an optional enum input at "—" omits it', async () => {
  vi.mocked(request).mockResolvedValue(result);
  panel(optionalEnum);
  await userEvent.setup().click(screen.getByRole("button", { name: /Invoke Tool/ }));
  expect(sentArguments()).toEqual({});
});

test("a cleared optional text input is still omitted", async () => {
  vi.mocked(request).mockResolvedValue(result);
  panel(
    toolWith({
      type: "object",
      properties: { city: { type: "string" } },
      required: [],
      additionalProperties: false,
    }),
  );
  const input = screen.getByLabelText(/city/);
  fireEvent.change(input, { target: { value: "서울" } });
  fireEvent.change(input, { target: { value: "" } });
  await userEvent.setup().click(screen.getByRole("button", { name: /Invoke Tool/ }));
  expect(sentArguments()).toEqual({});
});

const numbers = toolWith({
  type: "object",
  properties: { limit: { type: "integer" }, ratio: { type: "number" } },
  required: [],
  additionalProperties: false,
});

test("unparseable text in an optional number input blocks invoke with an error", async () => {
  panel(numbers);
  fireEvent.change(screen.getByLabelText(/limit/), { target: { value: "1.2.3" } });
  fireEvent.change(screen.getByLabelText(/ratio/), { target: { value: "1e" } });
  // The text is kept for correction, not silently cleared.
  expect((screen.getByLabelText(/limit/) as HTMLInputElement).value).toBe("1.2.3");
  await userEvent.setup().click(screen.getByRole("button", { name: /Invoke Tool/ }));
  expect(screen.getAllByText("Enter a finite decimal number.")).toHaveLength(2);
  expect(request).not.toHaveBeenCalled();
});

test("valid number inputs are sent as numbers", async () => {
  vi.mocked(request).mockResolvedValue(result);
  panel(numbers);
  fireEvent.change(screen.getByLabelText(/limit/), { target: { value: "-10" } });
  fireEvent.change(screen.getByLabelText(/ratio/), { target: { value: "0.5" } });
  await userEvent.setup().click(screen.getByRole("button", { name: /Invoke Tool/ }));
  expect(sentArguments()).toEqual({ limit: -10, ratio: 0.5 });
});

test("a partly entered date blocks invoke instead of being omitted", async () => {
  panel(
    toolWith({
      type: "object",
      properties: { since: { type: "string", format: "date" } },
      required: [],
      additionalProperties: false,
    }),
  );
  // Browsers report an incomplete date as value "" with validity.badInput.
  const input = screen.getByLabelText(/since/) as HTMLInputElement;
  Object.defineProperty(input, "validity", { value: { badInput: true } });
  await userEvent.setup().click(screen.getByRole("button", { name: /Invoke Tool/ }));
  expect(screen.getByText("Enter a complete, valid value.")).toBeTruthy();
  expect(request).not.toHaveBeenCalled();
});
