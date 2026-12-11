import { useState } from "react";
import { buildPath } from "../../data/api";
import { formatUtc } from "../../lib/format";
import { ApiCard } from "../../ui/Card";
import { Provenance } from "../../ui/Text";
import { CalendarTable } from "../shared/CalendarTable";
import { EventList } from "../shared/EventList";
import { EventTimeline } from "./EventTimeline";
import { type NewsFilter, NewsFilters } from "./NewsFilters";

const NO_FILTER: NewsFilter = { verification_status: "", category: "", as_of: "" };

export function News() {
  const [filter, setFilter] = useState(NO_FILTER);

  return (
    <>
      <NewsFilters onApply={setFilter} />
      <ApiCard
        title="Event timeline (by availability day)"
        path={buildPath("/news/events", { ...filter, limit: 500, articles: 0 })}
      >
        {(response) => <EventTimeline response={response} />}
      </ApiCard>
      <ApiCard title="Events with sources" path={buildPath("/news/events", { ...filter, limit: 40, articles: 5 })}>
        {(response) => (
          <>
            <EventList events={response.items} />
            <Provenance
              parts={[
                response.point_in_time ? `point-in-time view as of ${formatUtc(response.as_of)}` : "current view",
                "links open the original publisher",
              ]}
            />
          </>
        )}
      </ApiCard>
      <ApiCard title="Economic calendar (next 60 days)" path={buildPath("/news/calendar", { as_of: filter.as_of })}>
        {(response) => (
          <>
            <CalendarTable events={response.items} />
            <Provenance
              parts={[
                `latest version of each entry known at ${formatUtc(response.as_of)}`,
                "consensus/actual are never invented: 'unavailable' unless an official source supplies them",
              ]}
            />
          </>
        )}
      </ApiCard>
    </>
  );
}
