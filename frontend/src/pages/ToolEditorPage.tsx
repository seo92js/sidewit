import { type UseQueryResult, useQuery } from "@tanstack/react-query";
import { Plus, RotateCcw, Save, Trash2 } from "lucide-react";
import { useEffect, useMemo, useRef, useState } from "react";
import { Link, useNavigate, useParams, useSearchParams } from "react-router";
import {
  useContexts,
  useCreateTool,
  useDeleteTool,
  useTool,
  useToolDraft,
  useUpdateTool,
  useSetToolEnabled,
  useRefreshContract,
  validate,
} from "@/api/queries";
import type { MetricBinding, Tool, ToolDraft } from "@/api/types";
import {
  ErrorAlert,
  isNotFound,
  isVersionConflict,
  JsonBlock,
  Loading,
  SectionTitle,
  splitQueryError,
  ValidationPanel,
} from "@/components/app/common";
import { LazySqlEditor } from "@/components/app/LazySqlEditor";
import { NativeSelect } from "@/components/app/NativeSelect";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import { placeholders } from "./tool/placeholders";
import { SavedToolStatus } from "./tool/SavedToolStatus";
import { UnsavedChangesGuard } from "@/components/app/UnsavedChangesGuard";
import { InvokePanel } from "./tool/InvokePanel";
import { InputsTable } from "./tool/InputsTable";
import {
  canonicalSchema,
  duplicateNames,
  newRow,
  type ParamRow,
  rowsFromSchema,
  schemaFromRows,
  unusedInputName,
} from "./tool/paramRows";

const NAME_PATTERN = /^[a-z][a-z0-9_]{0,63}$/;

interface FormState {
  name: string;
  contextId: string;
  description: string;
  rows: ParamRow[];
  statement: string;
  sourceGenerationId: string | null;
  sourceStepId: string | null;
  exampleArguments: Record<string, unknown>;
  metricBinding: MetricBinding | null;
}

function formOf(source: Tool | ToolDraft): FormState {
  return {
    name: source.name ?? "",
    contextId: source.context_id,
    description: source.description,
    rows: rowsFromSchema(source.input_schema),
    statement: source.operation.statement,
    sourceGenerationId: source.source_generation_id,
    sourceStepId: source.source_step_id ?? null,
    exampleArguments: "example_arguments" in source ? source.example_arguments : {},
    metricBinding: source.metric_binding ?? null,
  };
}

function emptyForm(contextId: string): FormState {
  return {
    name: "",
    contextId,
    description: "",
    rows: [],
    statement: "",
    sourceGenerationId: null,
    sourceStepId: null,
    exampleArguments: {},
    metricBinding: null,
  };
}

function useDebounced<T>(value: T, ms: number): T {
  const [debounced, setDebounced] = useState(value);
  useEffect(() => {
    const timer = setTimeout(() => setDebounced(value), ms);
    return () => clearTimeout(timer);
  }, [value, ms]);
  return debounced;
}

