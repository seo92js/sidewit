import { parseScalarInput } from "@/lib/scalars";
import { Play } from "lucide-react";
import { useState } from "react";
import { useLocation } from "react-router";
import { ApiError } from "@/api/client";
import { useInvokeTool } from "@/api/queries";
import type { InputProperty, Issue, ScalarValue, Tool } from "@/api/types";
import { ArgumentSourcesNote } from "@/components/app/ArgumentSourcesNote";
import { ErrorAlert, IssueList, ValidationPanel } from "@/components/app/common";
import { NativeSelect } from "@/components/app/NativeSelect";
import { ValueListInput } from "@/components/app/ValueListInput";
import { OperationView } from "@/components/app/OperationView";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Checkbox } from "@/components/ui/checkbox";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { isArrayInput, itemSpec, itemType, orderedInputs, paramType } from "./inputSchema";

// undefined: not entered (omitted for an optional input). "" is a real string value (an enum
// may list it). List inputs hold their elements.
type FieldValue = string | boolean | undefined | ScalarValue[];

function initialValue(prop: InputProperty, required: boolean, example: unknown): FieldValue {
  if (isArrayInput(prop))
    return Array.isArray(example) ? example.map((v) => v as ScalarValue) : undefined;
  if (typeof example === "boolean") return example;
  if (example !== undefined && example !== null) return String(example);
  // A required boolean is a checkbox; an optional one may stay unset.
  return required && itemType(prop) === "boolean" ? false : undefined;
}

/** "cities[1]" belongs to the "cities" input. */
function inputRef(ref: string | null | undefined): string | undefined {
  return ref?.replace(/\[\d+\]$/, "");
}

