import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtempSync, mkdirSync, realpathSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { readNotesSelection, repoKey, selectNotes } from "../lib/notes.ts";
import { runGit } from "../lib/agents.ts";

function repo() {
    const cwd = realpathSync(mkdtempSync(join(tmpdir(), "notes-scope-")));
    runGit(["init", "-q", cwd], 1500);
    const git = (...args: string[]) => runGit(["-C", cwd, ...args], 1500).trim();
    git("config", "user.email", "test@example.org");
    git("config", "user.name", "Test");
    writeFileSync(join(cwd, "a.py"), "one\n");
    git("add", "a.py"); git("commit", "-qm", "initial");
    return { cwd, git, commit: git("rev-parse", "HEAD"), branch: git("symbolic-ref", "--short", "HEAD") };
}

test("scope filters paths and branch; legacy notes and 12-note limit stay valid", () => {
    const { cwd, branch } = repo();
    const notes = [{ text: "legacy" }, { text: "match", paths: ["src/**/*.py"], branch },
        { text: "other path", paths: ["docs/**"] }, { text: "other branch", branch: "wrong" }];
    const ctx = { task: "Fix src/lib/a.py.", cwd, git: runGit };
    assert.deepEqual(selectNotes(notes, ctx), { lines: ["legacy", "match"], stale: 0, branchSkipped: 1 });
    assert.equal(selectNotes(Array.from({ length: 20 }, () => ({ text: "x" })), ctx).lines.length, 12);
});

test("stale citations: committed, dirty, reverted, invalid commit and git timeout", () => {
    const { cwd, git, commit } = repo();
    const ctx = { task: "a.py", cwd, git: runGit };
    const note = { text: "fact", commit, check: "a.py:1" };
    assert.deepEqual(selectNotes([note], ctx), { lines: ["fact"], stale: 0, branchSkipped: 0 });
    writeFileSync(join(cwd, "a.py"), "two\n");
    assert.deepEqual(selectNotes([note], ctx), { lines: [], stale: 1, branchSkipped: 0 });
    git("add", "a.py"); git("commit", "-qm", "change");
    assert.equal(selectNotes([note], ctx).stale, 1);
    git("revert", "--no-edit", "HEAD");
    assert.equal(selectNotes([note], ctx).stale, 1);
    assert.equal(selectNotes([{ ...note, commit: "f".repeat(40) }], ctx).stale, 1);
    assert.equal(selectNotes([note], { ...ctx, git: () => { throw new Error("timeout"); } }).stale, 1);
    assert.equal(selectNotes([{ text: "a.py:1 is cited", commit }], ctx).stale, 1);
    assert.equal(selectNotes([{ text: "Fact (a.py:1)", commit }], ctx).stale, 1);
    mkdirSync(join(cwd, "subdir"));
    assert.equal(selectNotes([note], { ...ctx, cwd: join(cwd, "subdir") }).stale, 1);
    assert.equal(selectNotes([note], { ...ctx, deadlineMs: Date.now() - 1 }).stale, 1);
    assert.deepEqual(selectNotes([{ text: "command", commit, check: "pytest" }], ctx), { lines: ["command"], stale: 0, branchSkipped: 0 });
});

test("P2-1: resolve bare and subfolder-relative citations by unique tracked suffix", () => {
    const { cwd, git } = repo();
    mkdirSync(join(cwd, "src", "lib"), { recursive: true });
    writeFileSync(join(cwd, "src", "lib", "fact.py"), "one\n");
    git("add", "."); git("commit", "-qm", "nested file");
    const commit = git("rev-parse", "HEAD");
    const ctx = { task: "Fix src/lib/fact.py", cwd, git: runGit };
    for (const check of ["fact.py:1", "lib/fact.py:1", "src/lib/fact.py:1"]) {
        const note = { text: "nested fact", commit, check };
        assert.deepEqual(selectNotes([note], ctx).lines, ["nested fact"]);
    }
    writeFileSync(join(cwd, "src", "lib", "fact.py"), "two\n");
    for (const check of ["fact.py:1", "lib/fact.py:1"]) {
        const result = selectNotes([{ text: "nested fact", commit, check }], ctx);
        assert.deepEqual(result.lines, []);
        assert.equal(result.stale, 1);
    }
    git("add", "."); git("commit", "-qm", "nested change");
    git("revert", "--no-edit", "HEAD");
    assert.equal(selectNotes([{ text: "fact.py:1 changed", commit }], ctx).stale, 1);
});

test("P2-1: missing and ambiguous citation suffixes give no stale evidence; the note is sent", () => {
    const { cwd, git } = repo();
    for (const folder of ["src", "other"]) {
        mkdirSync(join(cwd, folder));
        writeFileSync(join(cwd, folder, "fact.py"), "one\n");
    }
    git("add", "."); git("commit", "-qm", "ambiguous files");
    const commit = git("rev-parse", "HEAD");
    writeFileSync(join(cwd, "src", "fact.py"), "two\n");
    const ctx = { task: "Fix src/fact.py", cwd, git: runGit };
    for (const check of ["fact.py:1", "missing.py:1", "rc/fact.py:1"]) {
        const result = selectNotes([{ text: "unknown fact", commit, check }], ctx);
        assert.deepEqual(result.lines, ["unknown fact"], check);
        assert.equal(result.stale, 0, check);
    }
    // one resolved citation that changed is enough: an unknown one next to it does not hide it
    assert.equal(selectNotes([{ text: "mixed fact", commit, check: "src/fact.py:1 missing.py:2" }], ctx).stale, 1);
    assert.equal(selectNotes([{ text: "known fact", commit, check: "src/fact.py:1" }], ctx).stale, 1);
    // no resolved citation must not run log or diff on the whole repo: a change elsewhere is no evidence
    writeFileSync(join(cwd, "other", "unrelated.txt"), "x\n"); git("add", "."); git("commit", "-qm", "unrelated");
    assert.deepEqual(selectNotes([{ text: "still unknown", commit, check: "missing.py:1" }], ctx).lines, ["still unknown"]);
});

