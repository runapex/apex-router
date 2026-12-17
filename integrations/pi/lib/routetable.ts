/**
 * routetable — reads the route arm table (`route_arms`) from the shared model registry ~/.apex-router/models.json
 * (env APEX_MODEL_REGISTRY moves it, as in apex_router.model_registry.default_path).
 *
 * The built-in table is DEFAULT_ROUTE_TABLE in lib/routearm.ts (equal to model_registry.DEFAULTS["route_arms"]).
 * Each bad or missing field gets the built-in value (resolveRouteTable). A read or parse failure gives the built-in
 * table. Never throws: a bad file must never stop a spawn.
 */
import { readFileSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";

import { DEFAULT_ROUTE_TABLE, resolveRouteTable, type RouteTable } from "./routearm.ts";

export function registryPath(env: Record<string, string | undefined> = process.env): string {
	const p = env.APEX_MODEL_REGISTRY;
	return p ? p : join(homedir(), ".apex-router", "models.json");
}

/** The route table from the registry file. `read` is for tests. */
export function loadRouteTable(path?: string, read: (p: string) => string = p => readFileSync(p, "utf8")): RouteTable {
	try {
		const reg = JSON.parse(read(path ?? registryPath())) as unknown;
		const raw = reg !== null && typeof reg === "object" && !Array.isArray(reg) ? (reg as Record<string, unknown>).route_arms : undefined;
		return resolveRouteTable(raw);
	} catch {
		return { ...DEFAULT_ROUTE_TABLE };
	}
}
