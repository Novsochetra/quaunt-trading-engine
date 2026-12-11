import { memo, type ReactNode } from "react";
import type { Json } from "../data/api";
import { useApi } from "../data/useApi";
import { ErrorBoundary, LoadError } from "./ErrorBoundary";

const FULL_WIDTH = 12;

interface CardProps {
  title: string;
  source?: string;
  span?: number;
  id?: string;
  children: ReactNode;
}

export function Card({ title, source, span = FULL_WIDTH, id, children }: CardProps) {
  return (
    <section className={`card span-${span}`} id={id}>
      <header>
        <h2>{title}</h2>
        {source ? (
          <span className="source">
            source: <code>{source}</code>
          </span>
        ) : null}
      </header>
      <div className="card-body">{children}</div>
    </section>
  );
}

function Skeleton() {
  return (
    <>
      <div className="skeleton" aria-hidden="true">
        <span />
        <span />
        <span />
      </div>
      <span className="sr-only">Loading…</span>
    </>
  );
}

interface LoadedContentProps {
  data: Json;
  render: (data: Json) => ReactNode;
}

// Charts replay their draw-in animation on every render, so render only when the data changes.
const LoadedContent = memo(
  ({ data, render }: LoadedContentProps) => <div className="content-in">{render(data)}</div>,
  (previous, next) => previous.data === next.data,
);

interface ApiCardProps extends Omit<CardProps, "children" | "source"> {
  path: string;
  children: (data: Json) => ReactNode;
}

export function ApiCard({ path, children, ...card }: ApiCardProps) {
  const { data, error } = useApi(path);
  const source = `GET ${path.split("?")[0]}`;

  return (
    <Card {...card} source={source}>
      {error ? <LoadError what={source} message={error} /> : null}
      {data ? (
        <ErrorBoundary what={source}>
          <LoadedContent data={data} render={children} />
        </ErrorBoundary>
      ) : null}
      {data || error ? null : <Skeleton />}
    </Card>
  );
}
