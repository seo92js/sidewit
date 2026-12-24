// @vitest-environment jsdom
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { createMemoryRouter, RouterProvider } from "react-router";
import { afterEach, expect, test, vi } from "vitest";
import { ApiError, request } from "@/api/client";
import type { Context, ContextDefinition } from "@/api/types";
import { ContextEditor } from "@/pages/ContextEditor";
import ContextsPage from "@/pages/ContextsPage";
import ToolsPage from "@/pages/ToolsPage";
import { importChanges } from "@/pages/context/importChanges";
import {
  canonicalSchema,
  duplicateNames,
  newRow,
  schemaFromRows,
  unusedInputName,
} from "@/pages/tool/paramRows";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

test("the import preview shows known values and aliases a replace removes", () => {
  const before: ContextDefinition = {
    resources: [
      {
        name: "orders",
        fields: [
          {
            name: "state",
            type: "text",
            known_values: ["PAID", "CANCELLED"],
            value_aliases: { 취소: "CANCELLED" },
          },
        ],
      },
    ],
    relations: [],
    rules: [],
  };
  const after: ContextDefinition = {
    ...before,
    resources: [{ name: "orders", fields: [{ name: "state", type: "text" }] }],
  };
  const changes = importChanges(before, after);
  expect(changes.changed).toBe(true);
  expect(changes.updated).toEqual([
    { name: "orders", details: ["state: remove 2 known value(s); remove 1 value alias(es)"] },
  ]);
  const kept = importChanges(before, before);
  expect(kept.changed).toBe(false);
});

function contextWithAlias(): Context {
  return {
    id: "ctx",
    name: "sample",
    dialect: "postgresql",
    timezone: "UTC",
    allow_generated_sql: true,
    version: 1,
    created_at: "",
    updated_at: "",
    definition: {
      resources: [
        {
          name: "orders",
          fields: [{ name: "state", type: "text", value_aliases: { 취소: "CANCELLED" } }],
        },
      ],
      relations: [],
      rules: [],
      metrics: [],
    },
  };
}

test("a repeated alias row is unsaved, blocks saving and guards navigation", async () => {
  const qc = new QueryClient({
    defaultOptions: { queries: { staleTime: Infinity, retry: false } },
  });
  qc.setQueryData(["contexts", "ctx"], contextWithAlias());
  const router = createMemoryRouter([{ path: "*", element: <ContextEditor id="ctx" /> }]);
  render(
    <QueryClientProvider client={qc}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: /Add alias/ }));
  fireEvent.change(screen.getByLabelText("Alias wording 2"), { target: { value: "취소" } });
  fireEvent.change(screen.getByLabelText("Alias stored value 2"), {
    target: { value: "CANCELED" },
  });

  expect(screen.getByLabelText("Alias wording 2").getAttribute("aria-invalid")).toBe("true");
  expect(screen.getByText("Unsaved changes")).toBeTruthy();
  expect(
    screen.getByText(
      'Alias "취소" on orders.state is listed twice; remove or change the repeated row.',
    ),
  ).toBeTruthy();
  const save = screen.getByRole("button", { name: /Save changes/ }) as HTMLButtonElement;
  expect(save.disabled).toBe(true);
  await router.navigate("/elsewhere");
  expect(router.state.location.pathname).toBe("/");
  await user.click(await screen.findByRole("button", { name: /Keep editing/ }));

  // Discarding drops the repeated row with the other edits.
  vi.spyOn(window, "confirm").mockReturnValue(true);
  await user.click(screen.getByRole("button", { name: /Discard/ }));
  await waitFor(() => expect(screen.getByRole("status").textContent).toBe("Saved"));
  expect(screen.queryByLabelText("Alias wording 2")).toBeNull();
});

const LIST =
  '{"items":[{"id":"a","name":"ok","dialect":"postgresql","timezone":"UTC","version":1,' +
  '"allow_generated_sql":true,"created_at":"","updated_at":"",' +
  '"definition":{"resources":[],"relations":[],"rules":[]}},' +
  '{"id":"b","name":"tenant","dialect":"postgresql","timezone":"UTC","version":3,' +
  '"allow_generated_sql":true,"created_at":"","updated_at":"",' +
  '"definition":{"resources":[],"relations":[],"rules":[{"id":"r","text":"t",' +
  '"condition":{"field":"t.tenant_id","op":"=","value":1234567890123456789}}]}}]}';

