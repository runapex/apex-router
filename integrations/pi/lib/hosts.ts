// Owner host names from local configuration. The repo holds no employer host name.
// File: ~/.apex-router/hosts.json (git does not track it; APEX_HOSTS_FILE sets another path).
// An env variable wins over the file. Same keys and rules as src/apex_router/hosts.py.
// A missing, bad or empty value gives "" (not configured): the caller does nothing. Never throws.
import { readFileSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";

export const HOST_ENV: Record<string, string> = {
	stash: "APEX_STASH_URL", jira: "APEX_JIRA_URL", confluence: "APEX_CONFLUENCE_URL",
	jenkins: "APEX_JENKINS_URL", jenkins_suffix: "APEX_JENKINS_SUFFIX", jenkins_user: "APEX_JENKINS_USER",
};
const HOST_RE = /^(?=.{1,253}$)[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?)+$/;
const USER_RE = /^[A-Za-z0-9._@+-]{1,128}$/;

export function hostsFile(): string {
	return process.env.APEX_HOSTS_FILE || join(homedir(), ".apex-router", "hosts.json");
}

function norm(key: string, raw: unknown): string {
	if (typeof raw !== "string") return "";
	let v = raw.trim();
	if (key === "jenkins_user") return USER_RE.test(v) ? v : "";
	v = v.toLowerCase();
	if (key === "jenkins_suffix") return v.startsWith(".") && HOST_RE.test(v.slice(1)) ? v : "";
	if (v.startsWith("https://")) v = v.slice("https://".length);
	v = v.replace(/\/+$/, "");
	return HOST_RE.test(v) ? v : "";
}

export function hostValue(key: string): string {
	const name = HOST_ENV[key];
	if (!name) return "";
	const env = process.env[name];
	if (env !== undefined && env.trim()) return norm(key, env);
	try {
		const data = JSON.parse(readFileSync(hostsFile(), "utf8"));
		return data && typeof data === "object" && !Array.isArray(data) ? norm(key, data[key]) : "";
	} catch {
		return "";
	}
}

export function escapeRe(s: string): string {
	return s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}
