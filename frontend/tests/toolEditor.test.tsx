// @vitest-environment jsdom
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { createMemoryRouter, RouterProvider } from "react-router";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { ApiError, request } from "@/api/client";
import type { Context, InputSchema, Tool, ToolDraft, ToolUpdate } from "@/api/types";
import ToolEditorPage from "@/pages/ToolEditorPage";

/** What the Tool editor shows, keeps and sends while a Tool is edited. */

vi.mock("@/api/client", async (original) => ({
  ...(await original<typeof import("@/api/client")>()),
  request: vi.fn(),
}));
vi.mock("@/components/app/LazySqlEditor", () => ({ LazySqlEditor: () => null }));

const validation = { valid: true, errors: [], warnings: [], checks: [] };
const context: Context = {
  id: "c",
  name: "commerce",
  dialect: "postgresql",
  timezone: "UTC",
  allow_generated_sql: true,
  definition: { resources: [], relations: [], rules: [] },
  version: 1,
  created_at: "",
  updated_at: "",
};
const NO_INPUTS: InputSchema = {
  type: "object",
  properties: {},
  required: [],
  additionalProperties: false,
};
const tool: Tool = {
  id: "t",
  name: "report",
  context_id: "c",
  description: "Original",
  input_schema: NO_INPUTS,
  operation: { type: "sql", statement: "SELECT 1" },
  version: 1,
  context_version: 1,
  status: "valid",
  enabled: true,
  validation_errors: [],
  validation,
  source_generation_id: null,
  created_at: "",
  updated_at: "",
};

let client: QueryClient;
beforeEach(() => {
  client = new QueryClient({
    defaultOptions: { queries: { staleTime: Infinity, retry: false }, mutations: { retry: false } },
  });
  client.setQueryData(["contexts"], [context]);
});
afterEach(() => {
  cleanup();
  client.clear();
  vi.mocked(request).mockReset();
});

