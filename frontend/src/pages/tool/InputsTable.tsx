import { ArrowDown, ArrowUp, Trash2 } from "lucide-react";
import type { ParamType } from "@/api/types";
import { NativeSelect } from "@/components/app/NativeSelect";
import { ValueListInput } from "@/components/app/ValueListInput";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Input } from "@/components/ui/input";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { Textarea } from "@/components/ui/textarea";
import { PARAM_TYPES, type ParamRow, takesEnum } from "./paramRows";

/** The Tool editor's inputs table. A metric-bound Tool (`bound`) keeps names, types and
 * order fixed; descriptions and allowed values stay editable. */
export function InputsTable({
  rows,
  bound,
  onChange,
  onMove,
  onRemove,
}: {
  rows: ParamRow[];
  bound: boolean;
  onChange: (index: number, patch: Partial<ParamRow>) => void;
  onMove: (index: number, delta: number) => void;
  onRemove: (index: number) => void;
}) {
  return (
    <Table>
      <TableHeader>
        <TableRow>
          <TableHead className="w-44">Name</TableHead>
          <TableHead className="w-32">Type</TableHead>
          <TableHead className="w-16">List</TableHead>
          <TableHead className="w-20">Required</TableHead>
          <TableHead className="w-40">Default</TableHead>
          <TableHead>Description</TableHead>
          <TableHead className="w-40">Allowed values</TableHead>
          <TableHead className="w-24" />
        </TableRow>
      </TableHeader>
      <TableBody>
        {rows.map((row, index) => (
          <TableRow key={index}>
            <TableCell>
              <Input
                className="h-7 font-mono"
                aria-label="Input name"
                disabled={bound}
                value={row.name}
                onChange={(e) => onChange(index, { name: e.target.value })}
              />
            </TableCell>
            <TableCell>
              <NativeSelect
                className="h-7 w-full"
                aria-label="Input type"
                disabled={bound}
                value={row.type}
                onChange={(e) =>
                  onChange(index, { type: e.target.value as ParamType, defaults: [] })
                }
              >
                {PARAM_TYPES.map((t) => (
                  <option key={t} value={t}>
                    {t}
                  </option>
                ))}
              </NativeSelect>
            </TableCell>
            <TableCell>
              <Checkbox
                aria-label="List input"
                disabled={bound}
                checked={row.list}
                onCheckedChange={(v) => onChange(index, { list: v === true, defaults: [] })}
              />
            </TableCell>
            <TableCell>
              <Checkbox
                aria-label="Required input"
                disabled={bound}
                checked={row.required}
                onCheckedChange={(v) => onChange(index, { required: v === true, defaults: [] })}
              />
            </TableCell>
            <TableCell>
              <ValueListInput
                label="Default value"
                type={row.type}
                disabled={bound || row.required}
                max={row.list ? undefined : 1}
                values={row.defaults}
                onChange={(values) => onChange(index, { defaults: values })}
              />
            </TableCell>
            <TableCell>
              <Textarea
                className="min-h-7 py-1"
                rows={1}
                aria-label="Input description"
                value={row.description}
                onChange={(e) => onChange(index, { description: e.target.value })}
              />
            </TableCell>
            <TableCell>
              <ValueListInput
                label="Allowed value"
                type="string"
                disabled={!takesEnum(row.type)}
                values={row.enum}
                onChange={(values) => onChange(index, { enum: values.map(String) })}
              />
            </TableCell>
            <TableCell className="whitespace-nowrap">
              <Button
                variant="ghost"
                size="icon-xs"
                aria-label="Move up"
                disabled={bound || index === 0}
                onClick={() => onMove(index, -1)}
              >
                <ArrowUp />
              </Button>
              <Button
                variant="ghost"
                size="icon-xs"
                aria-label="Move down"
                disabled={bound || index === rows.length - 1}
                onClick={() => onMove(index, 1)}
              >
                <ArrowDown />
              </Button>
              <Button
                variant="ghost"
                size="icon-xs"
                aria-label="Remove input"
                disabled={bound}
                onClick={() => onRemove(index)}
              >
                <Trash2 />
              </Button>
            </TableCell>
          </TableRow>
        ))}
      </TableBody>
    </Table>
  );
}
