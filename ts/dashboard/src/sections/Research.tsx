import type { Json } from "../data/api";
import { formatDate, formatNumber, formatUtc, humanize } from "../lib/format";
import { Badge } from "../ui/Badge";
import { ApiCard } from "../ui/Card";
import { type Column, DataTable } from "../ui/DataTable";
import { WithheldNote } from "../ui/Text";
import { Tile } from "../ui/Tile";

const CONCLUSIONS = ["accepted", "rejected", "inconclusive"];

const QUESTION_COLUMNS: Column[] = [
  ["Created", (question) => formatUtc(question.created_at)],
  ["Question", (question) => question.title],
  ["Status", (question) => <Badge status={question.status} tone="neutral" />],
  ["Priority", (question) => question.priority],
  ["Origin", (question) => question.origin],
  ["Review", (question) => <Badge status={question.review_status} />],
  ["Hypotheses", (question) => formatNumber(question.hypothesis_count, 0)],
];

const HYPOTHESIS_COLUMNS: Column[] = [
  ["Hypothesis", (hypothesis) => hypothesis.statement],
  ["Stage", (hypothesis) => humanize(hypothesis.stage)],
  ["Status", (hypothesis) => <Badge status={hypothesis.status} />],
  ["Direction", (hypothesis) => hypothesis.expected_direction],
  ["Experiments", (hypothesis) => formatNumber(hypothesis.experiment_count, 0)],
  ["Origin / review", (hypothesis) => `${hypothesis.origin} / ${hypothesis.review_status}`],
];

function experimentData(experiment: Json): string {
  const series = `${experiment.symbol} ${experiment.market_type} ${experiment.timeframe}`;

  return `${series}, ${formatDate(experiment.time_start)} → ${formatDate(experiment.time_end)}`;
}

const EXPERIMENT_COLUMNS: Column[] = [
  ["Experiment", (experiment) => <code>{experiment.experiment_id}</code>],
  ["Method", (experiment) => humanize(experiment.method)],
  ["Data", experimentData],
  ["Runs", (experiment) => formatNumber(experiment.run_count, 0)],
  ["Latest run", ({ latest_run_status: status }) => (status ? <Badge status={status} /> : "never run")],
  ["Sample", (experiment) => formatNumber(experiment.latest_run_sample_size, 0)],
  ["Finished", (experiment) => formatUtc(experiment.latest_run_finished_at)],
];

const FINDING_COLUMNS: Column[] = [
  ["Decided", (finding) => formatUtc(finding.created_at)],
  ["Hypothesis", (finding) => finding.hypothesis_statement],
  ["Conclusion", (finding) => <Badge status={finding.conclusion} />],
  ["Evidence", (finding) => finding.evidence_type],
  ["Decided by", (finding) => `${finding.decided_by_type}:${finding.decided_by_id}`],
  ["Summary", (finding) => finding.contract?.summary ?? "—"],
];

const AI_COLUMNS: Column[] = [
  ["Created", (output) => formatUtc(output.created_at)],
  ["Task", (output) => humanize(output.task_type)],
  ["Model", (output) => `${output.provider}/${output.model}`],
  ["Prompt", (output) => `${output.prompt_id} v${output.prompt_version}`],
  ["Status", (output) => <Badge status={output.status} />],
  ["Reviewed by", (output) => output.reviewed_by ?? "—"],
];

function ConclusionTiles({ findings }: { findings: Json[] }) {
  return (
    <div className="tiles">
      {CONCLUSIONS.map((conclusion) => (
        <Tile
          key={conclusion}
          label={conclusion}
          value={findings.filter((finding) => finding.conclusion === conclusion).length}
        />
      ))}
    </div>
  );
}

export function Research() {
  return (
    <>
      <ApiCard title="Research questions" path="/research/questions?limit=100">
        {({ items }) => (
          <>
            <DataTable
              columns={QUESTION_COLUMNS}
              rows={items}
              emptyText="No research questions recorded yet (Engine 03)."
            />
            <WithheldNote items={items} />
          </>
        )}
      </ApiCard>
      <ApiCard title="Hypotheses" path="/research/hypotheses?limit=100">
        {({ items }) => <DataTable columns={HYPOTHESIS_COLUMNS} rows={items} emptyText="No hypotheses recorded yet." />}
      </ApiCard>
      <ApiCard title="Experiments" path="/research/experiments?limit=100">
        {({ items }) => (
          <DataTable columns={EXPERIMENT_COLUMNS} rows={items} emptyText="No experiments registered yet." />
        )}
      </ApiCard>
      <ApiCard title="Findings (accepted, rejected and inconclusive)" path="/research/findings?limit=200">
        {({ items }) => (
          <>
            <ConclusionTiles findings={items} />
            <DataTable
              columns={FINDING_COLUMNS}
              rows={items}
              emptyText="No findings recorded yet. Rejected findings are retained and shown here too."
            />
          </>
        )}
      </ApiCard>
      <ApiCard title="AI research outputs" path="/ai/outputs?limit=50">
        {({ items }) => (
          <DataTable
            columns={AI_COLUMNS}
            rows={items}
            emptyText="No AI outputs recorded. AI output always starts as a draft until a human reviews it."
          />
        )}
      </ApiCard>
    </>
  );
}
