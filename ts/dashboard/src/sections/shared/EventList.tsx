import type { Json } from "../../data/api";
import { formatUtc, humanize } from "../../lib/format";
import { Badge } from "../../ui/Badge";
import { Empty, ExternalLink } from "../../ui/Text";

function Article({ article }: { article: Json }) {
  const published = article.published_at ? formatUtc(article.published_at) : "publication time unknown";

  return (
    <li className="small">
      <ExternalLink url={article.url}>{article.headline}</ExternalLink>
      <span className="muted">
        {" "}
        — {article.source_name} ({humanize(article.source_type)}), {published}
      </span>
    </li>
  );
}

function NewsEvent({ event }: { event: Json }) {
  const published = event.first_published_at ? formatUtc(event.first_published_at) : "unknown";

  return (
    <li>
      <div className="event-head">
        <Badge status={event.verification_status} /> <span className="tag">{humanize(event.category)}</span>
        {event.scheduled ? <span className="tag">scheduled</span> : null}
      </div>
      <div className="event-title">{event.canonical_title}</div>
      <div className="muted small">
        published {published} · discovered {formatUtc(event.first_discovered_at)} · {event.article_count} article(s)
      </div>
      {event.primary_source_url ? (
        <div className="small">
          Primary source: <ExternalLink url={event.primary_source_url} />
        </div>
      ) : null}
      {event.articles?.length ? (
        <ul className="articles">
          {event.articles.map((article: Json) => (
            <Article key={article.url} article={article} />
          ))}
        </ul>
      ) : null}
    </li>
  );
}

export function EventList({ events }: { events: Json[] }) {
  if (events.length === 0) {
    return <Empty>No news events match (run `quantlab news collect`).</Empty>;
  }

  return (
    <ul className="events">
      {events.map((event) => (
        <NewsEvent key={event.event_id} event={event} />
      ))}
    </ul>
  );
}
