import { Plus, X } from "lucide-react";

import { ScalarInput } from "@/components/app/ScalarInput";
import { Button } from "@/components/ui/button";
import { type AliasRow, repeatedAliases } from "./draft";

/** Edits `user wording → stored value` rows. A repeated wording is marked, and blocks saving
 * (`draftErrors`). */
export function AliasListInput({
  rows = [],
  onChange,
}: {
  rows?: readonly AliasRow[];
  onChange: (rows: AliasRow[]) => void;
}) {
  const repeated = repeatedAliases(rows);
  const set = (index: number, row: AliasRow) =>
    onChange(rows.map((r, i) => (i === index ? row : r)));
  return (
    <div className="space-y-1">
      {rows.map(([wording, value], index) => (
        <div key={index} className="flex items-center gap-1">
          <ScalarInput
            className="h-7 text-xs md:text-xs"
            aria-label={`Alias wording ${index + 1}`}
            aria-invalid={repeated[index] || undefined}
            title={repeated[index] ? "Repeats an earlier row; it would not be saved." : undefined}
            placeholder="User wording"
            type="string"
            value={wording}
            onChange={(next) => set(index, [String(next), value])}
          />
          <span className="text-xs text-muted-foreground">→</span>
          <ScalarInput
            className="h-7 font-mono text-xs md:text-xs"
            aria-label={`Alias stored value ${index + 1}`}
            placeholder="Stored value"
            type="string"
            value={value}
            onChange={(next) => set(index, [wording, String(next)])}
          />
          <Button
            variant="ghost"
            size="icon-xs"
            aria-label={`Remove alias ${index + 1}`}
            onClick={() => onChange(rows.filter((_, i) => i !== index))}
          >
            <X />
          </Button>
        </div>
      ))}
      <Button
        variant="ghost"
        size="xs"
        disabled={rows.some(([wording]) => wording === "")}
        onClick={() => onChange([...rows, ["", ""]])}
      >
        <Plus /> Add alias
      </Button>
    </div>
  );
}
