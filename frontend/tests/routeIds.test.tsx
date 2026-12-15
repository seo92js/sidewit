// @vitest-environment jsdom
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen } from "@testing-library/react";
import { createMemoryRouter, RouterProvider } from "react-router";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import App from "@/App";
import { ApiError, request } from "@/api/client";
import { RouteError } from "@/components/app/RouteError";
import { isNotFound } from "@/components/app/common";

vi.mock("@/api/client", async (original) => ({
  ...(await original<typeof import("@/api/client")>()),
  request: vi.fn(),
}));
vi.mock("@/components/app/LazySqlEditor", () => ({
  LazySqlEditor: ({ value }: { value: string }) => (
    <textarea aria-label="SQL" value={value} readOnly />
  ),
}));

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const KNOWN = "00000000-0000-4000-8000-000000000001";

/**
 * Answers like the API: the browser resolves dot segments, the server decodes the path before
 * routing, and path ids are UUIDs (anything else is a 422 invalid_request).
 */
function fakeServer(method: string, path: string): unknown {
  const resolved = decodeURIComponent(new URL("/api/web/v1" + path, "http://x").pathname).slice(
    "/api/web/v1".length,
  );
  if (resolved === "/health") return { status: "ok", storage: "memory" };
  if (method === "GET" && (resolved === "/contexts" || resolved === "/tools")) return { items: [] };
  const match = /^\/(contexts|tools)\/([^/]+)$/.exec(resolved);
  if (method === "GET" && match) {
    const [, collection, id] = match;
    const kind = collection === "contexts" ? "context" : "tool";
    if (!UUID.test(id))
      throw new ApiError(422, {
        error: "invalid_request",
        message: "Request validation failed.",
        details: { errors: [{ loc: ["path", `${kind}_id`], message: "Input should be a UUID" }] },
      });
    if (id !== KNOWN)
      throw new ApiError(404, {
        error: `${kind}_not_found`,
        message: `${kind === "context" ? "Context" : "Tool"} '${id}' does not exist.`,
        details: {},
      });
  }
  throw new ApiError(404, { error: "not_found", message: "Not Found", details: {} });
}

beforeEach(() => {
  vi.mocked(request).mockImplementation(async (method, path) => fakeServer(method, path) as never);
});
afterEach(() => {
  cleanup();
  vi.mocked(request).mockReset();
});

function open(url: string) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={qc}>
      <RouterProvider
        router={createMemoryRouter(
          [{ path: "*", element: <App />, errorElement: <RouteError /> }],
          {
            initialEntries: [url],
          },
        )}
      />
    </QueryClientProvider>,
  );
}

function requestedPaths(): string[] {
  return vi.mocked(request).mock.calls.map((call) => call[1]);
}

test("an encoded slash in a Context id cannot reach another API path", async () => {
  open("/contexts/..%2Ftools");
  expect(await screen.findByText("Context not found")).toBeTruthy();
  expect(screen.queryByText(/Sidewit stopped/)).toBeNull();
  expect(requestedPaths()).not.toContain("/contexts/../tools");
  for (const path of requestedPaths())
    expect(new URL("/api/web/v1" + path, "http://x").pathname).not.toBe("/api/web/v1/tools");
});

test("an encoded slash in a Tool id cannot reach another API path", async () => {
  open("/tools/..%2Fcontexts");
  expect(await screen.findByText("Tool not found")).toBeTruthy();
  expect(screen.queryByText(/Sidewit stopped/)).toBeNull();
  expect(requestedPaths()).not.toContain("/tools/../contexts");
});

test.each([["/contexts/%2E%2E"], ["/contexts/."]])(
  "dot-segment id %s shows not found",
  async (url) => {
    open(url);
    expect(await screen.findByText("Context not found")).toBeTruthy();
  },
);

test("ids are encoded as one path segment", async () => {
  open("/contexts/a%20b%3Fc%23d");
  expect(await screen.findByText("Context not found")).toBeTruthy();
  expect(requestedPaths()).toContain("/contexts/a%20b%3Fc%23d");
});

test("a malformed id the server rejects shows not found", async () => {
  open("/tools/not-a-uuid");
  expect(await screen.findByText("Tool not found")).toBeTruthy();
  expect(screen.getByText("Tool 'not-a-uuid' does not exist.")).toBeTruthy();
});

test("an unknown id shows not found", async () => {
  open("/contexts/00000000-0000-4000-8000-000000000002");
  expect(await screen.findByText("Context not found")).toBeTruthy();
  expect(
    screen.getByText("Context '00000000-0000-4000-8000-000000000002' does not exist."),
  ).toBeTruthy();
});

test("only a missing record counts as not found, not any 404", () => {
  const missing = new ApiError(404, { error: "tool_not_found", message: "", details: {} });
  const proxy = new ApiError(404, { error: "invalid_response", message: "", details: {} });
  const route = new ApiError(404, { error: "not_found", message: "", details: {} });
  expect(isNotFound(missing)).toBe(true);
  expect(isNotFound(proxy)).toBe(false);
  expect(isNotFound(route)).toBe(false);
});
