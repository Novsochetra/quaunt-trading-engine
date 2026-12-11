import { useLayoutEffect, useRef, useState } from "react";
import {
  barChart,
  lineChart,
  rangeChart,
  regimeStrips,
  stackedColumns,
  widthOf,
} from "../../../api/public/js/charts.js";
import type { Json } from "../data/api";

type ChartOptions = Record<string, Json>;

interface ChartProps {
  draw: (options: Json) => Element;
  options: ChartOptions;
}

function Chart({ draw, options }: ChartProps) {
  const containerRef = useRef<HTMLDivElement>(null);
  const [width, setWidth] = useState(0);

  useLayoutEffect(() => {
    const container = containerRef.current;

    if (!container) {
      return;
    }

    const observer = new ResizeObserver(() => setWidth(widthOf(container)));
    observer.observe(container);
    setWidth(widthOf(container));

    return () => observer.disconnect();
  }, []);

  useLayoutEffect(() => {
    if (width > 0) {
      containerRef.current?.replaceChildren(draw({ ...options, width }));
    }
  });

  return <div ref={containerRef} />;
}

export const BarChart = (options: ChartOptions) => <Chart draw={barChart} options={options} />;
export const LineChart = (options: ChartOptions) => <Chart draw={lineChart} options={options} />;
export const RangeChart = (options: ChartOptions) => <Chart draw={rangeChart} options={options} />;
export const RegimeStrips = (options: ChartOptions) => <Chart draw={regimeStrips} options={options} />;
export const StackedColumns = (options: ChartOptions) => <Chart draw={stackedColumns} options={options} />;

export function Legend({ items }: { items: { className: string; label: string }[] }) {
  return (
    <ul className="legend">
      {items.map(({ className, label }) => (
        <li key={label}>
          <span className={`swatch ${className}`} />
          {label}
        </li>
      ))}
    </ul>
  );
}
