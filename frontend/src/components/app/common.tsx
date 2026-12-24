import { AlertCircle, Check, Copy, Loader2 } from "lucide-react";
import { useEffect, useRef, useState, type ReactNode } from "react";

import { ApiError } from "@/api/client";
import type { Issue, ValidationResult } from "@/api/types";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import { Textarea } from "@/components/ui/textarea";
import { cn } from "cn";

export function Loading({ label = "Loading…" }: { label?: string }) {
  return (
    <div className="flex items-center gap-2 p-4 text-sm text-muted-foreground">
      <Loader2 className="size-4 animate-spin" /> {label}
    </div>
  );
}

export function Empty({ children }: { children: ReactNode }) {
  return (
    <div className="rounded-md border border-dashed p-6 text-center text-sm text-muted-foreground">
      {children}
    </div>
  );
}

export function IssueList({
  issues,
  tone = "error",
}: {
  issues: Issue[];
  tone?: "error" | "warning";
}) {
  if (!issues.length) return null;
  return (
    <ul className="space-y-1 text-sm">
      {issues.map((issue, i) => (
        <li key={i} className="flex flex-wrap items-baseline gap-2">
          <code
            className={cn(
              "rounded px-1.5 py-0.5 font-mono text-xs",
              tone === "error"
                ? "bg-destructive/10 text-destructive"
                : "bg-amber-100 text-amber-900",
            )}
          >
            {issue.code}
          </code>
          <span>{issue.message}</span>
          {issue.ref && (
            <code className="font-mono text-xs text-muted-foreground">{issue.ref}</code>
          )}
        </li>
      ))}
    </ul>
  );
}

export type ErrorResource = "Context" | "Tool";

const ERROR_HINTS: Record<string, string | ((resource: ErrorResource | undefined) => string)> = {
  version_conflict: (resource) =>
    `${resource ? `This ${resource}` : "The server"} has a newer saved version than the one you loaded. Reload the latest version, then try again.`,
  unauthorized: "Check the API credentials configured for this request.",
  admin_session_required: "Sign in again to continue; your editor contents are preserved.",
  network_error: "Check that the API is running.",
  llm_not_configured:
    "Configure SIDEWIT_LLM_PROVIDER, SIDEWIT_LLM_MODEL and the provider API key (or SIDEWIT_OPENAI_BASE_URL) on the server.",
  tool_changed: "The selected Tool changed during selection. Submit the question again.",
  context_changed: "The Context changed. Generate a new request using the current Context.",
  tool_invalid: "Review the saved Tool in Tools and fix or rebuild its contract before retrying.",
  invalid_tool_arguments:
    "The selected Tool's arguments failed validation. Clarify the question or review its input contract.",
  invalid_tool_selection:
    "The model returned an invalid Tool selection. Try again or clarify the question.",
  context_has_tools: "Delete the tools that use this context first.",
};

function errorHint(error: unknown, resource?: ErrorResource): string | null {
  if (!(error instanceof ApiError)) return null;
  const hint = ERROR_HINTS[error.error];
  return typeof hint === "function" ? hint(resource) : (hint ?? null);
}

/** A missing record (`context_not_found`, ...), not any 404: a proxy's HTML 404 or an API
 * without the route is a different problem. */
export function isNotFound(error: unknown): boolean {
  return error instanceof ApiError && error.status === 404 && error.error.endsWith("_not_found");
}

/** Someone else saved a newer version; other conflicts (a taken name) keep the loaded one. */
export function isVersionConflict(error: unknown): boolean {
  return error instanceof ApiError && error.error === "version_conflict";
}

/** An error blocks the view only before data exists; afterwards it is a notice. */
export function splitQueryError({ data, error }: { data: unknown; error: unknown }): {
  blocking: unknown;
  notice: unknown;
} {
  return data === undefined
    ? { blocking: error ?? null, notice: null }
    : { blocking: null, notice: error ?? null };
}

