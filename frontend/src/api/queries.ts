import { type QueryClient, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { ApiError, request } from "./client";
import type {
  Context,
  ContextCreate,
  ContextUpdate,
  ContextUpdateResult,
  GenerateRequest,
  GenerateResponse,
  GenerationDetail,
  Health,
  ImportDdlResult,
  ImportDdlRequest,
  InvokeResult,
  ListResponse,
  Tool,
  ToolCreate,
  ToolDraft,
  ToolUpdate,
  ValidateRequest,
  ValidationResult,
} from "./types";

const keys = {
  health: ["health"] as const,
  contexts: ["contexts"] as const,
  context: (id: string) => ["contexts", id] as const,
  tools: ["tools"] as const,
  tool: (id: string) => ["tools", id] as const,
  generation: (id: string) => ["generations", id] as const,
};

function isHealth(value: unknown): value is Health {
  const health = value as Partial<Health> | null;
  return typeof health?.status === "string" && typeof health.storage === "string";
}

/** An unhealthy API answers 503 with a health body; anything else is unreachable. */
function fetchHealth(): Promise<Health> {
  return request<Health>("GET", "/health", undefined, {
    answerStatuses: [503],
    isValid: isHealth,
  });
}

export function useHealth() {
  return useQuery({
    queryKey: keys.health,
    queryFn: fetchHealth,
    refetchInterval: 30_000,
  });
}

// Contexts ---------------------------------------------------------------------------

/**
 * The Context list feeds pickers and summaries (names, versions, counts, metric ids), so a
 * number the browser cannot keep exactly in one Context must not hide every Context. Editing
 * loads the Context itself (`useContextDetail`), which still refuses such numbers.
 */
export function useContexts() {
  return useQuery({
    queryKey: keys.contexts,
    queryFn: async () =>
      (
        await request<ListResponse<Context>>("GET", "/contexts", undefined, {
          inexactNumbers: true,
        })
      ).items,
  });
}

export function useContextDetail(id: string | undefined) {
  return useQuery({
    queryKey: keys.context(id ?? ""),
    queryFn: () => request<Context>("GET", `/contexts/${id}`),
    enabled: !!id,
  });
}

export function useCreateContext() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: ContextCreate) => request<Context>("POST", "/contexts", body),
    onSuccess: () => qc.invalidateQueries({ queryKey: keys.contexts, exact: true }),
  });
}

export function useUpdateContext(id: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: ContextUpdate) =>
      request<ContextUpdateResult>("PUT", `/contexts/${id}`, body),
    onSuccess: (result) => {
      qc.setQueryData(keys.context(id), result.context);
      qc.invalidateQueries({ queryKey: keys.contexts, exact: true });
      // Saving revalidates the context's tools, so their details change too.
      qc.invalidateQueries({ queryKey: keys.tools });
    },
  });
}

export function useDeleteContext() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => request<void>("DELETE", `/contexts/${id}`),
    // Not returned: navigation must not wait for the list refetch. Refetching the deleted
    // detail would only 404.
    onSuccess: (_, id) => {
      qc.removeQueries({ queryKey: keys.context(id), exact: true });
      qc.invalidateQueries({ queryKey: keys.contexts, exact: true });
    },
  });
}

export function useImportDdl(id: string) {
  return useMutation({
    mutationFn: (body: ImportDdlRequest) =>
      request<ImportDdlResult>("POST", `/contexts/${id}/import-ddl`, body),
  });
}

// Generate ---------------------------------------------------------------------------

function refreshContext(qc: QueryClient, id: string) {
  return Promise.all([
    qc.invalidateQueries({ queryKey: keys.contexts, exact: true }),
    qc.invalidateQueries({ queryKey: keys.context(id), exact: true }),
  ]);
}

const CONTEXT_STATE_ERRORS = new Set(["context_changed", "context_not_found"]);

