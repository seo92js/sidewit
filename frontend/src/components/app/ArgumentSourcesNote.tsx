import type { ArgumentSource } from "@/api/types";

/** Names optional Tool inputs that were not supplied, so reviewers see unapplied filters. */
export function ArgumentSourcesNote({
  sources,
}: {
  sources: Record<string, ArgumentSource> | undefined;
}) {
  const named = (source: ArgumentSource) =>
    Object.entries(sources ?? {})
      .filter(([, s]) => s === source)
      .map(([name]) => name);
  const omitted = named("omitted");
  const defaulted = named("default");
  if (!omitted.length && !defaulted.length) return null;
  return (
    <div role="note" className="space-y-0.5 text-xs">
      {omitted.length > 0 && (
        <p className="text-amber-800">
          Not supplied, bound as NULL (condition not applied):{" "}
          <span className="font-mono">{omitted.join(", ")}</span>
        </p>
      )}
      {defaulted.length > 0 && (
        <p className="text-muted-foreground">
          Default used: <span className="font-mono">{defaulted.join(", ")}</span>
        </p>
      )}
    </div>
  );
}
