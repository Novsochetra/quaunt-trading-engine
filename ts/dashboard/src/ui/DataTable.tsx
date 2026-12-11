import { type ReactNode, useLayoutEffect, useRef } from "react";
import { polishTable } from "../../../api/public/js/dom.js";
import type { Json } from "../data/api";
import { Empty } from "./Text";

const MAX_VISIBLE_ROWS = 12;

export type Column = [label: string, render: (row: Json) => ReactNode];

interface DataTableProps {
  columns: Column[];
  rows: Json[];
  emptyText?: string;
}

function alignColumns(table: HTMLTableElement | null) {
  if (!table) {
    return;
  }

  for (const cell of table.querySelectorAll("th, td")) {
    cell.classList.remove("num", "wrap");
  }

  polishTable(table);
}

export function DataTable({ columns, rows, emptyText = "No records." }: DataTableProps) {
  const tableRef = useRef<HTMLTableElement>(null);

  useLayoutEffect(() => alignColumns(tableRef.current));

  if (rows.length === 0) {
    return <Empty>{emptyText}</Empty>;
  }

  return (
    <div className={rows.length > MAX_VISIBLE_ROWS ? "table-scroll tall" : "table-scroll"}>
      <table ref={tableRef}>
        <thead>
          <tr>
            {columns.map(([label]) => (
              <th key={label}>{label}</th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((row, index) => (
            // biome-ignore lint/suspicious/noArrayIndexKey: rows hold no state and are always replaced together
            <tr key={index}>
              {columns.map(([label, render]) => (
                <td key={label}>{render(row)}</td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export function HiddenTable({ summary = "Show data table", ...table }: DataTableProps & { summary?: ReactNode }) {
  return (
    <details className="table-view">
      <summary>{summary}</summary>
      <DataTable {...table} />
    </details>
  );
}
