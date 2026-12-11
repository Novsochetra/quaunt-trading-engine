import { formatNumber, formatPercent, humanize } from "../lib/format";

const isMissing = (value: unknown) => value === null || value === undefined || value === "";

function signOf(amount: number) {
  if (amount > 0) {
    return { className: "sig-pos", prefix: "▲ +" };
  }

  return amount < 0 ? { className: "sig-neg", prefix: "▼ " } : { className: "sig-flat", prefix: "" };
}

export function SignedNumber({ value }: { value: unknown }) {
  const amount = Number(value);

  if (isMissing(value) || !Number.isFinite(amount)) {
    return "—";
  }

  const { className, prefix } = signOf(amount);

  return (
    <span className={className}>
      {prefix}
      {formatNumber(amount, 2)}
    </span>
  );
}

export function SignedPercent({ ratio, digits = 2 }: { ratio: unknown; digits?: number }) {
  const amount = Number(ratio);

  if (isMissing(ratio) || !Number.isFinite(amount)) {
    return "—";
  }

  const { className, prefix } = signOf(amount);

  return (
    <span className={className}>
      {prefix}
      {formatPercent(amount, digits)}
    </span>
  );
}

export function Side({ side }: { side: unknown }) {
  const text = String(side ?? "—");

  if (/^(long|buy)$/i.test(text)) {
    return <span className="sig-pos">▲ {text}</span>;
  }

  return /^(short|sell)$/i.test(text) ? <span className="sig-neg">▼ {text}</span> : humanize(text);
}
