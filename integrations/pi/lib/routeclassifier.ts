/**
 * routeclassifier — a local class for a sub-agent brief before the spawn: task class (xclass), test oracle, task type.
 *
 * SHADOW MODE: agent_spawn writes the result to meta.json (pred_xclass, pred_test_oracle, pred_task_type). It
 * changes no model, no thinking and no gate. The job record then compares the classes with the outcome labels.
 *
 * Method (scripts/train_route_classifier.py): text = "role: <agent>\n" + the first 2,000 characters of the brief;
 * e = the nomic-embed-text embedding of "classification: " + text from the local Ollama; for each head the
 * class with the highest score of W·e + b. Measured (5 folds grouped by folder, reference "sonnet and gpt
 * agree"): xclass 0.89, test oracle 0.94, task type 0.77; 46 ms for one brief with a warm model.
 *
 * TF-IDF fallback: the optional key "tfidf" of the model file holds single tokens, idf and one logistic head for each
 * target (grouped CV: xclass 0.88, test oracle 0.93, task type 0.70; less than 1 ms; no network). predictBrief uses it only when the embedding
 * path gives no result (Ollama off, time limit, bad reply). The result field pred_source tells "embed" or "tfidf".
 *
 * Privacy: the brief goes only to a loopback URL. Any other URL gives no call. Time limit: one budget of 400 ms for the
 * model load, the embedding call and the fallback (the call gets 400 ms less the load time less a reserve of 20 ms). A
 * call to a model that Ollama unloaded is slower and gives no embedding result (the request goes on and loads the model).
 * Never throws: each failure gives null. Off: APEX_CLASSIFIER=0.
 */
