import { humanize } from "../../lib/format";

const VERIFICATION_STATUSES = ["unverified", "corroborated", "verified_primary", "disputed", "retracted"];

const CATEGORIES = [
  "monetary_policy",
  "macro_release",
  "institutional_etf",
  "regulation_legal",
  "geopolitical",
  "crypto_ecosystem",
  "exchange_incident",
  "hack_exploit",
  "protocol_development",
  "bitcoin_network",
  "cross_market",
  "other",
];

export interface NewsFilter {
  verification_status: string;
  category: string;
  as_of: string;
}

function Select({ label, name, options }: { label: string; name: keyof NewsFilter; options: string[] }) {
  return (
    <label>
      {label}{" "}
      <select name={name}>
        <option value="">all</option>
        {options.map((option) => (
          <option key={option} value={option}>
            {humanize(option)}
          </option>
        ))}
      </select>
    </label>
  );
}

export function NewsFilters({ onApply }: { onApply: (filter: NewsFilter) => void }) {
  const applyForm = (form: HTMLFormElement) => {
    const fields = new FormData(form);
    const read = (name: keyof NewsFilter) => String(fields.get(name) ?? "").trim();

    onApply({ verification_status: read("verification_status"), category: read("category"), as_of: read("as_of") });
  };

  return (
    <form
      className="filters"
      onSubmit={(event) => {
        event.preventDefault();
        applyForm(event.currentTarget);
      }}
    >
      <Select label="Verification" name="verification_status" options={VERIFICATION_STATUSES} />
      <Select label="Category" name="category" options={CATEGORIES} />
      <label>
        As of (UTC, point-in-time) <input name="as_of" placeholder="2026-12-10T00:00:00Z" size={22} />
      </label>
      <button type="submit">Apply</button>
    </form>
  );
}