/** Renders any API error, including the issue lists carried in `details`. */
export function ErrorAlert({
  error,
  title,
  action,
  issues: shownIssues,
  resource,
}: {
  error: unknown;
  title?: string;
  action?: ReactNode;
  /** Replaces the error's own issue list, e.g. when some issues are shown elsewhere. */
  issues?: Issue[];
  resource?: ErrorResource;
}) {
  if (!error) return null;
  const apiError = error instanceof ApiError ? error : null;
  const hint = errorHint(error, resource);
  const issues =
    shownIssues ??
    (apiError ? [...apiError.issues("validation_errors"), ...apiError.issues("errors")] : []);
  const requestErrors =
    apiError?.error === "invalid_request"
      ? (apiError.details.errors as { loc: (string | number)[]; message: string }[] | undefined)
      : undefined;
  const tools = apiError?.details.tools as string[] | undefined;
  return (
    <Alert variant="destructive">
      <AlertCircle />
      <AlertTitle>
        {title ?? "Request failed"}
        {apiError && (
          <code className="ml-2 font-mono text-xs">
            {apiError.status || ""} {apiError.error}
          </code>
        )}
      </AlertTitle>
      <AlertDescription className="space-y-2">
        <p>{error instanceof Error ? error.message : String(error)}</p>
        {hint && <p className="text-muted-foreground">{hint}</p>}
        {issues.length > 0 && <IssueList issues={issues} />}
        {requestErrors && (
          <ul className="list-disc pl-5 text-sm">
            {requestErrors.map((e, i) => (
              <li key={i}>
                <code className="font-mono text-xs">
                  {e.loc.filter((l) => l !== "body").join(".")}
                </code>
                : {e.message}
              </li>
            ))}
          </ul>
        )}
        {tools && <p>Tools: {tools.join(", ")}</p>}
        {action}
      </AlertDescription>
    </Alert>
  );
}

export function ValidationPanel({ result, label }: { result: ValidationResult; label: string }) {
  return (
    <div className="space-y-2 rounded-md border p-3">
      <div className="flex flex-wrap items-center gap-2 text-sm">
        {result.valid ? (
          <Badge className="bg-emerald-600 text-white">✓ {label}</Badge>
        ) : (
          <Badge variant="destructive">✗ {label}</Badge>
        )}
      </div>
      <IssueList issues={result.errors} />
      {result.warnings.length > 0 && (
        <div>
          <div className="mb-1 text-xs font-medium text-amber-900">Warnings</div>
          <IssueList issues={result.warnings} tone="warning" />
        </div>
      )}
      <details className="text-xs text-muted-foreground">
        <summary className="cursor-pointer">Validation details and limits</summary>
        <div className="mt-2 space-y-2">
          <p className="break-words">Checks: {result.checks.join(", ") || "None"}</p>
          <p className="text-xs text-muted-foreground">
            Structural validation only: syntax, statement policy, resources/fields and the parameter
            contract. SELECT statements can still have side effects. These checks do not establish
            execution safety, access permissions, query cost or business correctness.
          </p>
        </div>
      </details>
    </div>
  );
}

export function CopyButton({ text, label = "Copy" }: { text: string; label?: string }) {
  const [copied, setCopied] = useState(false);
  const [fallback, setFallback] = useState<string | null>(null);
  const timer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  useEffect(() => () => clearTimeout(timer.current), []);
  return (
    <Dialog
      open={fallback !== null}
      onOpenChange={(open) => {
        if (!open) setFallback(null);
      }}
    >
      <DialogTrigger asChild onClick={(event) => event.preventDefault()}>
        <Button
          type="button"
          variant="outline"
          size="sm"
          onClick={async () => {
            clearTimeout(timer.current);
            setCopied(false);
            try {
              await navigator.clipboard.writeText(text);
              setCopied(true);
              timer.current = setTimeout(() => setCopied(false), 1200);
            } catch {
              setFallback(text);
            }
          }}
        >
          {copied ? <Check /> : <Copy />} {copied ? "Copied" : label}
        </Button>
      </DialogTrigger>
      <DialogContent className="sm:max-w-xl">
        <DialogHeader>
          <DialogTitle>Copy manually</DialogTitle>
          <DialogDescription>
            Clipboard access failed. Select the text below and press ⌘/Ctrl+C, or use your device's
            copy menu.
          </DialogDescription>
        </DialogHeader>
        <Textarea
          aria-label={`Text to copy: ${label}`}
          readOnly
          rows={10}
          className="font-mono text-xs"
          value={fallback ?? ""}
          onFocus={(event) => event.currentTarget.select()}
        />
      </DialogContent>
    </Dialog>
  );
}

export function JsonBlock({ value }: { value: unknown }) {
  return (
    <pre className="max-h-80 overflow-auto rounded-md border bg-muted/40 p-3 font-mono text-xs leading-relaxed">
      {JSON.stringify(value, null, 2)}
    </pre>
  );
}

export function SectionTitle({ children, action }: { children: ReactNode; action?: ReactNode }) {
  return (
    <div className="mb-2 flex items-center justify-between gap-2">
      <h2 className="text-sm font-semibold">{children}</h2>
      {action}
    </div>
  );
}
