import type { Json } from "../../data/api";
import { formatAge, formatUtc } from "../../lib/format";
import { Badge } from "../../ui/Badge";
import { Empty, Provenance } from "../../ui/Text";

function StaleFlags({ flags }: { flags: string[] }) {
  if (flags.length === 0) {
    return (
      <p>
        <Badge status="ok" /> no stale flags
      </p>
    );
  }

  return (
    <ul className="flags">
      {flags.map((flag) => (
        <li key={flag}>
          <Badge status="stale" /> {flag}
        </li>
      ))}
    </ul>
  );
}

function Jobs({ jobs }: { jobs: Json }) {
  if (!Array.isArray(jobs)) {
    return null;
  }

  if (jobs.length === 0) {
    return <Empty>No ingestion jobs have run yet.</Empty>;
  }

  return (
    <ul className="jobs" aria-label="Ingestion jobs">
      {jobs.map((job) => (
        <li key={job.job_type} className="job">
          <span className="job-name">{job.job_type}</span>
          <span className="job-age" title={job.last_success_at ? formatUtc(job.last_success_at) : "never succeeded"}>
            {job.last_success_at ? formatAge(job.last_success_at) : "never"}
          </span>
          <Badge status={job.stale ? "stale" : job.last_status} />
        </li>
      ))}
    </ul>
  );
}

function collectorText(collector: Json): string {
  return collector?.present
    ? `live collector: ${collector.status} · heartbeat ${formatUtc(collector.generated_at)} (${formatAge(collector.generated_at)})`
    : "live collector: no heartbeat file";
}

export function HealthDetails({ health }: { health: Json }) {
  return (
    <>
      <p>
        Overall: <Badge status={health.status} />
        <span className="muted">
          {" "}
          checked {formatUtc(health.checked_at)}; stale after {health.stale_after_hours} h
        </span>
      </p>
      <StaleFlags flags={health.stale_flags} />
      <Jobs jobs={health.ingestion} />
      <Provenance parts={[collectorText(health.live_collector)]} />
    </>
  );
}
