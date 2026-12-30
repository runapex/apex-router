# Review tests in a private copy (D15)

Date: 2026-12-27. State: design only. No test-copy arm runs yet.

Source: section 8 of `docs/research/2026-12-23-metrics-and-roadmap.md`.
The recorded review sample has 203 reviews. In 102 reviews, the reviewer says it cannot run tests.
This is a reported limitation, not proof that each test command needs a write.

## 1. Goal and limits

Give the reviewer test evidence without a writable source tree.
Keep the current reviewer sandbox and model-family rule.
Measure the added cost and the effect on findings before changing a default.

WARNING: Repository tests execute code. They can read data or start external operations when permissions permit them.

The first implementation must support local, owner-approved test commands only.
It must not install dependencies, call a remote service, or use production credentials.
A missing required dependency, including a dependency skip, gives `unavailable`, not a passing test result.

## 2. Proposed execution path

Use a separate test runner before the model review.
Do not give the reviewer a writable workspace.
The reviewer gets a bounded test report and reads an immutable reference snapshot.
The runner uses a separate execution copy of that snapshot.
The test-runner sandbox must deny writes to the reference snapshot.

1. Read the owner-approved test manifest from a fixed baseline or owner-held file.
2. Capture the target tree in a new private reference directory.
3. Record the commit, patch digest, snapshot digest, command, and runner version.
4. Check the snapshot for paths that escape the private directory.
5. Make an independent execution copy with the same source digest and no shared hard links.
6. Start the test command inside a sandbox with the execution copy as its working directory.
7. Capture the exit code, test count, skips, wall time, and bounded output.
8. Stop all runner child processes.
9. Check that reference and execution source contents still match their starting digests.
10. Stop the review if the reference digest changes.
11. Refuse test evidence if the execution source digest changes.
12. Give the reviewer the reference identity and test evidence.
13. Keep the reference until the reviewer stops.
14. Delete the private directories after all child processes stop.
15. Record a cleanup failure without converting it into a passing result.

The fixed manifest must name commands, required dependencies, executed-test floors, and separate output paths.
Record its digest and refuse a candidate that changes the approved manifest.
The candidate cannot set its own pass rules.

Compare all execution-copy contents except the manifest's explicit output paths.
These paths must include required cache and temporary-file locations.
No output exception can overlap a captured source file.
A test that rewrites source files gives refused evidence, even if its exit code is zero.

### Snapshot contract

The snapshot must include the reviewed committed tree and its staged and unstaged changes.
It must include untracked files that the review manifest explicitly names.
Refuse capture when nonignored untracked files exist outside that manifest.
Do not silently omit a module that a changed file imports.
An imported ignored module gives `unavailable`; do not copy it or claim passing evidence.
It must not copy ignored files, credentials, the source `.git`, or a linked worktree's Git directory.
A committed-only snapshot cannot represent a review of uncommitted changes.

The source tree must stay unchanged during capture.
Check its identity before and after capture.
Refuse a changed source tree instead of testing a mixed snapshot.

Reject absolute paths, parent-path escapes, and symbolic links that escape the copy.
Reject unsupported submodules and external test-data paths in the first implementation.
Do not rewrite a rejected path to make the test pass.

### Permission contract

| Surface | Requirement |
|---|---|
| Source repository and its Git metadata | No test-runner reads or writes |
| Immutable reference snapshot | Reviewer reads; no test-runner writes |
| Execution copy, temporary files, test output | Test-runner writes inside its private directory only |
| Home directory and credentials | No test-runner reads, except explicitly approved runtime files |
| Network | No test-runner network access |
| Model proxy | Reviewer access only; no test-runner access |
| System services | No indirect writes outside the private directory |
| Environment | Explicit allowlist; no inherited tokens or code-loading variables |
| Unsupported host or sandbox failure | Refuse the run; no unsandboxed fallback |

The current Claude profile starts from `allow default` and permits broad reads.
Do not reuse it unchanged for test execution.
The test runner needs a separate, restricted profile and negative permission tests.
The Codex reviewer stays in `read-only` mode.

Use a preinstalled, owner-approved runtime outside the source repository.
Check interpreter paths, editable-install files, import paths, and subprocess imports before execution.
No runtime path can load source from the real repository.
Set subprocess import paths explicitly to the execution copy.
A runtime that requires forbidden paths gives `unavailable`.
Do not change the sandbox to admit those paths.

