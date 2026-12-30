/**
 * Session facts file (C1). The compaction ledger keeps active rules and open NO-GO findings always. Items over
 * their budget (ids, closed NO-GO, ended rules) go to one Markdown file per session, one item per line, so
 * the agent can look them up with grep after a compaction. The pinned block gives the path.
 * File: <APEX_COMPACT_FACTS_DIR or ~/.apex-router/pi-compact-facts>/<session id>.md, mode 0600, dir 0700.
 * Append only; a line that is in the file already is not written again. Files not written for 30 days are
 * deleted (pruneFacts).
 */
import { appendFileSync, chmodSync, existsSync, mkdirSync, readdirSync, readFileSync, statSync, unlinkSync } from "node:fs";
import { dirname, join } from "node:path";

export const FACTS_KEEP_DAYS = 30;
const HEADER =
	"# apex-compact session facts\n\nItems that the compaction ledger moved out of the summary: ids over the id budget, closed NO-GO\n" +
	"findings and ended rules. One item for each line: label, kind, (status), source entry id, verbatim text.\n\n";

/** The facts file of one session. The session id is cut to safe characters. */
export function factsPath(dir: string, sessionId: string): string {
	const safe = (sessionId || "no-session").replace(/[^A-Za-z0-9_.-]/g, "_").replace(/\.{2,}/g, "_").slice(0, 120);
	return join(dir, `${safe}.md`);
}

/** Append the new lines. Returns the count of lines added. Throws on an I/O error. */
export function appendFacts(path: string, lines: readonly string[]): number {
	mkdirSync(dirname(path), { recursive: true, mode: 0o700 });
	const had = existsSync(path);
	const old = had ? new Set(readFileSync(path, "utf8").split("\n")) : new Set<string>();
	const add = [...new Set(lines.map(l => l.replace(/\n/g, " ")))].filter(l => !old.has(l));
	if (!add.length && had) return 0;
	appendFileSync(path, `${had ? "" : HEADER}${add.map(l => `${l}\n`).join("")}`, { mode: 0o600 });
	if (!had) chmodSync(path, 0o600);
	return add.length;
}

/** Delete facts files (*.md) not written for more than `keepDays`. Never throws. */
export function pruneFacts(dir: string, now: number, keepDays: number = FACTS_KEEP_DAYS): void {
	try {
		for (const f of readdirSync(dir)) {
			if (!f.endsWith(".md")) continue;
			try {
				if (now - statSync(join(dir, f)).mtimeMs > keepDays * 86_400_000) unlinkSync(join(dir, f));
			} catch {
				/* gone already */
			}
		}
	} catch {
		/* no dir yet */
	}
}
