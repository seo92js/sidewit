import { Plus, X } from "lucide-react";
import { useEffect, useRef, useState } from "react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";

type Row = [wording: string, value: string];

/** First row wins for a repeated wording, so typing a prefix never overwrites a saved alias. */
function toMap(rows: Row[]): Record<string, string> {
  const map: Record<string, string> = {};
  for (const [wording, value] of rows) {
    if (!Object.hasOwn(map, wording)) map[wording] = value;
  }
  return map;
}

/**
 * Edits `user wording → stored value` pairs. Rows live in local state so their order and
 * half-typed duplicates survive while editing; the map sent upward keeps the first row of a
 * repeated wording. An outside change (another Context loaded) resets the rows.
 */
export function AliasListInput({
  aliases,
  onChange,
}: {
  aliases: Record<string, string> | null | undefined;
  onChange: (aliases: Record<string, string>) => void;
}) {
  const [rows, setRows] = useState<Row[]>(() => Object.entries(aliases ?? {}));
  const sent = useRef(JSON.stringify(aliases ?? {}));
  useEffect(() => {
    const incoming = JSON.stringify(aliases ?? {});
    if (incoming !== sent.current) {
      sent.current = incoming;
      setRows(Object.entries(aliases ?? {}));
    }
  }, [aliases]);

  const emit = (next: Row[]) => {
    setRows(next);
    const map = toMap(next);
    sent.current = JSON.stringify(map);
    onChange(map);
  };
  return (
    <div className="space-y-1">
      {rows.map(([wording, value], index) => (
        <div key={index} className="flex items-center gap-1">
          <Input
            className="h-7 text-xs md:text-xs"
            aria-label={`Alias wording ${index + 1}`}
            placeholder="User wording"
            value={wording}
            onChange={(e) =>
              emit(rows.map((row, i) => (i === index ? [e.target.value, row[1]] : row)))
            }
          />
          <span className="text-xs text-muted-foreground">→</span>
          <Input
            className="h-7 font-mono text-xs md:text-xs"
            aria-label={`Alias stored value ${index + 1}`}
            placeholder="Stored value"
            value={value}
            onChange={(e) =>
              emit(rows.map((row, i) => (i === index ? [row[0], e.target.value] : row)))
            }
          />
          <Button
            variant="ghost"
            size="icon-xs"
            aria-label={`Remove alias ${index + 1}`}
            onClick={() => emit(rows.filter((_, i) => i !== index))}
          >
            <X />
          </Button>
        </div>
      ))}
      <Button
        variant="ghost"
        size="xs"
        disabled={rows.some(([wording]) => wording === "")}
        onClick={() => emit([...rows, ["", ""]])}
      >
        <Plus /> Add alias
      </Button>
    </div>
  );
}