const TOOLS =
  '{"items":[{"id":"a","name":"ok","context_id":"c","description":"","version":1,"status":"valid",' +
  '"enabled":true,"context_version":1,"validation_errors":[],"input_schema":{"type":"object",' +
  '"properties":{},"required":[],"additionalProperties":false}},' +
  '{"id":"b","name":"tenant","context_id":"c","description":"","version":1,"status":"valid",' +
  '"enabled":true,"context_version":1,"validation_errors":[],"input_schema":{"type":"object",' +
  '"properties":{"tenant_id":{"type":"integer","default":1234567890123456789}},"required":[],' +
  '"additionalProperties":false}}]}';

test.each([
  ["Context", "/contexts", <ContextsPage />],
  ["Tool", "/tools", <ToolsPage />],
])("one inexact number does not hide the whole %s list", async (_, path, page) => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => new Response(url.endsWith("/tools") ? TOOLS : LIST)),
  );
  // Exact parsing still refuses it everywhere else.
  const refused = await request("GET", path).catch((e: unknown) => e);
  expect(refused).toBeInstanceOf(ApiError);
  expect((refused as ApiError).error).toBe("numeric_precision_loss");

  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const router = createMemoryRouter([{ path: "*", element: page }]);
  render(
    <QueryClientProvider client={qc}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  expect(await screen.findByText("tenant")).toBeTruthy();
  expect(screen.getByText("ok")).toBeTruthy();
});

test("new input rows get unused names and repeated names are reported", () => {
  const rows = [newRow("input_2"), newRow("start")];
  expect(unusedInputName(rows)).toBe("input_3");
  expect(unusedInputName([newRow("input_1")])).toBe("input_2");
  expect(duplicateNames([newRow("a"), newRow("b"), newRow("a")])).toEqual(["a"]);
  expect(duplicateNames(rows)).toEqual([]);
});

test("reordering optional inputs does not change the saved schema", () => {
  const optional = (name: string) => ({ ...newRow(name), required: false });
  const one = schemaFromRows([newRow("r"), optional("b"), optional("a")]);
  const other = schemaFromRows([newRow("r"), optional("a"), optional("b")]);
  expect(JSON.stringify(one)).not.toBe(JSON.stringify(other));
  expect(JSON.stringify(canonicalSchema(one))).toBe(JSON.stringify(canonicalSchema(other)));
  const required = schemaFromRows([newRow("x"), newRow("y")]);
  const swapped = schemaFromRows([newRow("y"), newRow("x")]);
  expect(JSON.stringify(canonicalSchema(required))).not.toBe(
    JSON.stringify(canonicalSchema(swapped)),
  );
});

function renderEditor(context: Context) {
  const qc = new QueryClient({
    defaultOptions: { queries: { staleTime: Infinity, retry: false } },
  });
  qc.setQueryData(["contexts", context.id], context);
  const router = createMemoryRouter([{ path: "*", element: <ContextEditor id={context.id} /> }]);
  render(
    <QueryClientProvider client={qc}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
}

test("aliases repeat the way the server matches them", async () => {
  renderEditor(contextWithAlias());
  await userEvent.setup().click(screen.getByRole("button", { name: /Add alias/ }));
  fireEvent.change(screen.getByLabelText("Alias wording 2"), { target: { value: " 취소  " } });
  expect(screen.getByLabelText("Alias wording 2").getAttribute("aria-invalid")).toBe("true");
  expect((screen.getByRole("button", { name: /Save changes/ }) as HTMLButtonElement).disabled).toBe(
    true,
  );
});

test("removing a field does not move its unsaved alias rows onto the next field", async () => {
  const context = contextWithAlias();
  const [resource] = context.definition.resources;
  resource.fields = [
    { name: "a", type: "text", value_aliases: { x: "X" } },
    { name: "b", type: "text", value_aliases: { x: "X" } },
  ];
  renderEditor(context);
  const user = userEvent.setup();
  await user.click(screen.getAllByRole("button", { name: /Add alias/ })[0]);
  fireEvent.change(screen.getAllByLabelText("Alias wording 2")[0], { target: { value: "x" } });
  expect(screen.getByText(/on orders\.a is listed twice/)).toBeTruthy();
  await user.click(screen.getAllByRole("button", { name: "Remove field" })[0]);
  expect(screen.queryByLabelText("Alias wording 2")).toBeNull();
  expect(screen.queryByText(/listed twice/)).toBeNull();
});
