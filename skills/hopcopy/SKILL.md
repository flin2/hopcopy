---
name: hopcopy
description: Copy files and directories between this workstation and configured remote sites, such as research clusters, with the `hopcopy` command, which plans, records, verifies, and resumes each transfer. Use when moving files to, from, or between configured HopCopy sites, following, resuming, inspecting, or cleaning up a transfer, or checking whether a path belongs to one before removing it.
---

# HopCopy guidance for agents

Use HopCopy for transfers involving a configured site. Read the final `--json` line as the command envelope; for progress streams, earlier lines are progress events and the last line is the envelope. Use `error.code` to identify the case, `error.retry` to decide whether retrying can help, and `error.fix` when it is present.

## Choose a command

- Run `hopcopy copy SRC DST --plan --json` before a large or unfamiliar copy. If the plan returns `confirmation_needed` and you approve the size, keep `--plan` and add `--yes-large`. Review the endpoints, sizes, work locations, publication method, route, and `route_reason` before starting the copy.
- Use `hopcopy copy SRC DST --detach --request-id ID --json` for a long copy. Reuse a request ID only to retry the same start after a lost reply. Use a new ID for a corrected request after a recorded refusal.
- Use `hopcopy follow ATTEMPT --json` to read progress events while a detached attempt runs; its final JSON line reports the attempt state.
- Use `hopcopy resume ATTEMPT --json` after an interrupted attempt. Add `--direct` only when the relay failed, the saved evidence permits fallback, and the site policy allows it.
- Use `hopcopy inspect ATTEMPT --json` when the outcome is uncertain; inspect endpoint and publication evidence before deciding whether to resume or clean up.
- Use `hopcopy cleanup ATTEMPT --json` to retry cleanup of owned temporary work. Use `--abandon --reason TEXT` only after reconciling evidence for an unpublished attempt.
- Use `hopcopy owns PATH --json` before changing or removing a path that might be managed by an attempt. Pass `SITE:PATH` for a directory on a site. A bare path is checked on the workstation.
  - `result.contains` lists owned locations inside the requested path from this workstation's records and, for `SITE:PATH`, from the site's owner markers under its configured `[work] parents`.
  - Remove a directory recursively only when `result.owned` is false and both `result.contains` and `result.unreadable` are empty. The answer reflects one moment. A copy started afterwards can place work under that directory.
- Use `hopcopy guard --command TEXT --json` from an agent host's pre-command hook to classify proposed shell commands against configured protected sites. Allow a command only when `guard` exits 0 with `verdict` `allow`; block it on any other exit, which carries no verdict.

Do not call `scp`, `sftp`, `rsync`, or `rclone` directly for a configured site. Use HopCopy so the copy is planned, recorded, verified, and recoverable. Use `hopcopy rclone SITE -- ARGS` only for guarded, intentional rclone administration, not to transfer user files.

## Exit classes

| Code | Class | Agent action |
| --- | --- | --- |
| `0` | `done` | The requested work completed; no fix is needed. |
| `1` | `failed` | For `site check` with `check_failed`, read `detail` and `fix` in the failed entries of `result.checks`, correct the reported setting, and rerun the check. For a transfer failure such as changed source content or a verification mismatch, change the inputs or destination, then start a new attempt. |
| `2` | `usage` | Correct the arguments or configuration, using `error.fix` when supplied. |
| `3` | `refused` | Meet the stated precondition or policy; use `error.fix` and review the plan again. |
| `4` | `unreachable` | Restore access to the site, relay, or credential, using `error.fix` when supplied, then retry or resume. |
| `5` | `unknown` | Do not repeat the action; run the supplied reconcile command, normally `hopcopy inspect ATTEMPT`. |
| `6` | `incomplete` | The result stands but cleanup or another follow-up remains; use `error.fix` or the reported `next` command. |
| `7` | `deadline` | A wait reached its deadline while work continues; wait again or follow the attempt. |
| `9` | `internal` | Stop and report the tool failure with its error code and message. |
| `130` or `143` | `interrupted` | Resume by the saved attempt ID after checking whether a child still holds the attempt. |

The `fix` field may contain a command, prose guidance, a configuration hint, or null. Before running a suggested command, check that it matches the reported situation.
