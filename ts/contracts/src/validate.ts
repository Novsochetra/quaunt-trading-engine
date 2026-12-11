import { readdirSync, readFileSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { Ajv2020, type ValidateFunction } from "ajv/dist/2020.js";
import addFormats from "ajv-formats";
import type { ContractTitle } from "./generated.js";

export class ContractValidationError extends Error {
  constructor(
    public readonly contract: string,
    public readonly errors: string[],
  ) {
    super(`${contract} payload invalid: ${errors.slice(0, 10).join("; ")}`);
  }
}

function defaultSchemaDir(): string {
  if (process.env.QUANTLAB_REPO_ROOT) return join(process.env.QUANTLAB_REPO_ROOT, "contracts", "schemas");
  return resolve(dirname(fileURLToPath(import.meta.url)), "../../../contracts/schemas");
}

/** Validates payloads against the canonical JSON Schemas (same files the Python side uses). */
export class ContractValidator {
  private readonly ajv: Ajv2020;
  private readonly byTitle = new Map<string, string>();
  private readonly cache = new Map<string, ValidateFunction>();

  constructor(schemaDir: string = defaultSchemaDir()) {
    this.ajv = new Ajv2020({ allErrors: true, strict: false });
    (addFormats as unknown as (a: Ajv2020) => void)(this.ajv);
    for (const file of readdirSync(schemaDir).filter((f) => f.endsWith(".schema.json"))) {
      const schema = JSON.parse(readFileSync(join(schemaDir, file), "utf8"));
      this.ajv.addSchema(schema, file);
      if (file !== "common.schema.json") this.byTitle.set(schema.title, file);
    }
  }

  titles(): string[] {
    return [...this.byTitle.keys()].sort();
  }

  validate<T = unknown>(title: ContractTitle | string, payload: unknown): T {
    let fn = this.cache.get(title);
    if (!fn) {
      const file = this.byTitle.get(title);
      if (!file) throw new Error(`unknown contract ${title}`);
      fn = this.ajv.getSchema(file);
      if (!fn) throw new Error(`schema not compiled: ${file}`);
      this.cache.set(title, fn);
    }
    if (!fn(payload)) {
      const errs = (fn.errors ?? []).map((e) => `${e.instancePath || "<root>"}: ${e.message ?? "invalid"}`);
      throw new ContractValidationError(title, errs);
    }
    return payload as T;
  }
}