test("P2-2: URL ports and extensionless tokens are not file citations", () => {
    const { cwd, commit } = repo();
    const ctx = { task: "Fix a.py", cwd, git: () => { throw new Error("must not run git"); } };
    for (const citation of ["http://127.0.0.1:4000", "(http://127.0.0.1:4000)",
        "https://host.test/a.py:12", "//host.test/a.py:12", "host:4000", "src/file:12"]) {
        for (const note of [{ text: citation, commit }, { text: "URL fact", commit, check: citation }]) {
            const result = selectNotes([note], ctx);
            assert.deepEqual(result.lines, [note.text], citation);
            assert.equal(result.stale, 0, citation);
        }
    }
    writeFileSync(join(cwd, "a.py"), "two\n");
    assert.equal(selectNotes([{ text: "http://127.0.0.1:4000 and a.py:1", commit }], { ...ctx, git: runGit }).stale, 1);
});

test("P2-3: count notes skipped by branch without marking them stale", () => {
    const { cwd, branch } = repo();
    const ctx = { task: "Fix a.py", cwd, git: runGit };
    const notes = [{ text: "global" }, { text: "here", branch }, { text: "elsewhere", branch: "other" }];
    assert.deepEqual(selectNotes(notes, ctx), { lines: ["global", "here"], stale: 0, branchSkipped: 1 });
    assert.deepEqual(selectNotes(notes, { ...ctx, git: () => { throw new Error("timeout"); } }),
        { lines: ["global"], stale: 0, branchSkipped: 2 });
});

test("P2-4: match absolute task paths relative to the repo root", () => {
    const { cwd } = repo();
    mkdirSync(join(cwd, "subdir"));
    const notes = [{ text: "scoped fact", paths: ["src/**/*.py"] }];
    for (const task of [`Fix ${join(cwd, "src", "lib", "fact.py")}.`, "Fix src/lib/fact.py."]) {
        for (const workdir of [cwd, join(cwd, "subdir")]) {
            assert.deepEqual(selectNotes(notes, { task, cwd: workdir, git: runGit }).lines, ["scoped fact"]);
        }
    }
    const result = selectNotes(notes, { task: `Fix ${join(cwd, "docs", "fact.md")}`, cwd, git: runGit });
    assert.deepEqual(result.lines, []);
});

test("suffix resolution shares the git budget and reads tracked paths once", t => {
    let now = 0;
    t.mock.method(Date, "now", () => now);
    const calls: { args: string[]; timeout: number }[] = [];
    const git = (args: string[], timeout: number) => {
        calls.push({ args, timeout });
        now += 100;
        const command = args[3];
        if (command === "rev-parse") return "/srv/repo";
        assert.equal(args[2], "/srv/repo");
        if (command === "ls-files") return "src/fact.py\0src/other.py\0";
        if (command === "log" || command === "diff") assert.deepEqual(args.slice(args.indexOf("--") + 1), ["src/fact.py"]);
        return "";
    };
    const note = { text: "fact", commit: "a".repeat(40), check: "fact.py:1" };
    const ctx = { task: "fact.py", cwd: "/srv/repo/sub", git };
    assert.deepEqual(selectNotes([note, note], ctx), { lines: ["fact", "fact"], stale: 0, branchSkipped: 0 });
    assert.equal(calls.filter(call => call.args[3] === "ls-files").length, 1);
    assert.deepEqual(calls.map(call => call.timeout), [1500, 1400, 1300, 1200, 1100, 1000, 900, 800]);
    now = 0;
    const result = selectNotes([note], { ...ctx, git: (args, timeout) => {
        const output = git(args, timeout);
        if (args[3] === "ls-files") now = 1500;
        return output;
    } });
    assert.deepEqual(result, { lines: [], stale: 1, branchSkipped: 0 });
});

test("Python scope export reaches the spawn reader; no real notes store", () => {
    const { cwd, commit, branch } = repo();
    const root = mkdtempSync(join(tmpdir(), "notes-store-"));
    const env = { ...process.env, APEX_NOTES_DIR: root };
    execFileSync("python3", ["-m", "apex_router.notes", "add", "--repo", cwd, "--path", "*.py",
        "--branch", branch, "--commit", commit, "--check", "a.py:1", "Scoped fact"],
        { env: { ...env, PYTHONPATH: "src" }, stdio: "pipe" });
    const common = runGit(["-C", cwd, "rev-parse", "--path-format=absolute", "--git-common-dir"], 1500).trim();
    const ctx = { task: "Fix a.py", cwd, git: runGit };
    assert.deepEqual(readNotesSelection(common, env, ctx), { lines: ["Scoped fact"], stale: 0, branchSkipped: 0 });
    writeFileSync(join(cwd, "a.py"), "changed\n");
    assert.deepEqual(readNotesSelection(common, env, ctx), { lines: [], stale: 1, branchSkipped: 0 });
    const badRoot = mkdtempSync(join(tmpdir(), "notes-bad-"));
    mkdirSync(join(badRoot, repoKey(common)));
    writeFileSync(join(badRoot, repoKey(common), "active.md"), '{"text":"bad","paths":3}\n- legacy\n');
    assert.deepEqual(readNotesSelection(common, { APEX_NOTES_DIR: badRoot }, ctx), { lines: ["legacy"], stale: 0, branchSkipped: 0 });
});
