// Generates TypeScript types from the canonical JSON Schemas in contracts/schemas.
// Usage: node scripts/gen.mjs [--check]
import { existsSync, readdirSync, readFileSync, writeFileSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { compile } from "json-schema-to-typescript";

const here = dirname(fileURLToPath(import.meta.url));
const schemaDir = resolve(here, "../../../contracts/schemas");
const outFile = resolve(here, "../src/generated.ts");
const check = process.argv.includes("--check");

const files = readdirSync(schemaDir)
  .filter((f) => f.endsWith(".schema.json"))
  .sort();
const schemas = Object.fromEntries(files.map((f) => [f, JSON.parse(readFileSync(join(schemaDir, f), "utf8"))]));

// Resolve cross-file refs by inlining $defs from common.schema.json as named definitions.
function rewriteRefs(node) {
  if (Array.isArray(node)) return node.map(rewriteRefs);
  if (node && typeof node === "object") {
    // A $ref with sibling keywords (e.g. description) would become a new anonymous type; keep only the ref.
    if (typeof node.$ref === "string" && node.$ref.startsWith("common.schema.json#/$defs/")) {
      return { $ref: `#/$defs/${node.$ref.split("/").pop()}` };
    }
    const out = {};
    for (const [k, v] of Object.entries(node)) {
      if (k === "$ref" && typeof v === "string" && v.startsWith("common.schema.json#/$defs/")) {
        out.$ref = `#/$defs/${v.split("/").pop()}`;
      } else {
        out[k] = rewriteRefs(v);
      }
    }
    return out;
  }
  return node;
}

const commonDefs = schemas["common.schema.json"].$defs;
const titles = [];
let output =
  "/* eslint-disable */\n// GENERATED FILE - DO NOT EDIT. Source: contracts/schemas/*.schema.json\n// Regenerate with: pnpm contracts:gen\n\n";
// Common definitions once.
const commonOnly = {
  title: "CommonDefinitions",
  type: "object",
  additionalProperties: false,
  properties: Object.fromEntries(Object.keys(commonDefs).map((k) => [k, { $ref: `#/$defs/${k}` }])),
  $defs: Object.fromEntries(Object.entries(commonDefs).map(([k, v]) => [k, { ...rewriteRefs(v), title: k }])),
};
output += await compile(commonOnly, "CommonDefinitions", {
  bannerComment: "",
  additionalProperties: false,
  unreachableDefinitions: true,
  format: true,
});
for (const file of files) {
  if (file === "common.schema.json") continue;
  const schema = rewriteRefs(structuredClone(schemas[file]));
  delete schema.$id;
  // Reference common defs; declareExternallyReferenced=false avoids duplicate declarations.
  schema.$defs = {
    ...Object.fromEntries(Object.entries(commonDefs).map(([k, v]) => [k, { ...rewriteRefs(v), title: k, tsType: k }])),
    ...(schema.$defs ?? {}),
  };
  titles.push(schema.title);
  output +=
    "\n" +
    (await compile(schema, schema.title, {
      bannerComment: "",
      additionalProperties: false,
      declareExternallyReferenced: false,
      format: true,
    }));
}
output += `\nexport const CONTRACT_TITLES = ${JSON.stringify(titles, null, 2)} as const;\nexport type ContractTitle = (typeof CONTRACT_TITLES)[number];\n`;

if (check) {
  const current = existsSync(outFile) ? readFileSync(outFile, "utf8") : "";
  if (current !== output) {
    console.error("src/generated.ts is stale. Run: pnpm contracts:gen");
    process.exit(1);
  }
  console.log("TS contracts up to date");
} else {
  writeFileSync(outFile, output);
  console.log(`Generated ${titles.length} contract types -> ${outFile}`);
}