export default function ToolEditorPage() {
  const { id } = useParams();
  const [search] = useSearchParams();
  const generationId = id ? undefined : (search.get("generation") ?? undefined);
  const tool = useTool(id);
  const stepId = id ? undefined : (search.get("step") ?? undefined);
  const draft = useToolDraft(generationId, stepId);
  const contexts = useContexts();

  const toolError = splitQueryError(tool);
  const draftError = splitQueryError(draft);
  const contextsError = splitQueryError(contexts);
  if (tool.isLoading || draft.isLoading || contexts.isLoading) return <Loading />;
  if (toolError.blocking)
    return (
      <ErrorAlert
        error={toolError.blocking}
        title={isNotFound(toolError.blocking) ? "Tool not found" : `Could not load tool ${id}`}
      />
    );
  if (contextsError.blocking)
    return <ErrorAlert error={contextsError.blocking} title="Could not load contexts" />;
  // No form in its place: the draft may still arrive, and would replace what was typed.
  if (draftError.blocking)
    return (
      <ErrorAlert
        error={draftError.blocking}
        title="Could not create a draft from this generation"
        action={
          <div className="flex flex-wrap gap-2">
            <Button size="sm" variant="outline" onClick={() => draft.refetch()}>
              Try again
            </Button>
            <Button asChild size="sm" variant="outline">
              <Link to="/tools/new">Start with an empty Tool</Link>
            </Button>
          </div>
        }
      />
    );

  return (
    <div className="space-y-4">
      <div className="text-sm text-muted-foreground">
        <Link className="hover:underline" to="/tools">
          Tools
        </Link>{" "}
        / {tool.data ? <span className="font-mono">{tool.data.name}</span> : "New tool"}
      </div>
      <ErrorAlert
        error={toolError.notice}
        title="Could not refresh tool; your edits are preserved"
      />
      <ErrorAlert
        error={contextsError.notice}
        title="Could not refresh contexts; your edits are preserved"
      />
      {draft.data && (
        <Alert>
          <AlertTitle>
            Draft from generation {draft.data.source_generation_id.slice(0, 8)}
            {draft.data.source_step_id && ` · ${draft.data.source_step_id}`}
          </AlertTitle>
          <AlertDescription>
            Draft material only — review the name, description, inputs and SQL. It is validated
            again against the current context when you save.
          </AlertDescription>
        </Alert>
      )}
      <ToolForm
        key={tool.data?.id ?? `${generationId ?? "blank"}:${stepId ?? ""}`}
        savedQuery={tool}
        draft={draft.data}
      />
    </div>
  );
}