import { readFileSync, statSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";

export const CLASSIFIER_VERSION = 1;
export const DEFAULT_EMBED_URL = "http://127.0.0.1:11434/api/embeddings";
export const DEFAULT_TIMEOUT_MS = 400;
export const MAX_MODEL_BYTES = 4 * 1024 * 1024;
export const MAX_REPLY_BYTES = 256 * 1024;
export const KEEP_ALIVE = "24h";
/** Part of the 400 ms that stays for the TF-IDF fallback (it takes less than 1 ms). */
export const FALLBACK_RESERVE_MS = 20;
export const MAX_TFIDF_TOKENS = 4000;
const TOKEN_RE = /^[a-z0-9_]{2,24}$/;
const HEX_RE = /^[0-9a-f]{8,}$/;
const NAME_RE = /^[\w.-]{1,32}$/;
const LOOPBACK = new Set(["127.0.0.1", "localhost", "[::1]"]);

export type Head = { classes: string[]; W: number[][]; b: number[] };
export type Tfidf = { tokens: string[]; index: Map<string, number>; idf: number[]; heads: Record<string, Head> };
export type Classifier = { version: number; embedding_model: string; prompt_prefix: string; text_max_chars: number; dim: number; heads: Record<string, Head>; tfidf?: Tfidf };
export type PredSource = "embed" | "tfidf";
export type Prediction = { pred_xclass?: string; pred_test_oracle?: string; pred_task_type?: string; pred_source?: PredSource };
export type FetchLike = (url: string, init: { method: string; headers: Record<string, string>; body: string; redirect: "error" }) => Promise<{ ok: boolean; text: () => Promise<string> }>;

export const modelPath = (env: Record<string, string | undefined> = process.env): string =>
	env.APEX_CLASSIFIER_MODEL || join(homedir(), ".apex-router", "route_classifier", "model.json");

const finite = (x: unknown): x is number => typeof x === "number" && Number.isFinite(x);

/** One head: 2 to 32 enum class names, one finite row of size dim for each class, one finite bias. Else null. */
function parseHead(h0: unknown, dim: number): Head | null {
	const h = h0 as { classes?: unknown; W?: unknown; b?: unknown };
	if (!h || typeof h !== "object" || !Array.isArray(h.classes) || !Array.isArray(h.W) || !Array.isArray(h.b)) return null;
	const k = h.classes.length;
	if (k < 2 || k > 32 || h.W.length !== k || h.b.length !== k) return null;
	if (!h.classes.every(c => typeof c === "string" && NAME_RE.test(c))) return null;
	if (!h.b.every(finite)) return null;
	for (const row of h.W) if (!Array.isArray(row) || row.length !== dim || !row.every(finite)) return null;
	return { classes: h.classes as string[], W: h.W as number[][], b: h.b as number[] };
}

/** The optional "tfidf" part: 1 to 4,000 unique single tokens of the token rule, idf > 0, heads of size tokens. Else null. */
export function parseTfidf(raw: unknown): Tfidf | null {
	try {
		if (raw === null || typeof raw !== "object" || Array.isArray(raw)) return null;
		const t = raw as { tokens?: unknown; idf?: unknown; heads?: unknown };
		if (!Array.isArray(t.tokens) || !Array.isArray(t.idf)) return null;
		const n = t.tokens.length;
		if (n < 1 || n > MAX_TFIDF_TOKENS || t.idf.length !== n) return null;
		const index = new Map<string, number>();
		for (const [i, w] of t.tokens.entries()) {
			if (typeof w !== "string" || !TOKEN_RE.test(w) || HEX_RE.test(w) || index.has(w)) return null;
			index.set(w, i);
		}
		if (!t.idf.every(x => finite(x) && x > 0 && x < 1000)) return null;
		if (t.heads === null || typeof t.heads !== "object" || Array.isArray(t.heads)) return null;
		const heads: Record<string, Head> = {};
		for (const [name, h0] of Object.entries(t.heads as Record<string, unknown>)) {
			if (!NAME_RE.test(name)) return null;
			const h = parseHead(h0, n);
			if (!h) return null;
			heads[name] = h;
		}
		if (Object.keys(heads).length === 0) return null;
		return { tokens: t.tokens as string[], index, idf: t.idf as number[], heads };
	} catch {
		return null;
	}
}

/** Check the model file content. A bad file gives null (no class is better than a wrong class). A bad "tfidf" part makes the whole file bad. */
export function parseClassifier(raw: unknown): Classifier | null {
	try {
		if (raw === null || typeof raw !== "object" || Array.isArray(raw)) return null;
		const m = raw as Record<string, unknown>;
		const dim = m.dim;
		if (m.version !== CLASSIFIER_VERSION || !Number.isInteger(dim) || (dim as number) < 1 || (dim as number) > 8192) return null;
		if (typeof m.embedding_model !== "string" || !/^[\w.:\/-]{1,80}$/.test(m.embedding_model)) return null;
		if (typeof m.prompt_prefix !== "string" || m.prompt_prefix.length > 80) return null;
		const max = m.text_max_chars;
		if (!Number.isInteger(max) || (max as number) < 1 || (max as number) > 20_000) return null;
		if (m.heads === null || typeof m.heads !== "object" || Array.isArray(m.heads)) return null;
		const heads: Record<string, Head> = {};
		for (const [name, h0] of Object.entries(m.heads as Record<string, unknown>)) {
			const h = parseHead(h0, dim as number);
			if (!h) return null;
			heads[name] = h;
		}
		if (Object.keys(heads).length === 0) return null;
		let tfidf: Tfidf | undefined;
		if (m.tfidf !== undefined) {
			const t = parseTfidf(m.tfidf);
			if (!t) return null;
			tfidf = t;
		}
		return { version: CLASSIFIER_VERSION, embedding_model: m.embedding_model, prompt_prefix: m.prompt_prefix, text_max_chars: max as number, dim: dim as number, heads, ...(tfidf ? { tfidf } : {}) };
	} catch {
		return null;
	}
}

let cache: { path: string; mtimeMs: number; size: number; model: Classifier | null } | undefined;
/** The model from the file, cached by path, mtime and size. Null when the file is absent, too large or bad. */
export function loadClassifier(path: string = modelPath()): Classifier | null {
	try {
		const st = statSync(path);
		if (cache && cache.path === path && cache.mtimeMs === st.mtimeMs && cache.size === st.size) return cache.model;
		const model = st.size > MAX_MODEL_BYTES ? null : parseClassifier(JSON.parse(readFileSync(path, "utf8")));
		cache = { path, mtimeMs: st.mtimeMs, size: st.size, model };
		return model;
	} catch {
		return null;
	}
}

/** The first n code points of s, as a Python str slice gives them (String.slice counts UTF-16 units; xval h0fe). */
export function headCodePoints(s: string, n: number): string {
	if (s.length <= n) return s;
	let i = 0;
	for (let k = 0; k < n && i < s.length; k++) i += s.codePointAt(i)! > 0xffff ? 2 : 1;
	return s.slice(0, i);
}

/** The same text rule as scripts/train_route_classifier.py make_text (the cut counts code points). */
export const classifierText = (agent: string, task: string, maxChars: number): string => `role: ${agent}\n` + headCodePoints(String(task), maxChars);

/** The class with the highest score for each head. A wrong embedding size gives null. */
export function classify(model: Classifier, embedding: unknown): Record<string, string> | null {
	if (!Array.isArray(embedding) || embedding.length !== model.dim || !embedding.every(finite)) return null;
	const out: Record<string, string> = {};
	for (const [name, h] of Object.entries(model.heads)) {
		let best = 0;
		let bestScore = Number.NEGATIVE_INFINITY;
		for (let k = 0; k < h.classes.length; k++) {
			const w = h.W[k]!;
			let s = h.b[k]!;
			for (let i = 0; i < w.length; i++) s += w[i]! * (embedding[i] as number);
			if (s > bestScore) {
				bestScore = s;
				best = k;
			}
		}
		out[name] = h.classes[best]!;
	}
	return out;
}

/** The token rule of scripts/train_route_classifier.py tokenize: lower case, maximal runs of [a-z0-9_] of 2 to 24 characters, no run of 8+ hex characters. */
export function tfidfTokens(text: string): string[] {
	const out: string[] = [];
	for (const t of String(text).toLowerCase().match(/[a-z0-9_]+/g) ?? []) if (t.length >= 2 && t.length <= 24 && !HEX_RE.test(t)) out.push(t);
	return out;
}

/** Pure: the class with the highest score of W·x + b for each TF-IDF head; x = sublinear tf × idf with L2 length 1. */
export function classifyText(t: Tfidf, text: string): Record<string, string> {
	const count = new Map<number, number>();
	for (const w of tfidfTokens(text)) {
		const i = t.index.get(w);
		if (i !== undefined) count.set(i, (count.get(i) ?? 0) + 1);
	}
	const x: [number, number][] = [];
	let sq = 0;
	for (const [i, c] of count) {
		const v = (1 + Math.log(c)) * t.idf[i]!;
		x.push([i, v]);
		sq += v * v;
	}
	const norm = Math.sqrt(sq);
	const out: Record<string, string> = {};
	for (const [name, h] of Object.entries(t.heads)) {
		let best = 0;
		let bestScore = Number.NEGATIVE_INFINITY;
		for (let k = 0; k < h.classes.length; k++) {
			const w = h.W[k]!;
			let s = h.b[k]!;
			if (norm > 0) for (const [i, v] of x) s += w[i]! * (v / norm);
			if (s > bestScore) {
				bestScore = s;
				best = k;
			}
		}
		out[name] = h.classes[best]!;
	}
	return out;
}

/** True only for http://127.0.0.1, http://localhost or http://[::1] with no user info. */
export function isLoopbackUrl(url: string): boolean {
	try {
		const u = new URL(url);
		return u.protocol === "http:" && LOOPBACK.has(u.hostname) && u.username === "" && u.password === "";
	} catch {
		return false;
	}
}

export type PredictDeps = { env?: Record<string, string | undefined>; fetch?: FetchLike; load?: () => Classifier | null; timeoutMs?: number; now?: () => number };

/**
 * Pure: the time limit of the embedding call in ms, or 0 for "no call". One budget of DEFAULT_TIMEOUT_MS covers the
 * model load, the embedding call and the fallback (xval h0fe): the call gets what stays after the load time and the
 * reserve. The env value and the test value can only make it shorter (xval waf6).
 */
export function embedBudgetMs(elapsedMs: number, envMs: string | undefined, depsMs: number | undefined): number {
	const ms0 = Number(envMs);
	const want = depsMs ?? (Number.isFinite(ms0) && ms0 >= 1 ? ms0 : DEFAULT_TIMEOUT_MS);
	const left = DEFAULT_TIMEOUT_MS - FALLBACK_RESERVE_MS - (Number.isFinite(elapsedMs) && elapsedMs > 0 ? elapsedMs : 0);
	const ms = Math.min(want, left);
	return Number.isFinite(ms) && ms >= 1 ? ms : 0;
}

const toPrediction = (got: Record<string, string>, source: PredSource): Prediction | null => {
	const p: Prediction = {
		...(got.xclass ? { pred_xclass: got.xclass } : {}),
		...(got.has_test_oracle ? { pred_test_oracle: got.has_test_oracle } : {}),
		...(got.task_type ? { pred_task_type: got.task_type } : {}),
	};
	return Object.keys(p).length ? { ...p, pred_source: source } : null;
};

/** The embedding path: classes, or null (not a loopback URL, no fetch, time limit, bad reply, throw). Never throws. */
async function embedClasses(model: Classifier, agent: string, task: string, env: Record<string, string | undefined>, deps: PredictDeps, ms: number): Promise<Record<string, string> | null> {
	try {
		if (!(ms >= 1)) return null;
		const url = env.APEX_CLASSIFIER_URL || DEFAULT_EMBED_URL;
		if (!isLoopbackUrl(url)) return null;
		const f = deps.fetch ?? (globalThis.fetch as unknown as FetchLike);
		if (typeof f !== "function") return null;
		// keep_alive: Ollama keeps the embedding model loaded for 24 h (370 MB), so a spawn rarely meets a cold load.
		const body = JSON.stringify({ model: model.embedding_model, prompt: model.prompt_prefix + classifierText(agent, task, model.text_max_chars), keep_alive: KEEP_ALIVE });
		const call = (async () => {
			const r = await f(url, { method: "POST", headers: { "content-type": "application/json" }, body, redirect: "error" });
			if (!r.ok) return null;
			const text = await r.text();
			if (text.length > MAX_REPLY_BYTES) return null;
			return classify(model, (JSON.parse(text) as { embedding?: unknown }).embedding);
		})();
		call.catch(() => {}); // a late failure after the time limit must not be unhandled
		let timer: ReturnType<typeof setTimeout> | undefined;
		const limit = new Promise<null>(resolve => {
			timer = setTimeout(() => resolve(null), ms);
		});
		// The request is not aborted at the limit: a cold Ollama then still loads the model for the next spawn.
		return await Promise.race([call, limit]).finally(() => timer && clearTimeout(timer));
	} catch {
		return null;
	}
}

/**
 * Classes for one brief, or null (off, no model file, no result from both paths). Never throws.
 * First the embedding path; when it gives no result, the local TF-IDF part of the model file (no network).
 */
export async function predictBrief(agent: string, task: string, deps: PredictDeps = {}): Promise<Prediction | null> {
	try {
		const env = deps.env ?? process.env;
		if (env.APEX_CLASSIFIER === "0") return null;
		const now = deps.now ?? (() => performance.now());
		const t0 = now();
		const model = (deps.load ?? (() => loadClassifier(modelPath(env))))();
		if (!model) return null;
		// One budget: a slow model load (first call, large file) makes the embedding limit shorter, or skips the call.
		const got = await embedClasses(model, agent, task, env, deps, embedBudgetMs(now() - t0, env.APEX_CLASSIFIER_TIMEOUT_MS, deps.timeoutMs));
		if (got) return toPrediction(got, "embed");
		if (!model.tfidf) return null;
		return toPrediction(classifyText(model.tfidf, classifierText(agent, task, model.text_max_chars)), "tfidf");
	} catch {
		return null;
	}
}