export function useGenerate() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: GenerateRequest) => request<GenerateResponse>("POST", "/generate", body),
    // The response's context_version is authoritative; refresh a stale cached Context.
    onSuccess: (result, body) => {
      const cached = qc
        .getQueryData<Context[]>(keys.contexts)
        ?.find((c) => c.id === body.context_id);
      const detail = qc.getQueryData<Context>(keys.context(body.context_id));
      if (
        cached?.version !== result.context_version ||
        (detail && detail.version !== result.context_version)
      ) {
        void refreshContext(qc, body.context_id);
      }
    },
    onError: (error, body) => {
      if (error instanceof ApiError && CONTEXT_STATE_ERRORS.has(error.error)) {
        void refreshContext(qc, body.context_id);
      }
    },
  });
}

export function useGeneration(id: string | undefined) {
  return useQuery({
    queryKey: keys.generation(id ?? ""),
    queryFn: () => request<GenerationDetail>("GET", `/generations/${id}`),
    enabled: !!id,
  });
}

// Tools ------------------------------------------------------------------------------

export function useTools() {
  return useQuery({
    queryKey: keys.tools,
    queryFn: async () => (await request<ListResponse<Tool>>("GET", "/tools")).items,
  });
}

export function useTool(id: string | undefined) {
  return useQuery({
    queryKey: keys.tool(id ?? ""),
    queryFn: () => request<Tool>("GET", `/tools/${id}`),
    enabled: !!id,
  });
}

export function useToolDraft(generationId: string | undefined, stepId?: string) {
  return useQuery({
    queryKey: ["tool-draft", generationId, stepId],
    queryFn: () =>
      request<ToolDraft>("POST", "/tools/draft", {
        generation_id: generationId,
        ...(stepId ? { step_id: stepId } : {}),
      }),
    enabled: !!generationId,
    staleTime: Infinity,
    retry: false,
  });
}

function storeWrittenTool(qc: QueryClient, tool: Tool) {
  qc.setQueryData(keys.tool(tool.id), tool);
  return qc.invalidateQueries({ queryKey: keys.tools, exact: true });
}

/** A failed write may still have committed: read back without retrying or touching edits. */
function readBackTool(qc: QueryClient, id: string) {
  return Promise.all([
    qc.invalidateQueries({ queryKey: keys.tool(id), exact: true }),
    qc.invalidateQueries({ queryKey: keys.tools, exact: true }),
  ]);
}

export function useCreateTool() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: ToolCreate) => request<Tool>("POST", "/tools", body),
    onSuccess: (tool) => {
      void storeWrittenTool(qc, tool);
    },
  });
}

export function useUpdateTool(id: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: ToolUpdate) => request<Tool>("PUT", `/tools/${id}`, body),
    onError: () => readBackTool(qc, id),
    onSuccess: (tool) => {
      void storeWrittenTool(qc, tool);
    },
  });
}

export function useSetToolEnabled(id: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: { expected_version: number; enabled: boolean }) =>
      request<Tool>("PATCH", `/tools/${id}`, body),
    onError: () => readBackTool(qc, id),
    // Stays pending until the list shows the new availability.
    onSuccess: (tool) => storeWrittenTool(qc, tool),
  });
}

export function useDeleteTool() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => request<void>("DELETE", `/tools/${id}`),
    // As for contexts: drop the deleted detail instead of refetching it, and do not wait.
    onSuccess: (_, id) => {
      qc.removeQueries({ queryKey: keys.tool(id), exact: true });
      qc.invalidateQueries({ queryKey: keys.tools, exact: true });
    },
  });
}

/** Rebuild a metric-bound Tool's SQL and inputs from its current contract. */
export function useRefreshContract(id: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (expected_version: number) =>
      request<Tool>("POST", `/tools/${id}/refresh-contract`, { expected_version }),
    onError: () => readBackTool(qc, id),
    onSuccess: (tool) => {
      void storeWrittenTool(qc, tool);
    },
  });
}

export function useInvokeTool(id: string, expectedVersion: number) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (args: Record<string, unknown>) =>
      request<InvokeResult>("POST", `/tools/${id}/invoke`, {
        arguments: args,
        expected_version: expectedVersion,
      }),
    // Invoke may revalidate a stale tool, which changes its status.
    onSettled: () => qc.invalidateQueries({ queryKey: keys.tool(id) }),
  });
}

/** Dry-run validation (DEFAULT policy). Not a Generate-compatibility check. */
export function validate(body: ValidateRequest) {
  return request<ValidationResult>("POST", "/validate", body);
}