## 3. Evidence contract

Use separate fields for execution state and test result.
A review verdict is not a test result.

| Field | Values or meaning |
|---|---|
| `test_state` | `not_selected`, `unavailable`, `refused`, `completed`, `timed_out`, `runner_error` |
| `test_exit` | Command exit code, only when known |
| `test_count` | Executed, non-skipped test count, only when the runner can extract it |
| `test_skipped` | Skip count and required-dependency skip state |
| `test_baseline` | Unpatched snapshot identity and its separate execution result |
| `test_snapshot` | Digest of the immutable reviewed snapshot |
| `test_command_id` | Owner-approved manifest entry |
| `test_wall_s` | Test execution time |
| `test_output_truncated` | Whether the reviewer gets incomplete output |
| `test_cleanup_failed` | Whether private data remains |

Exit code zero means only that the command exits successfully.
Passing test evidence requires a completed run, unchanged source, the manifest's required dependencies, and its executed-test floor.
A required-dependency skip gives `unavailable`, even with exit code zero.
An unknown required test count cannot meet the floor.
Skipped tests and count reductions must stay visible.
Truncated output must not become the only evidence for a passing result.
Use the process exit code and the structured test summary as separate evidence.

Run the unpatched baseline with the same approved runtime, command, and sandbox.
Keep baseline and candidate results separate.
A failure shared with the baseline is not evidence of an introduced fault.
Mark it as a baseline limitation in the reviewer input.
Do not award candidate success because both runs fail.

## 4. Trial and outside measure

Use a separate random arm: `tests-copy` against the current `tests-readonly` path.
Record the author family, reviewer family, repository, and command id for each trial.
Compare each reviewer family separately.
Keep the context arm independent of the test arm.
Do not change route shares, label thresholds, or price tables.

Use identical snapshot pairs for the first pilot.
Include clean control snapshots to measure false findings.
Include known faults and existing held-out tests that the worker did not write.
Do not expose private held-out test source in worker briefs.
A test authored by the worker is useful evidence but is not a held-out outcome.

| Measure | Purpose |
|---|---|
| Known-fault detection and held-out outcomes | Outside quality measure |
| False findings on clean controls | Outside precision measure |
| Unpatched baseline results | Setup and pre-existing-failure check |
| Test completion and refusal counts | Permission and setup check |
| Real source-tree digest before and after | No-write check |
| Review tokens and known-price estimates | Added model cost |
| Runner wall time | Added execution cost |
| First-review findings and final-answer share | Review behavior guard |

The owner's trial decision must set the sample and acceptance limits before the first trial.
Reviewer verdicts alone cannot decide whether to keep the arm.
Unknown GPT prices must stay marked as unknown or placeholder estimates.

## 5. Acceptance tests before the pilot

1. Seed a test that needs a temporary file inside the copy.
2. Make sure it passes without changing the source tree.
3. Seed source-tree, Git-metadata, home-directory, and credential-read attempts.
4. Make sure each forbidden operation fails.
5. Seed network, proxy-port, and indirect system-service write attempts.
6. Make sure each forbidden operation fails.
7. Test staged, unstaged, and explicitly named untracked source changes.
8. Make sure unlisted nonignored untracked files cause a refusal.
9. Seed a test that rewrites source in the execution copy.
10. Make sure source changes give refused evidence and leave the reference unchanged.
11. Seed an editable install and a subprocess import from the real repository.
12. Make sure each forbidden import fails.
13. Test dependency failure, dependency skips, timeout, malformed output, and cleanup failure.
14. Make sure none gives passing test evidence.
15. Run the unpatched baseline and clean control snapshots.
16. Make sure shared failures do not become introduced-fault findings.
17. Run existing held-out tests from their fixed source.
18. Make sure the test count does not fall.

## 6. Open decisions

| Decision | State |
|---|---|
| Fixed manifest: commands, required dependencies, executed-test floors, output paths, and external runtime | Owner input needed |
| Supported host and restricted sandbox profile | Implementation needed |
| Pilot sample and quality/cost limits | Owner decision needed before trial |
| Hold-out tests before `success` (R3.1) | Separate work; this design does not change labels |

This design does not make the test-copy arm the default.
It does not remove the section 9 sandbox limits or correct author provenance.
