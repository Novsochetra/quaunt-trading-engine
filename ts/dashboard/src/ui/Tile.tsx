import type { ReactNode } from "react";

interface TileProps {
  label: ReactNode;
  value: ReactNode;
  note?: ReactNode;
  isHero?: boolean;
}

export function Tile({ label, value, note, isHero = false }: TileProps) {
  return (
    <div className={isHero ? "tile hero" : "tile"}>
      <div className="tile-label">{label}</div>
      <div className="tile-value">{value}</div>
      {note ? <div className="tile-sub">{note}</div> : null}
    </div>
  );
}

export function Facts({ facts }: { facts: [label: string, value: ReactNode][] }) {
  return (
    <dl className="kv">
      {facts.map(([label, value]) => (
        <div key={label} className="fact">
          <dt>{label}</dt>
          <dd>{value ?? "—"}</dd>
        </div>
      ))}
    </dl>
  );
}