function ToolForm({
  savedQuery,
  draft,
}: {
  savedQuery: Pick<UseQueryResult<Tool>, "data" | "isFetching" | "refetch">;
  draft: ToolDraft | undefined;
}) {
  const saved = savedQuery.data;
  const navigate = useNavigate();
  const contexts = useContexts();
  const create = useCreateTool();
  const update = useUpdateTool(saved?.id ?? "");
  const remove = useDeleteTool();
  const activation = useSetToolEnabled(saved?.id ?? "");
  const refresh = useRefreshContract(saved?.id ?? "");
  const [reloading, setReloading] = useState(false);
  const busy =
    reloading ||
    create.isPending ||
    update.isPending ||
    refresh.isPending ||
    remove.isPending ||
    activation.isPending;
  const allowedNavigation = useRef<string | null>(null);
  const goAfterWrite = (path: string, state?: object) => {
    allowedNavigation.current = path;
    navigate(path, { replace: true, state });
  };
  const source = saved ?? draft;
  const firstContext = contexts.data?.[0]?.id ?? "";
  const initial = useMemo(
    () => (source ? formOf(source) : emptyForm(firstContext)),
    [source, firstContext],
  );
  // A refetch never discards edits. Their original version remains the write precondition.
  const [edits, setEdits] = useState<{ form: FormState; version?: number } | null>(null);
  const form = edits?.form ?? initial;
  const remoteChanged = !!saved && !!edits && edits.version !== saved.version;
  const refused = [
    isVersionConflict(update.error) && update.variables?.expected_version,
    isVersionConflict(activation.error) && activation.variables?.expected_version,
    isVersionConflict(refresh.error) && refresh.variables,
  ];
  // Also if the server refused the version shown, and reading the newer one failed.
  const outdated = remoteChanged || (!!saved && refused.includes(saved.version));
  /** Back to the saved Tool: no edit and no message about one is left. */
  const discard = () => {
    setEdits(null);
    update.reset();
    refresh.reset();
    activation.reset();
  };
  const set = (patch: Partial<FormState>) => {
    if (busy) return;
    setEdits((latest) => {
      const { form, version } = latest ?? { form: initial, version: saved?.version };
      return { form: { ...form, ...patch }, version };
    });
  };
  // Metric-bound: SQL and input names/types are owned by the contract.
  const bound = !!form.metricBinding;

  const inputSchema = useMemo(() => schemaFromRows(form.rows), [form.rows]);
  const payload = useMemo(
    () => ({
      context_id: form.contextId,
      operation: { type: "sql" as const, statement: form.statement },
      input_schema: inputSchema,
      metric_binding: form.metricBinding,
    }),
    [form.contextId, form.statement, inputSchema, form.metricBinding],
  );
  const debounced = useDebounced(payload, 400);
  const context = contexts.data?.find((c) => c.id === form.contextId);
  const validation = useQuery({
    queryKey: ["validate", debounced, context?.version],
    queryFn: () => validate(debounced),
    enabled:
      !!context && debounced.context_id === context.id && !!debounced.operation.statement.trim(),
    placeholderData: (previous) => previous,
  });
  const validationCurrent =
    !!context &&
    debounced === payload &&
    validation.isSuccess &&
    !validation.isPlaceholderData &&
    !validation.isFetching;

  const used = placeholders(form.statement);
  const declared = form.rows.map((r) => r.name);
  const missing = used.filter((p) => !declared.includes(p));
  const nameValid = NAME_PATTERN.test(form.name);
  const duplicates = duplicateNames(form.rows);
  // Reordering optional inputs changes nothing the server keeps.
  const dirty =
    !saved ||
    duplicates.length > 0 ||
    JSON.stringify({
      name: form.name,
      description: form.description.trim(),
      inputSchema: canonicalSchema(inputSchema),
      statement: form.statement,
    }) !==
      JSON.stringify({
        name: saved.name,
        description: saved.description,
        inputSchema: canonicalSchema(saved.input_schema),
        statement: saved.operation.statement,
      });
  const canSave =
    nameValid &&
    duplicates.length === 0 &&
    !!form.description.trim() &&
    !!form.contextId &&
    !outdated &&
    validationCurrent &&
    !!validation.data?.valid &&
    dirty;
  const saveError = saved ? update.error : create.error;

  const save = () => {
    if (!canSave || busy) return;
    const body = {
      description: form.description.trim(),
      input_schema: inputSchema,
      operation: { type: "sql" as const, statement: form.statement },
    };
    if (saved) {
      update.mutate(
        { ...body, name: form.name, expected_version: edits?.version ?? saved.version },
        { onSuccess: () => setEdits(null) },
      );
    } else {
      create.mutate(
        {
          ...body,
          context_id: form.contextId,
          name: form.name,
          source_generation_id: form.sourceGenerationId,
          source_step_id: form.sourceStepId,
          metric_binding: form.metricBinding,
        },
        {
          onSuccess: (tool) =>
            goAfterWrite(`/tools/${encodeURIComponent(tool.id)}`, {
              exampleArguments: form.exampleArguments,
            }),
        },
      );
    }
  };

  const setRow = (index: number, patch: Partial<ParamRow>) =>
    set({ rows: form.rows.map((r, i) => (i === index ? { ...r, ...patch } : r)) });
  const moveRow = (index: number, delta: number) => {
    const rows = [...form.rows];
    const [row] = rows.splice(index, 1);
    rows.splice(index + delta, 0, row);
    set({ rows });
  };

  const hasUnsavedEdits = saved
    ? dirty
    : !!(form.name || form.description || form.statement || form.rows.length);
  return (
    <>
      <UnsavedChangesGuard
        dirty={hasUnsavedEdits}
        busy={busy}
        description="Your unsaved Tool name, description, inputs and SQL will be discarded."
        allowNavigation={(path) => allowedNavigation.current === path}
      />
      {busy && (
        <p role="status" className="text-sm text-muted-foreground">
          {reloading
            ? "Reloading Tool…"
            : refresh.isPending
              ? "Rebuilding from contract…"
              : remove.isPending
                ? "Deleting Tool…"
                : "Saving Tool…"}{" "}
          Editing is temporarily locked.
        </p>
      )}
      <div className="grid gap-5 xl:grid-cols-[3fr_2fr]">
        <fieldset
          disabled={busy}
          aria-label="Tool editor"
          aria-busy={busy}
          className="min-w-0 space-y-4"
        >
          {saved && (
            <SavedToolStatus
              tool={saved}
              activationError={activation.error}
              activating={activation.isPending}
              onToggle={() => {
                if (dirty || busy) return;
                activation.mutate(
                  { expected_version: saved.version, enabled: !saved.enabled },
                  { onSuccess: discard },
                );
              }}
              currentContextVersion={context?.version}
              dirty={dirty}
              busy={busy}
              rebuilding={refresh.isPending}
              rebuildError={refresh.error}
              onRebuild={() => {
                if (!busy && !dirty) refresh.mutate(saved.version, { onSuccess: discard });
              }}
            />
          )}
          {remoteChanged && (
            <Alert>
              <AlertTitle>Tool changed on the server</AlertTitle>
              <AlertDescription>
                Your edits are preserved. Reset to the latest version before saving again.
              </AlertDescription>
            </Alert>
          )}
          {form.metricBinding && (
            <Alert>
              <AlertTitle>Bound to metric {form.metricBinding.metric_id}</AlertTitle>
              <AlertDescription>
                The SQL and the input names and types come from this contract and are read-only.
                Change the contract in the Context, then rebuild the Tool from it. Descriptions and
                allowed values stay editable.
              </AlertDescription>
            </Alert>
          )}

          <div className="grid gap-3 sm:grid-cols-2">
            <div className="space-y-1">
              <Label htmlFor="tool-name" className="text-xs">
                Name
              </Label>
              <Input
                id="tool-name"
                className="font-mono"
                value={form.name}
                onChange={(e) => set({ name: e.target.value })}
                placeholder="regional_revenue"
              />
              {form.name && !nameValid && (
                <p className="text-xs text-destructive">
                  snake_case: lowercase letters, digits and “_”, starting with a letter (max 64).
                </p>
              )}
              {saved && (
                <p className="text-xs text-muted-foreground">
                  Renaming keeps this Tool’s ID and API address unchanged.
                </p>
              )}
            </div>
            <div className="space-y-1">
              <Label htmlFor="tool-context" className="text-xs">
                Context
              </Label>
              {saved ? (
                <div className="flex h-8 items-center gap-2 text-sm">
                  {context?.name ?? saved.context_id}
                  <span className="font-mono text-xs text-muted-foreground">
                    v{context?.version}
                  </span>
                </div>
              ) : (
                <NativeSelect
                  id="tool-context"
                  className="w-full"
                  value={form.contextId}
                  onChange={(e) => set({ contextId: e.target.value })}
                >
                  {contexts.data?.map((c) => (
                    <option key={c.id} value={c.id}>
                      {c.name} (v{c.version})
                    </option>
                  ))}
                </NativeSelect>
              )}
            </div>
          </div>
          <div className="space-y-1">
            <Label htmlFor="tool-description" className="text-xs">
              Description
            </Label>
            <Textarea
              id="tool-description"
              rows={2}
              value={form.description}
              onChange={(e) => set({ description: e.target.value })}
              placeholder="What this tool returns, for humans and for future tool calling."
            />
          </div>

          <div>
            <SectionTitle
              action={
                !bound &&
                missing.length > 0 && (
                  <Button
                    variant="outline"
                    size="xs"
                    onClick={() =>
                      set({
                        rows: [...form.rows, ...missing.map(newRow)],
                      })
                    }
                  >
                    <Plus /> Add inputs for {missing.map((m) => `:${m}`).join(", ")}
                  </Button>
                )
              }
            >
              Inputs (input_schema)
            </SectionTitle>
            <div className="mb-2 space-y-1 text-xs text-muted-foreground">
              <p>
                Each input must appear in the SQL as <code>:name</code>. An optional input takes its
                default when omitted. Without a default it is bound as NULL, so use it only inside a
                guard written as its own AND condition:{" "}
                <code>(CAST(:name AS text) IS NULL OR column = :name)</code>.
              </p>
              <p>
                A list input binds an array: compare it with <code>column = ANY(:name)</code> or{" "}
                <code>column &lt;&gt; ALL(:name)</code>.
              </p>
            </div>
            <InputsTable
              rows={form.rows}
              bound={bound}
              onChange={setRow}
              onMove={moveRow}
              onRemove={(index) => set({ rows: form.rows.filter((_, i) => i !== index) })}
            />
            {duplicates.length > 0 && (
              <p role="alert" className="mt-1 text-xs text-destructive">
                Input names must be unique: {duplicates.join(", ")}. Rename or remove the repeated
                row before saving.
              </p>
            )}
            <Button
              variant="ghost"
              size="xs"
              className="mt-1"
              disabled={bound}
              onClick={() =>
                set({
                  rows: [...form.rows, newRow(unusedInputName(form.rows))],
                })
              }
            >
              <Plus /> Add input
            </Button>
          </div>

          <div>
            <SectionTitle>SQL statement</SectionTitle>
            <LazySqlEditor
              value={form.statement}
              onChange={bound || busy ? undefined : (statement) => set({ statement })}
              readOnly={bound || busy}
              height={240}
            />
            <p className="mt-1 text-xs text-muted-foreground">
              Placeholders found: {used.length ? used.map((p) => `:${p}`).join(", ") : "none"}
            </p>
          </div>

          <div className="space-y-2">
            {!form.statement.trim() ? (
              <p className="text-xs text-muted-foreground">Write a statement to validate it.</p>
            ) : !context ? (
              <p className="text-xs text-muted-foreground">
                Select an available context to validate.
              </p>
            ) : validation.error ? (
              <ErrorAlert error={validation.error} title="Validation request failed" />
            ) : validationCurrent && validation.data ? (
              <ValidationPanel
                result={validation.data}
                label={validation.data.valid ? "Tool validated" : "Tool validation failed"}
              />
            ) : (
              <Loading label="Validating…" />
            )}
            <p className="text-xs text-muted-foreground">
              Tool validation uses the default policy: relative time functions such as{" "}
              <code>NOW()</code> are allowed in tools. This is not a Generate-compatibility check.
            </p>
          </div>

          <ErrorAlert error={saveError} resource="Tool" title="Could not save tool" />
          {outdated && (
            <>
              <p className="text-sm">Your edits are preserved. Copy them before reloading.</p>
              <Button
                variant="outline"
                disabled={savedQuery.isFetching}
                onClick={async () => {
                  setReloading(true);
                  try {
                    const latest = await savedQuery.refetch();
                    if (latest.isSuccess) discard();
                  } finally {
                    setReloading(false);
                  }
                }}
              >
                Reload latest (discards your edits)
              </Button>
            </>
          )}
          <ErrorAlert error={remove.error} resource="Tool" title="Could not delete tool" />
          <div className="flex flex-wrap gap-2">
            <Button onClick={save} disabled={!canSave || create.isPending || update.isPending}>
              <Save />{" "}
              {saved ? (dirty ? `Save as v${saved.version + 1}` : "No changes") : "Save tool"}
            </Button>
            {saved && dirty && (
              <Button variant="ghost" onClick={discard}>
                <RotateCcw /> Discard
              </Button>
            )}
            {saved && (
              <Button
                variant="destructive"
                disabled={remove.isPending}
                onClick={() =>
                  confirm(`Delete tool "${saved.name}"?`) &&
                  remove.mutate(saved.id, { onSuccess: () => goAfterWrite("/tools") })
                }
              >
                <Trash2 /> Delete
              </Button>
            )}
          </div>
          <details className="text-xs">
            <summary className="cursor-pointer text-muted-foreground">input_schema JSON</summary>
            <JsonBlock value={inputSchema} />
          </details>
        </fieldset>

        <div className="min-w-0">
          {saved ? (
            <InvokePanel tool={saved} dirty={dirty} busy={busy} />
          ) : (
            <Card>
              <CardContent className="pt-6 text-sm text-muted-foreground">
                Save the tool to invoke it.
              </CardContent>
            </Card>
          )}
        </div>
      </div>
    </>
  );
}
