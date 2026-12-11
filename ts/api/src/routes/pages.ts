import { existsSync } from "node:fs";
import { join } from "node:path";
import type { FastifyInstance, FastifyReply } from "fastify";
import { ApiError } from "../http.js";
import { loadStaticFiles, type StaticFile } from "../staticFiles.js";

function sendFile(reply: FastifyReply, files: Map<string, StaticFile>, path: string) {
  const file = files.get(path);

  if (!file) {
    throw new ApiError(404, "not_found", "no such file");
  }

  return reply.header("Cache-Control", "no-cache").type(file.type).send(file.body);
}

export function pageRoutes(app: FastifyInstance, classicDir: string, dashboardDir: string) {
  const classicFiles = loadStaticFiles(classicDir);
  const isDashboardBuilt = existsSync(join(dashboardDir, "index.html"));
  const dashboardFiles = isDashboardBuilt ? loadStaticFiles(dashboardDir) : classicFiles;

  app.get("/", (_request, reply) => sendFile(reply, dashboardFiles, "index.html"));
  app.get<{ Params: { "*": string } }>("/app/*", (request, reply) =>
    sendFile(reply, dashboardFiles, request.params["*"]),
  );

  app.get("/classic", (_request, reply) => sendFile(reply, classicFiles, "index.html"));
  app.get<{ Params: { "*": string } }>("/static/*", (request, reply) =>
    sendFile(reply, classicFiles, request.params["*"]),
  );
}
