import { readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { EventList } from "../src/sections/shared/EventList";

const SOURCE_DIR = fileURLToPath(new URL("../src", import.meta.url));

describe("untrusted news text", () => {
  it("shows markup as text and never links to a script address", () => {
    const event = {
      event_id: "synthetic",
      verification_status: "unverified",
      category: "other",
      canonical_title: "<script>alert(1)</script>",
      first_discovered_at: "2026-01-01T00:00:00Z",
      article_count: 1,
      articles: [{ url: "javascript:alert(1)", headline: "synthetic", source_name: "feed", source_type: "other" }],
    };
    const page = renderToStaticMarkup(<EventList events={[event]} />);

    expect(page).toContain("&lt;script&gt;");
    expect(page).not.toContain("<script>");
    expect(page).not.toContain("href");
  });

  it("no source file writes raw HTML", () => {
    const files = readdirSync(SOURCE_DIR, { recursive: true, encoding: "utf8" }).filter((file) => /\.tsx?$/.test(file));
    const unsafeFiles = files.filter((file) =>
      /dangerouslySetInnerHTML|\.innerHTML|insertAdjacentHTML|\beval\(/.test(
        readFileSync(join(SOURCE_DIR, file), "utf8"),
      ),
    );

    expect(files.length).toBeGreaterThan(20);
    expect(unsafeFiles).toEqual([]);
  });
});
