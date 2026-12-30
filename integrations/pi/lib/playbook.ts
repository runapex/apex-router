/**
 * Playbook index for the system prompt. Pure Node: no pi imports.
 *
 * The store (`apex-router playbook`, src/apex_router/playbook.py) holds scripts and notes of earlier work. This file
 * reads the entry.json files and makes one short prompt section, so that an agent knows which scripts exist before it
 * writes one again. Measured 2026-12-22 (session files that changed in 14 days): 4,726 bash calls held an inline script, 58 % of all bash characters.
 *
 * Text rules: one line for each entry, name order (the text changes only when an entry changes), a line limit, and no
 * control character or angle bracket from a description (an agent can write a description).
 */
import { lstatSync, readdirSync, readFileSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";

export const PLAYBOOK_MAX_LINES = 30;
const NAME_RE = /^[a-z0-9][a-z0-9-]{0,39}$/;
const DESC_MAX = 120;

// Keep these closed lists equal to src/apex_router/playbook.py.
const ARTIFACT_TYPES = ["text", "json", "file", "script", "pr", "pr-status", "ci-status", "jira-ticket", "worktree", "diff",
	"test-result", "gate-result", "review-result", "commit", "report", "model-list", "session-stats", "deployment", "traffic", "policy",
	"pr-id", "review-bundle"] as const;
const SYSTEMS = ["local", "git", "stash", "jenkins", "jira", "avenger", "thor", "pce", "ven", "dev-box", "pi",
	"apex-router", "confluence", "ollama", "azure", "github", "vcenter"] as const;
const AUTH = ["none", "ssh", "stash-token", "jenkins-token", "jira-token", "api-key", "bearer-token", "basic", "sso", "entra"] as const;
const EFFECTS = ["read", "write-local", "write-remote"] as const;
const XCLASSES = ["X0", "X1", "X2", "X3"] as const;
const TYPED_LISTS = { inputs: ARTIFACT_TYPES, outputs: ARTIFACT_TYPES, systems: SYSTEMS, auth: AUTH, effects: EFFECTS };

export interface PlaybookEntry {
	name: string;
	desc: string;
	cases: Record<string, { file: string; desc?: string }>;
	inputs?: (typeof ARTIFACT_TYPES)[number][];
	outputs?: (typeof ARTIFACT_TYPES)[number][];
	systems?: (typeof SYSTEMS)[number][];
	auth?: (typeof AUTH)[number][];
	effects?: (typeof EFFECTS)[number][];
	xclass?: (typeof XCLASSES)[number];
}

function validMetadata(e: Record<string, unknown>): boolean {
	for (const [field, allowed] of Object.entries(TYPED_LISTS)) {
		if (!Object.hasOwn(e, field)) continue;
		const values = e[field];
		if (!Array.isArray(values) || values.some(v => typeof v !== "string" || !(allowed as readonly string[]).includes(v))
			|| new Set(values).size !== values.length) return false;
	}
	return !Object.hasOwn(e, "xclass") || (typeof e.xclass === "string" && (XCLASSES as readonly string[]).includes(e.xclass));
}

const scope = (e: PlaybookEntry): string => (["systems", "effects"] as const)
	.filter(k => Object.hasOwn(e, k))
	.map(k => ` ${k}=${[...e[k]!].sort().join(",") || "-"}`).join("");

export const playbookEnabled = (env: Record<string, string | undefined> = process.env): boolean => env.APEX_PLAYBOOK !== "0";

export const playbookRoot = (env: Record<string, string | undefined> = process.env): string =>
	env.APEX_PLAYBOOK_DIR || join(homedir(), ".apex-router", "playbooks");

const clean = (v: string): string => v.replace(/[\u0000-\u001f\u007f<>`]/g, " ").replace(/\s+/g, " ").trim().slice(0, DESC_MAX);

/** One line for each valid entry: `name: desc [cases] systems=... effects=...`. Skip bad entries. */
export function playbookLines(root: string, maxLines = PLAYBOOK_MAX_LINES): string[] {
	let names: string[];
	try {
		names = readdirSync(root).filter(n => NAME_RE.test(n)).sort();
	} catch {
		return [];
	}
	const out: string[] = [];
	for (const name of names) {
		if (out.length >= maxLines) break;
		try {
			const p = join(root, name, "entry.json");
			// a symlink (the entry folder or entry.json) can point out of the store: skip it (xval 6vve P1)
			if (!lstatSync(join(root, name)).isDirectory() || !lstatSync(p).isFile()) continue;
			const e = JSON.parse(readFileSync(p, "utf8"));
			if (!e || e.name !== name || typeof e.desc !== "string" || !e.cases || typeof e.cases !== "object" || Array.isArray(e.cases)) continue;
			if (!validMetadata(e)) continue;
			const cases = Object.keys(e.cases).filter(c => NAME_RE.test(c)).sort();
			const desc = clean(e.desc);
			if (!cases.length || !desc) continue;
			out.push(`${name}: ${desc} [${cases.join(", ")}]${scope(e)}`);
		} catch {
			continue;
		}
	}
	return out;
}

/** The prompt section, or "" when the store is empty or off. */
export function playbookSection(env: Record<string, string | undefined> = process.env, maxLines = PLAYBOOK_MAX_LINES): string {
	if (!playbookEnabled(env)) return "";
	const lines = playbookLines(playbookRoot(env), maxLines);
	if (!lines.length) return "";
	return [
		"Stored scripts of earlier work (playbooks). Use one before you write the same script again.",
		"- Read: `apex-router playbook show <name>` (cases, notes). Run: `apex-router playbook run <name> [--case <case>] [-- <args>]`.",
		"- Search: `apex-router playbook find <words>`.",
		"- When you write a script of 15 lines or more for the second time, store it: `apex-router playbook add <name> --file <file> --desc \"<text>\"`. For a variant, add `--case <case>`.",
		"- When a stored script fails or needs a change, correct it with `add` and write the cause with `apex-router playbook note <name> \"<text>\"`.",
		"Entries (name: description [cases] systems=... effects=...; the last two only when set):",
		...lines.map(l => `- ${l}`),
	].join("\n");
}
