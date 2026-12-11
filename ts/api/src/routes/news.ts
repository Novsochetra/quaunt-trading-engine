/** Engine 02 read endpoints: point-in-time event lists with sources, and the economic calendar. */
import type { FastifyInstance } from "fastify";
import type { Ctx } from "../context.js";
import { Params } from "../contracts.js";
import {
  badRequest,
  cursorSchema,
  decodeCursor,
  enumSchema,
  limitSchema,
  page,
  parseTs,
  querySchema,
  timestampSchema,
  tsText,
} from "../http.js";

export const VERIFICATION_STATUSES = [
  "unverified",
  "corroborated",
  "verified_primary",
  "disputed",
  "retracted",
] as const;
export const CATEGORIES = [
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
] as const;

const DAY_MS = 86_400_000;

interface EventRow extends Record<string, unknown> {
  event_id: string;
  cursor_ts: string;
}

interface ArticleRow extends Record<string, unknown> {
  event_id: string;
  rn: number;
  total: number;
}

export function newsRoutes(app: FastifyInstance, ctx: Ctx) {
  const { db, contracts } = ctx;

  app.get<{
    Querystring: {
      as_of?: string;
      verification_status?: string;
      category?: string;
      limit: number;
      before?: string;
      articles: number;
    };
  }>(
    "/news/events",
    {
      schema: querySchema({
        as_of: timestampSchema,
        verification_status: enumSchema(VERIFICATION_STATUSES),
        category: enumSchema(CATEGORIES),
        limit: limitSchema,
        before: cursorSchema,
        articles: { type: "integer", minimum: 0, maximum: 50, default: 5 },
      }),
    },
    async (req) => {
      const f = req.query;
      const asOf = parseTs("as_of", f.as_of) ?? null;
      const before = decodeCursor(f.before);
      const q = new Params();
      const asOfP = q.p(asOf);
      const outer: string[] = ["TRUE"];
      if (f.verification_status) outer.push(`verification_status = ${q.p(f.verification_status)}`);
      if (f.category) outer.push(`category = ${q.p(f.category)}`);
      if (before) outer.push(`(first_discovered_at, event_id) < (${q.p(before.ts)}::timestamptz, ${q.p(before.key)})`);
      // Point in time: visible iff an article was discovered <= as_of; verification status is the
      // latest verification checked <= as_of (none => unverified). Without as_of: current state.
      const rows = await db.query<EventRow>(
        `WITH ev AS (
           SELECT e.event_id, e.canonical_title, e.summary, e.category, e.event_type, e.scheduled,
                  e.calendar_event_id, e.first_published_at, e.first_discovered_at, e.available_at, e.alignment,
                  CASE WHEN ${asOfP}::timestamptz IS NULL THEN e.verification_status
                       ELSE COALESCE(v.status, 'unverified') END AS verification_status,
                  CASE WHEN ${asOfP}::timestamptz IS NULL THEN e.primary_source_url
                       ELSE v.primary_source_url END AS primary_source_url,
                  v.checked_at AS verification_checked_at, v.verified_by_type, v.independent_source_count,
                  e.article_count, e.classifier_version, e.dedup_version, e.updated_at,
                  ${tsText("e.first_discovered_at")} AS cursor_ts
           FROM news_events e
           LEFT JOIN LATERAL (
             SELECT status, primary_source_url, checked_at, verified_by_type, independent_source_count
             FROM event_verifications x
             WHERE x.event_id = e.event_id AND (${asOfP}::timestamptz IS NULL OR x.checked_at <= ${asOfP}::timestamptz)
             ORDER BY x.checked_at DESC, x.verification_id DESC LIMIT 1
           ) v ON TRUE
           WHERE ${asOfP}::timestamptz IS NULL OR e.first_discovered_at <= ${asOfP}::timestamptz
         )
         SELECT * FROM ev WHERE ${outer.join(" AND ")}
         ORDER BY first_discovered_at DESC, event_id DESC LIMIT ${q.p(f.limit + 1)}`,
        q.values,
      );
      const p = page(rows, f.limit, (r) => ({ ts: r.cursor_ts, key: r.event_id }));
      const ids = p.items.map((r) => r.event_id);
      const articles =
        ids.length === 0 || f.articles === 0
          ? []
          : await db.query<ArticleRow>(
              `SELECT * FROM (
                 SELECT ea.event_id, a.article_id, a.url, a.canonical_url,
                        COALESCE((SELECT r.headline FROM news_article_revisions r
                                  WHERE r.article_id = a.article_id
                                    AND ($2::timestamptz IS NULL OR r.observed_at <= $2::timestamptz)
                                  ORDER BY r.observed_at DESC LIMIT 1), a.headline) AS headline,
                        a.published_at, a.publication_status, a.discovered_at, ea.match_method,
                        s.source_id, s.name AS source_name, s.publisher, s.source_type,
                        row_number() OVER (PARTITION BY ea.event_id ORDER BY a.discovered_at, a.article_id) AS rn,
                        count(*) OVER (PARTITION BY ea.event_id) AS total
                 FROM news_event_articles ea
                 JOIN news_articles a ON a.article_id = ea.article_id
                 JOIN news_sources s ON s.source_id = a.source_id
                 WHERE ea.event_id = ANY($1) AND ($2::timestamptz IS NULL OR a.discovered_at <= $2::timestamptz)
               ) t WHERE rn <= $3 ORDER BY event_id, rn`,
              [ids, asOf, f.articles],
            );
      const byEvent = new Map<string, ArticleRow[]>();
      for (const a of articles) {
        const list = byEvent.get(a.event_id) ?? [];
        list.push(a);
        byEvent.set(a.event_id, list);
      }
      return {
        as_of: asOf,
        point_in_time: asOf !== null,
        items: p.items.map(({ cursor_ts: _c, ...e }) => {
          const list = byEvent.get(e.event_id) ?? [];
          return {
            ...e,
            articles_visible: list[0]?.total ?? 0,
            articles: list.map(({ rn: _rn, total: _t, event_id: _e, ...a }) => a),
          };
        }),
        page: p.page,
      };
    },
  );

  app.get<{
    Querystring: { from?: string; to?: string; as_of?: string; importance?: string; category?: string; limit: number };
  }>(
    "/news/calendar",
    {
      schema: querySchema({
        from: timestampSchema,
        to: timestampSchema,
        as_of: timestampSchema,
        importance: enumSchema(["low", "medium", "high"]),
        category: enumSchema(CATEGORIES),
        limit: { ...limitSchema, default: 200 },
      }),
    },
    async (req) => {
      const f = req.query;
      const now = ctx.now();
      const from = parseTs("from", f.from) ?? new Date(now.getTime() - DAY_MS).toISOString();
      const to = parseTs("to", f.to) ?? new Date(now.getTime() + 60 * DAY_MS).toISOString();
      const asOf = parseTs("as_of", f.as_of) ?? now.toISOString();
      if (Date.parse(to) <= Date.parse(from)) throw badRequest("to must be after from");
      if (Date.parse(to) - Date.parse(from) > 400 * DAY_MS) throw badRequest("from..to may span at most 400 days");
      const q = new Params();
      const outer = [`scheduled_time >= ${q.p(from)}::timestamptz`, `scheduled_time < ${q.p(to)}::timestamptz`];
      if (f.importance) outer.push(`importance = ${q.p(f.importance)}`);
      if (f.category) outer.push(`category = ${q.p(f.category)}`);
      // Latest version of each series known at as_of (point-in-time calendar).
      const rows = await db.query<{ event_id: string; payload: unknown }>(
        `SELECT * FROM (
           SELECT DISTINCT ON (series_key) event_id, series_key, source_id, name, country, category, importance,
                  scheduled_time, release_time, actual, consensus, previous, unit, consensus_status, actual_status,
                  revision_of, status, source_url, release_url, known_at, payload,
                  count(*) OVER (PARTITION BY series_key) AS versions_known
           FROM economic_calendar_events WHERE known_at <= ${q.p(asOf)}::timestamptz
           ORDER BY series_key, known_at DESC, event_id DESC
         ) t WHERE ${outer.join(" AND ")} ORDER BY scheduled_time, series_key LIMIT ${q.p(f.limit)}`,
        q.values,
      );
      return {
        from,
        to,
        as_of: asOf,
        items: rows.map(({ payload, ...r }) => ({
          ...r,
          validation: contracts.check("EconomicCalendarEvent", r.event_id, payload).validation,
        })),
      };
    },
  );
}
