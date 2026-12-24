import { fieldInputType } from "@/lib/scalars";
import { ScalarInput } from "@/components/app/ScalarInput";
import { ArrowDown, ArrowUp, Plus, Trash2 } from "lucide-react";
import type { Comparison, FixedCondition, Rule } from "@/api/types";
import { NativeSelect } from "@/components/app/NativeSelect";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { type DraftDefinition, fieldValueError, findField } from "./draft";

export function RulesEditor({
  definition,
  onChange,
}: {
  definition: DraftDefinition;
  onChange: (d: DraftDefinition) => void;
}) {
  const rules = definition.rules;
  const setRules = (next: typeof rules) => onChange({ ...definition, rules: next });
  const setRule = (index: number, changes: Partial<Rule>) =>
    setRules(rules.map((r, i) => (i === index ? { ...r, ...changes } : r)));
  const nextId = () => {
    let n = rules.length + 1;
    while (rules.some((r) => r.id === `rule_${n}`)) n += 1;
    return `rule_${n}`;
  };
  const move = (index: number, delta: number) => {
    const next = [...rules];
    const [rule] = next.splice(index, 1);
    next.splice(index + delta, 0, rule);
    setRules(next);
  };

  return (
    <div className="space-y-3">
      <p className="text-sm text-muted-foreground">
        Rules guide generation (for example “revenue only includes completed orders”). Prose alone
        is not enforced. When a rule fixes a value, also set its <strong>constant</strong> (field,
        operator, value): the server then requires generated SQL to keep it as a literal, never as a
        caller input. A constant that is <strong>required</strong> (for example a soft delete,
        deleted_at IS NULL) is added to metrics, and any other SQL that reads the table without it
        is rejected, saved Tools included.
      </p>
      {rules.length === 0 && <p className="text-sm text-muted-foreground">No business rules.</p>}
      {rules.map((rule, index) => (
        <div key={index} className="flex items-start gap-2">
          <Input
            className="h-8 w-28 font-mono"
            aria-label="Rule id"
            value={rule.id}
            onChange={(e) => setRule(index, { id: e.target.value })}
          />
          <div className="flex-1 space-y-1.5">
            <Textarea
              rows={2}
              aria-label="Rule text"
              value={rule.text}
              onChange={(e) => setRule(index, { text: e.target.value })}
            />
            <RuleConditionEditor
              definition={definition}
              condition={rule.condition ?? null}
              always={rule.always ?? false}
              onChange={(changes) => setRule(index, changes)}
            />
          </div>
          <div className="flex flex-col">
            <Button
              variant="ghost"
              size="icon-xs"
              aria-label="Move up"
              disabled={index === 0}
              onClick={() => move(index, -1)}
            >
              <ArrowUp />
            </Button>
            <Button
              variant="ghost"
              size="icon-xs"
              aria-label="Move down"
              disabled={index === rules.length - 1}
              onClick={() => move(index, 1)}
            >
              <ArrowDown />
            </Button>
          </div>
          <Button
            variant="ghost"
            size="icon-sm"
            aria-label="Remove rule"
            onClick={() => setRules(rules.filter((_, i) => i !== index))}
          >
            <Trash2 />
          </Button>
        </div>
      ))}
      <Button
        variant="outline"
        size="sm"
        onClick={() => setRules([...rules, { id: nextId(), text: "" }])}
      >
        <Plus /> Add rule
      </Button>
    </div>
  );
}

const COMPARISONS: Comparison[] = ["=", "!=", ">", ">=", "<", "<="];
/** Tests without a value, and the operator that stands for them with the value null. */
const NULL_TESTS: Record<string, Comparison> = { "IS NULL": "=", "IS NOT NULL": "!=" };

function withOperator(condition: FixedCondition, choice: string): FixedCondition {
  if (choice in NULL_TESTS) return { ...condition, op: NULL_TESTS[choice], value: null };
  return { ...condition, op: choice as Comparison, value: condition.value ?? "" };
}

function RuleConditionEditor({
  definition,
  condition,
  always,
  onChange,
}: {
  definition: DraftDefinition;
  condition: FixedCondition | null;
  always: boolean;
  onChange: (changes: Pick<Rule, "condition" | "always">) => void;
}) {
  const setCondition = (next: FixedCondition) => onChange({ condition: next });
  const fields = definition.resources.flatMap((r) =>
    r.fields.map((f) => ({ ref: `${r.name}.${f.name}`, field: f })),
  );
  if (!condition) {
    return (
      <Button
        variant="ghost"
        size="xs"
        disabled={fields.length === 0}
        onClick={() => setCondition({ field: fields[0].ref, op: "=", value: "" })}
      >
        <Plus /> Add constant
      </Button>
    );
  }
  // Refs are case-insensitive, as on the server. A ref to no field is shown as stored rather
  // than as whichever field happens to be listed first.
  const resolved = findField(definition, condition.field);
  const target = resolved?.field;
  const selected = resolved?.ref ?? condition.field;
  const valueError = target ? fieldValueError(condition.value, target.type) : null;
  const allowed = target?.allowed_values ?? [];
  const { value, op = "=" } = condition;
  const nullTest = Object.keys(NULL_TESTS).find((test) => NULL_TESTS[test] === op);

  return (
    <div className="flex flex-wrap items-center gap-2 text-xs">
      <span className="text-muted-foreground">Constant</span>
      <NativeSelect
        className="h-7 font-mono"
        aria-label="Constant field"
        value={selected}
        onChange={(e) =>
          setCondition({ ...condition, field: e.target.value, value: value === null ? null : "" })
        }
      >
        {!resolved && (
          <option value={condition.field} disabled>
            {condition.field} (not in schema)
          </option>
        )}
        {fields.map((f) => (
          <option key={f.ref} value={f.ref}>
            {f.ref}
          </option>
        ))}
      </NativeSelect>
      <NativeSelect
        className="h-7 font-mono"
        aria-label="Constant operator"
        value={value === null ? nullTest : op}
        onChange={(e) => setCondition(withOperator(condition, e.target.value))}
      >
        {[...COMPARISONS, ...Object.keys(NULL_TESTS)].map((choice) => (
          <option key={choice} value={choice}>
            {choice}
          </option>
        ))}
      </NativeSelect>
      {value === null ? null : allowed.length > 0 ? (
        <NativeSelect
          className="h-7 font-mono"
          aria-label="Constant value"
          // Keyed by index: "" can be an allowed value, distinct from "not chosen".
          value={String(allowed.findIndex((v) => Object.is(v, value)))}
          onChange={(e) => setCondition({ ...condition, value: allowed[Number(e.target.value)] })}
        >
          <option value="-1" disabled>
            —
          </option>
          {allowed.map((v, i) => (
            <option key={i} value={String(i)}>
              {v === "" ? "(empty string)" : String(v)}
            </option>
          ))}
        </NativeSelect>
      ) : (
        <ScalarInput
          className="h-7 w-40 font-mono"
          aria-label="Constant value"
          value={value}
          type={target ? fieldInputType(target.type) : null}
          onChange={(next) => setCondition({ ...condition, value: next })}
        />
      )}
      {valueError && (
        <span role="alert" className="text-destructive">
          {valueError}
        </span>
      )}
      <Button
        variant="ghost"
        size="icon-xs"
        aria-label="Remove constant"
        onClick={() => onChange({ condition: null, always: false })}
      >
        <Trash2 />
      </Button>
      <label className="flex items-center gap-1.5">
        <Checkbox
          checked={always}
          onCheckedChange={(checked) => onChange({ always: checked === true })}
        />
        Required wherever {selected.split(".")[0]} is read
      </label>
    </div>
  );
}
