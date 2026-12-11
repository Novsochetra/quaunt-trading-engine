import type { Json } from "../../data/api";
import { formatUtc, humanize } from "../../lib/format";
import { Empty, Provenance } from "../../ui/Text";
import { Facts } from "../../ui/Tile";

const limitText = (limit: unknown) => (Array.isArray(limit) ? limit.join(", ") : String(limit));

function limitFacts(limits: Record<string, unknown>): [string, string][] {
  return Object.entries(limits)
    .filter(([name]) => name !== "instruments")
    .map(([name, limit]) => [humanize(name), limitText(limit)]);
}

function RiskPolicy({ policy }: { policy: Json }) {
  return (
    <div>
      <h3>
        {policy.policy_id} v{policy.version}
      </h3>
      <Facts facts={limitFacts(policy.limits)} />
      <Provenance
        parts={[
          `created by ${policy.created_by_type}:${policy.created_by_id} at ${formatUtc(policy.created_at)}`,
          `${policy.version_count} version(s)`,
          `hash ${policy.limits_hash.slice(0, 12)}…`,
        ]}
      />
    </div>
  );
}

export function RiskPolicies({ policies }: { policies: Json[] }) {
  if (policies.length === 0) {
    return <Empty>No risk policy exists (create one with `quantlab risk policy-create`, human only).</Empty>;
  }

  return policies.map((policy) => <RiskPolicy key={policy.policy_id} policy={policy} />);
}
