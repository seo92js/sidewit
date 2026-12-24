// @vitest-environment jsdom
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { createMemoryRouter, RouterProvider } from "react-router";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { ApiError, request } from "@/api/client";
import type { Context, ContextField } from "@/api/types";
import { ContextEditor } from "@/pages/ContextEditor";

/** What the Context editor keeps, sends and drops while a Context is edited. */

vi.mock("@/api/client", async (original) => ({
  ...(await original<typeof import("@/api/client")>()),
  request: vi.fn(),
}));
vi.mock("@/components/app/LazySqlEditor", () => ({
  LazySqlEditor: ({ value, onChange }: { value: string; onChange: (text: string) => void }) => (
    <textarea aria-label="DDL text" value={value} onChange={(e) => onChange(e.target.value)} />
  ),
}));

function contextWith(...fields: ContextField[]): Context {
  return {
    id: "ctx",
    name: "sample",
    dialect: "postgresql",
    timezone: "UTC",
    allow_generated_sql: true,
    version: 1,
    created_at: "",
    updated_at: "",
    definition: { resources: [{ name: "orders", fields }], relations: [], rules: [], metrics: [] },
  };
}

let client: QueryClient;
beforeEach(() => {
  client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity, retry: false } } });
});
afterEach(() => {
  cleanup();
  client.clear();
  vi.mocked(request).mockReset();
  vi.restoreAllMocks();
});

