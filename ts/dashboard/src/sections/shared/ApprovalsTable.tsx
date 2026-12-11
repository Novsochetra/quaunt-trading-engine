import type { Json } from "../../data/api";
import { formatUtc, humanize, strategyLabel } from "../../lib/format";
import { Badge } from "../../ui/Badge";
import { type Column, DataTable } from "../../ui/DataTable";

const COLUMNS: Column[] = [
  ["Decided", ({ payload }) => formatUtc(payload?.decided_at)],
  ["Strategy", ({ payload }) => strategyLabel(payload?.strategy)],
  ["Stage", ({ payload }) => `${humanize(payload?.stage_from)} → ${humanize(payload?.stage_to)}`],
  ["Decision", ({ payload }) => <Badge status={payload?.decision ?? "invalid"} />],
  ["Approver", ({ payload }) => (payload ? `${payload.approver.type}:${payload.approver.id}` : "—")],
  ["Reason", ({ payload }) => payload?.reason ?? "—"],
];

export function ApprovalsTable({ approvals }: { approvals: Json[] }) {
  return <DataTable columns={COLUMNS} rows={approvals} emptyText="No StrategyApproval records exist." />;
}
