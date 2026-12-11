import { type ReactNode, useRef, useState } from "react";
import type { Json } from "../../data/api";
import { useRefresh } from "../../data/RefreshProvider";
import { formatUtc, humanize } from "../../lib/format";
import { Badge } from "../../ui/Badge";
import { ApiCard } from "../../ui/Card";
import { type Column, HiddenTable } from "../../ui/DataTable";
import { Facts } from "../../ui/Tile";
import { KILL_SWITCH_PATH } from "../shared/KillSwitchStat";
import { EngageDialog } from "./EngageDialog";

const HISTORY_COLUMNS: Column[] = [
  ["When", (change) => formatUtc(change.changed_at)],
  ["State", (change) => (change.engaged ? "engaged" : "disengaged")],
  ["Actor", (change) => change.actor],
  ["Reason", (change) => change.reason],
];

function databaseState(engaged: boolean | null): string {
  if (engaged === null) {
    return "unknown (fails closed)";
  }

  return engaged ? "engaged" : "disengaged";
}

function killSwitchFacts(killSwitch: Json): [string, ReactNode][] {
  const { file_content: file, changed_at, actor, reason, error } = killSwitch;
  const facts: [string, ReactNode][] = [
    ["File override", killSwitch.file_present ? "present (engaged while it exists)" : "absent"],
    ["DB state", databaseState(killSwitch.db_engaged)],
    ["Last DB transition", changed_at ? `${formatUtc(changed_at)} by ${actor}: ${reason}` : "none recorded"],
  ];

  if (file) {
    facts.push(["File reason", `${file.reason ?? "—"} (${file.actor ?? "?"}, ${formatUtc(file.engaged_at)})`]);
  }

  if (error) {
    facts.push(["Error", error]);
  }

  return facts;
}

function KillSwitchState({ killSwitch }: { killSwitch: Json }) {
  return (
    <>
      <div className="kill-state">
        <Badge status={killSwitch.engaged ? "engaged" : "disengaged"} />
        <span className="muted"> determined by: {humanize(killSwitch.source)}</span>
      </div>
      <Facts facts={killSwitchFacts(killSwitch)} />
      {killSwitch.history.length > 0 ? (
        <HiddenTable summary="Transition history" columns={HISTORY_COLUMNS} rows={killSwitch.history} />
      ) : null}
    </>
  );
}

function EngageResult({ result }: { result: Json }) {
  return (
    <p>
      <Badge status="engaged" />{" "}
      {result.file_created ? "Kill switch file created." : "Kill switch file was already present."}{" "}
      {result.audit_logged ? `Audit entry #${result.audit_id}.` : `Audit log write FAILED: ${result.audit_error}`}
    </p>
  );
}

function EngageControl() {
  const dialogRef = useRef<HTMLDialogElement>(null);
  const [result, setResult] = useState<Json>(null);
  const { refresh } = useRefresh();

  const showResult = (engaged: Json) => {
    setResult(engaged);
    refresh();
  };

  return (
    <>
      <div className="actions">
        <button type="button" className="danger" onClick={() => dialogRef.current?.showModal()}>
          Engage kill switch…
        </button>
        <span className="muted">Disengaging is CLI-only (human actor required).</span>
      </div>
      {result ? <EngageResult result={result} /> : null}
      <EngageDialog dialogRef={dialogRef} onEngaged={showResult} />
    </>
  );
}

export function KillSwitchCard({ span }: { span: number }) {
  return (
    <ApiCard title="Kill switch / emergency stop" path={KILL_SWITCH_PATH} span={span}>
      {(killSwitch) => (
        <>
          <KillSwitchState killSwitch={killSwitch} />
          <EngageControl />
        </>
      )}
    </ApiCard>
  );
}
