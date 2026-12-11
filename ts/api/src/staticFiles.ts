import { readdirSync, readFileSync } from "node:fs";
import { extname, join } from "node:path";

const CONTENT_TYPES: Record<string, string> = {
  ".html": "text/html; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".js": "text/javascript; charset=utf-8",
  ".svg": "image/svg+xml",
  ".png": "image/png",
  ".ico": "image/x-icon",
};

export interface StaticFile {
  body: Buffer;
  type: string;
}

// Serving only files found at startup means a request path can never reach outside the folder.
export function loadStaticFiles(rootDir: string, folder = ""): Map<string, StaticFile> {
  const files = new Map<string, StaticFile>();

  for (const entry of readdirSync(join(rootDir, folder), { withFileTypes: true })) {
    const path = folder ? `${folder}/${entry.name}` : entry.name;
    const type = CONTENT_TYPES[extname(entry.name)];

    if (entry.name.startsWith(".")) {
      continue;
    }

    if (entry.isDirectory()) {
      for (const [childPath, file] of loadStaticFiles(rootDir, path)) {
        files.set(childPath, file);
      }
    } else if (type) {
      files.set(path, { body: readFileSync(join(rootDir, path)), type });
    }
  }

  return files;
}
