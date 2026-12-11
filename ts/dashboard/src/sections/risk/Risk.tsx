import { formatUtc, strategyLabel } from "../../lib/format";
import { Badge } from "../../ui/Badge";
import { ApiCard } from "../../ui/Card";
import { type Column, DataTable } from "../../ui/DataTable";
import { ApprovalsTable } from "../shared/ApprovalsTable";
import { KillSwitchCard } from "./KillSwitchCard";
import { RiskPolicies } from "./RiskPolicies";
import { ValidationReports } from "./ValidationReports";

const PERMISSION_COLUMNS: Column[] = [
  ["Strategy", ({ payload }) => strategyLabel(payload?.strategy)],
  ["Mode", ({ payload }) => payload?.mode ?? "—"],
  ["Granted", ({ payload }) => formatUtc(payload?.granted_at)],
  ["Expires", ({ payload }) => formatUtc(payload?.expires_at)],
  ["Policy", ({ payload }) => (payload ? `${payload.risk_policy_id} v${payload.risk_policy_version}` : "—")],
  ["Revoked", ({ payload }) => (payload?.revoked ? <Badge status="revoked" tone="critical" /> : "no")],
];

const ASSESSMENT_COLUMNS: Column[] = [
  ["Evaluated", (assessment) => formatUtc(assessment.evaluated_at)],
  ["Subject", (assessment) => `${assessment.subject_type} ${assessment.subject_id}`],
  ["Decision", (assessment) => <Badge status={assessment.decision} />],
  ["Failed checks", (assessment) => assessment.failed_checks.join(", ") || "none"],
  ["Policy", (assessment) => `${assessment.policy_id} v${assessment.policy_version}`],
];

export function Risk() {
  return (
    <>
      <KillSwitchCard span={5} />
      <ApiCard title="Risk policy" path="/risk/policy" span={7}>
        {({ items }) => <RiskPolicies policies={items} />}
      </ApiCard>
      <ApiCard title="Validation reports (gates)" path="/validation/reports?limit=50">
        {({ items }) => <ValidationReports records={items} />}
      </ApiCard>
      <ApiCard title="Approval history" path="/validation/approvals?limit=100">
        {({ items }) => <ApprovalsTable approvals={items} />}
      </ApiCard>
      <ApiCard title="Trading permissions" path="/validation/permissions?limit=100">
        {({ items }) => (
          <DataTable columns={PERMISSION_COLUMNS} rows={items} emptyText="No TradingPermission records exist." />
        )}
      </ApiCard>
      <ApiCard title="Recent risk assessments" path="/risk/assessments?limit=50">
        {({ items }) => (
          <DataTable columns={ASSESSMENT_COLUMNS} rows={items} emptyText="No pre-trade risk assessments recorded." />
        )}
      </ApiCard>
    </>
  );
}