export function InvokePanel({
  tool,
  dirty,
  busy = false,
}: {
  tool: Tool;
  dirty: boolean;
  busy?: boolean;
}) {
  const location = useLocation();
  const invoke = useInvokeTool(tool.id, tool.version);
  const inputs = orderedInputs(tool.input_schema);
  const example =
    (location.state as { exampleArguments?: Record<string, unknown> } | null)?.exampleArguments ??
    {};
  const [inputErrors, setInputErrors] = useState(() => new Map<string, string>());
  const required = new Set(tool.input_schema.required);
  const [values, setValues] = useState<Record<string, FieldValue>>(() =>
    Object.fromEntries(
      inputs.map((name) => [
        name,
        initialValue(
          tool.input_schema.properties[name],
          required.has(name),
          Object.hasOwn(example, name) ? example[name] : undefined,
        ),
      ]),
    ),
  );

  const [inputSchema, setInputSchema] = useState(tool.input_schema);
  if (inputSchema !== tool.input_schema) {
    // Reconcile before rendering the changed controls, so display and submission use
    // the same values. Preserve compatible inputs, but never reinterpret an old type.
    setInputSchema(tool.input_schema);
    setValues(
      Object.fromEntries(
        inputs.map((name) => {
          const prop = tool.input_schema.properties[name];
          const previous = Object.hasOwn(inputSchema.properties, name)
            ? inputSchema.properties[name]
            : undefined;
          const value = values[name];
          const enumValues = itemSpec(prop).enum;
          const compatible =
            previous &&
            paramType(previous) === paramType(prop) &&
            required.has(name) === inputSchema.required.includes(name) &&
            (!enumValues ||
              (Array.isArray(value)
                ? value.every((v) => enumValues.includes(String(v)))
                : typeof value === "string" && enumValues.includes(value)));
          return [name, compatible ? value : initialValue(prop, required.has(name), undefined)];
        }),
      ),
    );
    setInputErrors(new Map());
  }

  // invalid_arguments issues are shown under their input; only the rest go to the alert.
  // Other errors (e.g. 409 tool_invalid) are shown by the alert as they are.
  const fieldErrors = new Map<string, Issue[]>();
  let otherIssues: Issue[] | undefined;
  if (invoke.error instanceof ApiError && invoke.error.error === "invalid_arguments") {
    otherIssues = [];
    for (const issue of invoke.error.issues("errors")) {
      const input = inputRef(issue.ref);
      if (input && inputs.includes(input)) {
        const issues = fieldErrors.get(input) ?? [];
        issues.push(issue);
        fieldErrors.set(input, issues);
      } else otherIssues.push(issue);
    }
  }
  const allShownPerField = otherIssues?.length === 0 && fieldErrors.size > 0;

  const submit = () => {
    if (!tool.enabled || busy || invoke.isPending) return;
    const args: Record<string, unknown> = {};
    const errors = new Map<string, string>();
    for (const name of inputs) {
      const prop = tool.input_schema.properties[name];
      const type = itemType(prop);
      const raw = values[name];
      if (Array.isArray(raw)) {
        if (raw.length) args[name] = raw;
        else if (required.has(name)) errors.set(name, "Add at least one value.");
        continue;
      }
      // A browser reports an incomplete native input (a partly entered date) as "".
      const control = document.getElementById(`arg-${name}`);
      if (control instanceof HTMLInputElement && control.validity?.badInput) {
        errors.set(name, "Enter a complete, valid value.");
        continue;
      }
      // An optional input left empty is omitted: its default applies, or it is bound as null.
      // An enum choice of "" is a value; only "—" (undefined) leaves an enum input empty.
      const empty =
        raw === undefined ||
        (raw === "" && !itemSpec(prop).enum && (type !== "string" || !required.has(name)));
      if (empty) {
        if (required.has(name)) errors.set(name, "This input is required.");
        continue;
      }
      const parsed = parseScalarInput(String(raw), type);
      if (parsed.error) errors.set(name, parsed.error);
      else args[name] = parsed.value;
    }
    setInputErrors(errors);
    if (errors.size) return;
    invoke.mutate(args);
  };

  return (
    <Card>
      <CardHeader>
        <CardTitle className="text-base">Invoke Tool</CardTitle>
        <p className="text-xs text-muted-foreground">
          Resolves arguments into the saved v{tool.version} operation. No LLM, no SQL execution.
          {dirty && " Unsaved edits are not used."}
        </p>
      </CardHeader>
      <CardContent className="space-y-4">
        {!tool.enabled && (
          <p role="status" className="text-sm text-muted-foreground">
            Enable this Tool before invoking it.
          </p>
        )}
        {inputs.length === 0 && (
          <p className="text-sm text-muted-foreground">This tool has no inputs.</p>
        )}
        {inputs.map((name) => {
          const prop = tool.input_schema.properties[name];
          const type = paramType(prop);
          const scalar = itemType(prop);
          const enumValues = itemSpec(prop).enum;
          const optional = !required.has(name);
          const value = values[name];
          const setValue = (v: FieldValue) => {
            setValues((current) => ({ ...current, [name]: v }));
            setInputErrors((current) => {
              const next = new Map(current);
              next.delete(name);
              return next;
            });
            invoke.reset();
          };
          const id = `arg-${name}`;
          return (
            <div key={name} className="space-y-1">
              <Label htmlFor={id} className="flex items-baseline gap-2 text-xs">
                <span className="font-mono">{name}</span>
                <span className="font-mono text-muted-foreground">{type}</span>
                {optional && (
                  <span className="text-muted-foreground">
                    optional
                    {prop.default !== undefined
                      ? ` · default ${JSON.stringify(prop.default)}`
                      : " · omitted → NULL"}
                  </span>
                )}
              </Label>
              {prop.description && (
                <p className="text-xs text-muted-foreground">{prop.description}</p>
              )}
              {isArrayInput(prop) ? (
                <ValueListInput
                  label={`${name} value`}
                  type={scalar}
                  values={Array.isArray(value) ? value : []}
                  onChange={(next) => setValue(next.length ? next : undefined)}
                />
              ) : scalar === "boolean" && optional ? (
                <NativeSelect
                  id={id}
                  className="w-full"
                  value={value === undefined ? "" : String(value)}
                  onChange={(e) =>
                    setValue(e.target.value === "" ? undefined : e.target.value === "true")
                  }
                >
                  <option value="">—</option>
                  <option value="true">true</option>
                  <option value="false">false</option>
                </NativeSelect>
              ) : scalar === "boolean" ? (
                <Checkbox
                  id={id}
                  checked={value === true}
                  onCheckedChange={(v) => setValue(v === true)}
                />
              ) : enumValues ? (
                <NativeSelect
                  id={id}
                  className="w-full"
                  // Options are keyed by index: "" is a valid enum value, not "unselected".
                  value={value === undefined ? "" : String(enumValues.indexOf(String(value)))}
                  onChange={(e) =>
                    setValue(e.target.value === "" ? undefined : enumValues[Number(e.target.value)])
                  }
                >
                  <option value="">—</option>
                  {enumValues.map((v, i) => (
                    <option key={i} value={String(i)}>
                      {v === "" ? "(empty string)" : v}
                    </option>
                  ))}
                </NativeSelect>
              ) : (
                <Input
                  id={id}
                  className="font-mono"
                  // Numbers are typed as text: a type="number" input reports unparseable text
                  // as "", which would silently omit the input. parseScalarInput rejects it.
                  type={scalar === "date" ? "date" : "text"}
                  inputMode={
                    scalar === "integer" ? "numeric" : scalar === "number" ? "decimal" : undefined
                  }
                  placeholder={scalar === "date-time" ? "2026-09-02T00:00:00+09:00" : undefined}
                  value={String(value ?? "")}
                  onChange={(e) => setValue(e.target.value)}
                />
              )}
              {inputErrors.has(name) && (
                <p role="alert" className="text-xs text-destructive">
                  {inputErrors.get(name)}
                </p>
              )}
              <IssueList issues={fieldErrors.get(name) ?? []} />
            </div>
          );
        })}
        <Button onClick={submit} disabled={invoke.isPending || busy || !tool.enabled}>
          <Play /> {invoke.isPending ? "Resolving…" : "Invoke Tool"}
        </Button>
        <ErrorAlert
          error={allShownPerField ? null : invoke.error}
          issues={otherIssues}
          resource="Tool"
          title={
            invoke.error instanceof ApiError && invoke.error.error === "tool_invalid"
              ? "Tool is invalid (409)"
              : "Invoke failed"
          }
        />
        {invoke.data && (
          <div className="space-y-2">
            <div className="text-sm font-medium">Resolved SQL operation</div>
            <p className="text-xs text-muted-foreground">
              tool v{invoke.data.tool_version} · context v{invoke.data.context_version}. Run it with
              your application's database driver, binding parameters by name.
            </p>
            <ValidationPanel result={invoke.data.validation} label="Saved Tool checks" />
            {(invoke.data.tool_version !== tool.version ||
              invoke.data.context_version !== tool.context_version) && (
              <p role="status" className="text-sm text-amber-800">
                This result is from an earlier Tool or Context version. Invoke again to use the
                current saved version.
              </p>
            )}
            <ArgumentSourcesNote sources={invoke.data.argument_sources} />
            <OperationView operation={invoke.data.operation} />
          </div>
        )}
      </CardContent>
    </Card>
  );
}
