// @vitest-environment jsdom
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { createMemoryRouter, MemoryRouter, RouterProvider } from "react-router";
import { afterEach, describe, expect, test, vi } from "vitest";
import { request } from "@/api/client";
import type { Context, InputSchema, InvokeResult, Tool } from "@/api/types";
import ToolEditorPage from "@/pages/ToolEditorPage";
import { InvokePanel } from "@/pages/tool/InvokePanel";
import { orderedInputs, paramType } from "@/pages/tool/inputSchema";

vi.mock("@/api/client", async (original) => ({
  ...(await original<typeof import("@/api/client")>()),
  request: vi.fn(),
}));
vi.mock("@/components/app/LazySqlEditor", () => ({
  LazySqlEditor: ({ value }: { value: string }) => (
    <textarea aria-label="SQL editor" value={value} readOnly />
  ),
}));
afterEach(() => {
  cleanup();
  vi.mocked(request).mockReset();
});

const valid = { valid: true, errors: [], warnings: [], checks: [] };
const SCHEMA: InputSchema = {
  type: "object",
  properties: {
    status: { type: "string", default: "ACTIVE" },
    city: { type: "string", description: "생략하면 전체" },
    cities: { type: "array", items: { type: "string" }, maxItems: 5 },
    region: { type: "string" },
  },
  required: ["region"],
  additionalProperties: false,
};
const tool: Tool = {
  id: "t",
  name: "member_count",
  context_id: "c",
  description: "Count members",
  input_schema: SCHEMA,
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
const context: Context = {
  id: "c",
  name: "members",
  dialect: "postgresql",
  timezone: "UTC",
  allow_generated_sql: true,
  definition: { resources: [], relations: [], rules: [] },
  version: 1,
  created_at: "",
  updated_at: "",
};

function client() {
  const qc = new QueryClient({
    defaultOptions: { queries: { staleTime: Infinity, retry: false } },
  });
  qc.setQueryData(["contexts"], [context]);
  qc.setQueryData(["tools", "t"], tool);
  qc.setQueryData(["tools"], [tool]);
  return qc;
}

describe("input schema helpers", () => {
  test("required inputs keep their order; optional inputs follow by name", () => {
    expect(orderedInputs(SCHEMA)).toEqual(["region", "cities", "city", "status"]);
  });

  test("array inputs report their item type", () => {
    expect(paramType(SCHEMA.properties.cities)).toBe("string[]");
    expect(paramType({ type: "array", items: { type: "string", format: "date" } })).toBe("date[]");
  });
});

function panel() {
  return render(
    <QueryClientProvider client={client()}>
      <MemoryRouter>
        <InvokePanel tool={tool} dirty={false} />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

test("empty optional inputs are omitted and list inputs send arrays", async () => {
  const result: InvokeResult = {
    tool_id: "t",
    validation: valid,
    tool: "member_count",
    tool_version: 1,
    context_version: 1,
    operation: {
      type: "sql",
      dialect: "postgresql",
      statement: "SELECT 1",
      parameters: { region: "서울", cities: ["서울", "부산"], city: null, status: "ACTIVE" },
      parameter_types: { region: "string", cities: "string[]", city: "string", status: "string" },
    },
    argument_sources: {
      region: "provided",
      cities: "provided",
      city: "omitted",
      status: "default",
    },
  };
  vi.mocked(request).mockResolvedValue(result);
  panel();
  // city and cities have no default.
  expect(screen.getAllByText(/omitted → NULL/)).toHaveLength(2);
  expect(screen.getByText(/default "ACTIVE"/)).toBeTruthy();
  fireEvent.change(screen.getByLabelText(/^region/), { target: { value: "서울" } });
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: "Add value" }));
  fireEvent.change(screen.getByLabelText("cities value 1"), { target: { value: "서울" } });
  await user.click(screen.getByRole("button", { name: "Add value" }));
  fireEvent.change(screen.getByLabelText("cities value 2"), { target: { value: "부산" } });
  await user.click(screen.getByRole("button", { name: "Invoke Tool" }));
  expect(request).toHaveBeenCalledWith("POST", "/tools/t/invoke", {
    arguments: { region: "서울", cities: ["서울", "부산"] },
    expected_version: 1,
  });
  const note = await screen.findByRole("note");
  expect(note.textContent).toContain("bound as NULL (condition not applied): city");
  expect(note.textContent).toContain("Default used: status");
});

test("a required input is still required", async () => {
  panel();
  await userEvent.setup().click(screen.getByRole("button", { name: "Invoke Tool" }));
  expect(screen.getByText("This input is required.")).toBeTruthy();
  expect(request).not.toHaveBeenCalled();
});

test("the editor round-trips optional, defaulted and list inputs without changes", async () => {
  vi.mocked(request).mockResolvedValue(valid);
  const router = createMemoryRouter([{ path: "/tools/:id", element: <ToolEditorPage /> }], {
    initialEntries: ["/tools/t"],
  });
  render(
    <QueryClientProvider client={client()}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  expect(await screen.findByRole("button", { name: "No changes" })).toBeTruthy();
  const required = screen.getAllByRole("checkbox", { name: "Required input" });
  const lists = screen.getAllByRole("checkbox", { name: "List input" });
  // Rows: region, cities, city, status.
  expect(required.map((c) => c.getAttribute("aria-checked"))).toEqual([
    "true",
    "false",
    "false",
    "false",
  ]);
  expect(lists.map((c) => c.getAttribute("aria-checked"))).toEqual([
    "false",
    "true",
    "false",
    "false",
  ]);
  expect(screen.getByLabelText("Default value 1")).toHaveProperty("value", "ACTIVE");
});