function open(context: Context) {
  client.setQueryData(["contexts", "ctx"], context);
  const router = createMemoryRouter([{ path: "*", element: <ContextEditor id="ctx" /> }]);
  render(
    <QueryClientProvider client={client}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  return userEvent.setup();
}
const button = (name: string | RegExp) => screen.getByRole("button", { name }) as HTMLButtonElement;
const update = (context: Context) =>
  act(async () => client.setQueryData(["contexts", "ctx"], context));

const orders = contextWith({ name: "id", type: "bigint" });
const newer: Context = { ...orders, version: 2, name: "renamed elsewhere" };

test.each(["changed", "conflict"])("a failed reload keeps the edits (%s)", async (how) => {
  let answer: () => Promise<Context> = async () => {
    throw new ApiError(503, { error: "storage_unavailable", message: "Down", details: {} });
  };
  vi.mocked(request).mockImplementation(async (method) => {
    if (method === "GET") return answer();
    throw new ApiError(409, { error: "version_conflict", message: "Conflict", details: {} });
  });
  const user = open(orders);
  fireEvent.change(screen.getByLabelText("Name"), { target: { value: "my edit" } });
  if (how === "changed") await update(newer);
  else await user.click(button("Save changes"));
  await user.click(await screen.findByRole("button", { name: /Reload latest/ }));
  expect(await screen.findByText("Could not refresh context")).toBeTruthy();
  expect(screen.getByLabelText("Name")).toHaveProperty("value", "my edit");

  answer = async () => ({ ...newer, version: 3 });
  await user.click(button(/Reload latest/));
  await waitFor(() =>
    expect(screen.getByLabelText("Name")).toHaveProperty("value", "renamed elsewhere"),
  );
  expect(screen.queryByRole("button", { name: /Reload latest/ })).toBeNull();
  expect(screen.queryByText("Version conflict")).toBeNull();
  expect(screen.getByRole("status").textContent).toBe("Saved");
});

test("reloading the latest version also drops an import into the discarded edits", async () => {
  vi.mocked(request).mockImplementation(async (method) =>
    method === "GET"
      ? newer
      : {
          context_version: 1,
          definition: {
            ...orders.definition,
            resources: [...orders.definition.resources, { name: "imported", fields: [] }],
          },
          warning_details: [],
        },
  );
  const user = open(orders);
  await user.click(button("Import DDL"));
  fireEvent.change(screen.getByLabelText("DDL text"), { target: { value: "CREATE TABLE x ()" } });
  await user.click(button("Preview changes"));
  await user.click(await screen.findByRole("button", { name: "Add 1 table" }));
  expect(screen.getByText(/Changes applied/)).toBeTruthy();
  await update(newer);
  await user.click(await screen.findByRole("button", { name: /Reload latest/ }));
  await waitFor(() => expect(screen.getByRole("tab", { name: "Schema (1)" })).toBeTruthy());
  expect(screen.queryByText(/Changes applied/)).toBeNull();
  expect(screen.getByLabelText("DDL text")).toHaveProperty("value", "");
});

const aliases = (field: string) => {
  const row = screen.getByDisplayValue(field).closest("tr")!;
  return {
    add: within(row).getByRole("button", { name: /Add alias/ }),
    remove: within(row).getByRole("button", { name: "Remove field" }),
    wordings: () =>
      within(row)
        .queryAllByLabelText(/Alias wording/)
        .map((input) => (input as HTMLInputElement).value),
    type: (text: string) =>
      fireEvent.change(
        within(row)
          .getAllByLabelText(/Alias wording/)
          .at(-1)!,
        {
          target: { value: text },
        },
      ),
  };
};

test("rows that cannot be saved yet stay with their field when others are removed", async () => {
  const context = contextWith(
    { name: "a", type: "text" },
    { name: "b", type: "text", value_aliases: { x: "X" } },
    { name: "c", type: "text" },
  );
  context.definition.resources.unshift({ name: "before", fields: [{ name: "z", type: "text" }] });
  const user = open(context);
  await user.click(aliases("b").add);
  aliases("b").type("x");
  expect(screen.getByText(/on orders\.b is listed twice/)).toBeTruthy();
  await user.click(aliases("a").remove);
  expect(aliases("b").wordings()).toEqual(["x", "x"]);
  expect(aliases("c").wordings()).toEqual([]);
  await user.click(screen.getAllByRole("button", { name: "Remove resource" })[0]);
  expect(aliases("b").wordings()).toEqual(["x", "x"]);
  expect(screen.getByText(/on orders\.b is listed twice/)).toBeTruthy();
  expect(button("Save changes").disabled).toBe(true);
});

test("line breaks survive an edit of a description or an alias", async () => {
  const context = contextWith({
    name: "state",
    type: "text",
    description: "one\ntwo",
    value_aliases: { cancelled: "CAN\nCELLED" },
  });
  context.definition.resources[0].description = "first\nsecond";
  vi.mocked(request).mockResolvedValue({ context, revalidation: { checked: 0 } });
  const user = open(context);
  for (const label of ["Resource description", "Field description"]) {
    const input = screen.getByLabelText(label) as HTMLTextAreaElement;
    expect(input.value).toContain("\n");
    await user.type(input, "!");
  }
  await user.type(screen.getByLabelText("Alias wording 1"), "!");
  await user.click(button("Save changes"));
  const [, , body] = vi.mocked(request).mock.calls[0] as [string, string, Context];
  expect(body.definition.resources[0]).toMatchObject({
    description: "first\nsecond!",
    fields: [{ description: "one\ntwo!", value_aliases: { "cancelled!": "CAN\nCELLED" } }],
  });
});

test("types the browser does not know leave their values to the server", async () => {
  const context = contextWith({ name: "price", type: "money", allowed_values: [1, 2.5] });
  context.definition.rules = [
    { id: "r", text: "fixed", condition: { field: "orders.price", op: "=", value: 1 } },
  ];
  vi.mocked(request).mockResolvedValue({ context, revalidation: { checked: 0 } });
  const user = open(context);
  fireEvent.change(screen.getByLabelText("Name"), { target: { value: "edited" } });
  expect(screen.queryByText("Fix input values before saving")).toBeNull();
  await user.click(screen.getByLabelText("Allowed value 1"));
  await user.tab(); // looking at a value changes nothing
  await user.click(button("Save changes"));
  const [, , body] = vi.mocked(request).mock.calls[0] as [string, string, Context];
  expect(body.definition).toEqual(context.definition);
});