/** Answers by method and path; any other request validates the SQL. */
function server(answers: Record<string, (body: unknown) => unknown>) {
  vi.mocked(request).mockImplementation(async (method, path, body) => {
    const answer = answers[`${method} ${path}`];
    return answer ? answer(body) : validation;
  });
}
function fail(status: number, error: string): never {
  throw new ApiError(status, { error, message: error, details: {} });
}
function open(path = "/tools/t", saved: Tool = tool) {
  client.setQueryData(["tools"], [saved]);
  client.setQueryData(["tools", "t"], saved);
  const router = createMemoryRouter(
    [
      { path: "/tools/new", element: <ToolEditorPage /> },
      { path: "/tools/:id", element: <ToolEditorPage /> },
    ],
    { initialEntries: [path] },
  );
  render(
    <QueryClientProvider client={client}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  return userEvent.setup();
}
const description = () => screen.getByLabelText("Description");
async function save(version: number) {
  const button = screen.getByRole("button", { name: `Save as v${version}` });
  await waitFor(() => expect(button).toHaveProperty("disabled", false));
  fireEvent.click(button);
}

test("an input keeps what the saved schema says of it", async () => {
  const input_schema: InputSchema = {
    ...NO_INPUTS,
    properties: {
      code: { type: "string", enum: ["a", "b"], description: "one\ntwo" },
      day: { type: "string", format: "date", enum: ["2026-01-01", "2026-07-01"] },
      times: {
        type: "array",
        items: { type: "string", format: "date-time", enum: ["2026-01-01T00:00:00Z"] },
        maxItems: 3,
      },
    },
    required: ["code", "day", "times"],
  };
  const sent = vi.fn((body: unknown) => ({ ...tool, ...(body as ToolUpdate), version: 2 }));
  server({ "PUT /tools/t": sent });
  const user = open("/tools/t", { ...tool, input_schema });
  await user.type(screen.getAllByLabelText("Input description")[0], "!");
  await user.type(screen.getByDisplayValue("2026-07-01"), "{Backspace}2");
  await save(2);
  await waitFor(() => expect(sent).toHaveBeenCalled());
  const { properties } = (sent.mock.calls[0][0] as ToolUpdate).input_schema;
  expect(properties).toEqual({
    ...input_schema.properties,
    code: { type: "string", enum: ["a", "b"], description: "one\ntwo!" },
    day: { type: "string", format: "date", enum: ["2026-01-01", "2026-07-02"] },
  });
});

const draft: ToolDraft = {
  name: "drafted",
  context_id: "c",
  description: "From a generation",
  input_schema: NO_INPUTS,
  operation: { type: "sql", dialect: "postgresql", statement: "SELECT 2" },
  source_generation_id: "generation",
  example_arguments: {},
} as unknown as ToolDraft;

test("a failed draft is not a form that a later answer would replace", async () => {
  let answer: () => ToolDraft = () => fail(503, "storage_unavailable");
  server({ "POST /tools/draft": () => answer() });
  const user = open("/tools/new?generation=generation");
  expect(await screen.findByText("Could not create a draft from this generation")).toBeTruthy();
  expect(screen.queryByLabelText("Description")).toBeNull();

  answer = () => draft;
  await user.click(screen.getByRole("button", { name: "Try again" }));
  await waitFor(() => expect(description()).toHaveProperty("value", "From a generation"));
});

test("an empty Tool can be started when a draft fails", async () => {
  server({ "POST /tools/draft": () => fail(404, "generation_not_found") });
  const user = open("/tools/new?generation=generation");
  await user.click(await screen.findByRole("link", { name: "Start with an empty Tool" }));
  await user.type(description(), "typed");
  await act(async () => {
    await client.refetchQueries(); // as when the window gets the focus again
  });
  expect(description()).toHaveProperty("value", "typed");
});

test("a saved draft can be tried with the values of its question", async () => {
  const input_schema: InputSchema = {
    ...NO_INPUTS,
    properties: { region: { type: "string" } },
    required: ["region"],
  };
  const created: Tool = { ...tool, input_schema };
  server({
    "POST /tools/draft": () => ({ ...draft, input_schema, example_arguments: { region: "Seoul" } }),
    "POST /tools": () => created,
  });
  const user = open("/tools/new?generation=generation", created);
  const button = await screen.findByRole("button", { name: "Save tool" });
  await waitFor(() => expect(button).toHaveProperty("disabled", false));
  await user.click(button);
  expect(await screen.findByLabelText(/^region/)).toHaveProperty("value", "Seoul");
});

test("the form shows the latest saved Tool until it is edited", async () => {
  server({});
  const user = open();
  const saved = (version: number, text: string) =>
    act(async () => client.setQueryData(["tools", "t"], { ...tool, version, description: text }));
  await saved(2, "Edited elsewhere");
  await waitFor(() => expect(description()).toHaveProperty("value", "Edited elsewhere"));
  expect(screen.queryByText("Tool changed on the server")).toBeNull();
  await user.type(description(), ", then here");
  await saved(3, "Edited elsewhere again");
  expect(await screen.findByText("Tool changed on the server")).toBeTruthy();
  expect(description()).toHaveProperty("value", "Edited elsewhere, then here");
  // Discarding shows what is saved now, not what was when the edit began.
  await user.click(screen.getByRole("button", { name: "Discard" }));
  expect(description()).toHaveProperty("value", "Edited elsewhere again");
  expect(screen.queryByText("Tool changed on the server")).toBeNull();
});

test.each([
  ["tool_name_conflict", false],
  ["version_conflict", true],
])("only another version is a reason to reload (%s)", async (error, reload) => {
  server({ "PUT /tools/t": () => fail(409, error), "GET /tools/t": () => tool });
  const user = open();
  await user.type(description(), " edited");
  await save(2);
  expect(await screen.findByText("Could not save tool")).toBeTruthy();
  expect(!!screen.queryByRole("button", { name: /Reload latest/ })).toBe(reload);
  expect(description()).toHaveProperty("value", "Original edited");
});

test("a failed reload keeps the edits", async () => {
  server({
    "PUT /tools/t": () => fail(409, "version_conflict"),
    "GET /tools/t": () => fail(503, "down"),
  });
  const user = open();
  await user.type(description(), " edited");
  await save(2);
  await user.click(await screen.findByRole("button", { name: /Reload latest/ }));
  await waitFor(() =>
    expect(screen.getByRole("button", { name: /Reload latest/ })).toHaveProperty("disabled", false),
  );
  expect(description()).toHaveProperty("value", "Original edited");
});
