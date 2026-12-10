# Commands

Add `--json` to get the standard envelope. It may appear after the command, or before the command as `hopcopy --json COMMAND`. The global option `--help` shows the parser's current help. Commands print human-readable output by default.

## JSON envelope, exit classes, and `next` / `fix`

An envelope has `schema: 1`, `ok`, `result`, and `error`. On success, `error` is null. On failure, `error` contains `code`, `message`, `retry`, and `fix`; `result` may contain useful partial evidence. A command's `next` field names a suggested next command when the result has one. The `fix` field may contain a command, prose guidance, a configuration hint, or null. Review any suggested command before running it.

| Exit code | Class | Meaning |
| --- | --- | --- |
| `0` | `done` | The requested operation completed successfully. |
| `1` | `failed` | The operation produced a definite negative result, such as a verification mismatch or changed source. |
| `2` | `usage` | Arguments or configuration are invalid; no operation should have been performed. |
| `3` | `refused` | A precondition or policy blocked the operation. |
| `4` | `unreachable` | A site, relay, or credential could not be reached or used. |
| `5` | `unknown` | The final outcome cannot be established; inspect and reconcile before repeating. |
| `6` | `incomplete` | The result stands but cleanup or a follow-up remains. |
| `7` | `deadline` | A wait reached its limit while work continues. |
| `9` | `internal` | The tool encountered an internal failure. |
| `130`, `143` | `interrupted` | The process stopped after SIGINT or SIGTERM. |

The stable error codes below are declared in `contract.py`; the exit class is part of the command result contract.

| Error code | Exit class |
| --- | --- |
| `unreachable`, `auth`, `host_key`, `stale_shared_connection`, `interpreter_missing`, `remote_timeout` | `unreachable` |
| `identity_mismatch` | `refused` |
| `credential_timeout`, `credential_unavailable`, `remote_missing`, `rclone_missing`, `relay_unavailable` | `unreachable` |
| `destination_exists`, `no_space`, `no_work_place`, `destination_parent_missing`, `destination_not_writable`, `unsupported_source`, `selection_missing`, `busy`, `confirmation_needed`, `route_not_allowed`, `already_published`, `attempt_abandoned`, `record_unsupported`, `no_publication_method`, `not_owner`, `guard_denied` | `refused` |
| `selection_invalid`, `usage`, `config_invalid`, `site_unknown`, `attempt_not_found`, `no_remote_operand` | `usage` |
| `archive_invalid`, `verification_mismatch`, `source_changed`, `check_failed` | `failed` |
| `publication_uncertain`, `record_unreadable`, `request_unreadable` | `unknown` |
| `cleanup_pending`, `attempt_open` | `incomplete` |
| `internal`, `bad_request`, `unknown_op`, `channel_refused`, `channel_timeout`, `channel_unavailable` | `internal` |
| `interrupted` | `interrupted` |

When one operation encounters more than one class, combined outcomes use the priority `unknown`, `unreachable`, `failed`, `deadline`, `incomplete`, then `done`.

## Progress events and `follow`

With `--json`, `copy` and `resume` write progress event objects as individual lines before the final envelope. A progress event has `schema`, `event`, `attempt`, `phase`, `bytes_done`, `bytes_total`, and UTC `time`. Event names are `pack`, `transfer`, `upload`, `download`, `unpack`, and `phase`; byte values are null for a phase event and the total may be null when unknown. `follow` reads the saved progress stream and prints its event lines before the final envelope. Without JSON, live progress is written to standard error only when that stream is a terminal.

## hopcopy copy

**Synopsis:** `hopcopy copy SRC DST [FLAGS]`

Copies one file or directory between local paths and configured `SITE:PATH` endpoints. `--plan` opens sessions and reports the proposed route and work without creating an attempt. Existing destinations are refused by default; `--if-exists same` accepts identical content. Use `--only` repeatedly or `--files-from` for directory selection. A large copy above `confirm_above_bytes` needs `--yes-large`. Keep `--plan` when adding `--yes-large` to review the plan before copying. If either endpoint lacks a relay, every payload goes direct regardless of size unless `direct = "never"`. Sending a payload above `direct_max_bytes` direct when both endpoints have a relay requires `--direct --reason TEXT` and `direct = "allowed"`.

Flags: `--actor TEXT`, `--direct`, `--detach`, `--files-from FILE`, `--if-exists refuse|same`, `--json`, `--only REL`, `--plan`, `--project ID`, `--read-only`, `--reason TEXT`, `--request-id ID`, `--run ID`, `--yes-large`.

`--json` result fields: `attempt`, `request_id`, `outcome`, `route`, `route_reason`, `source`, `destination`, `phase`, `cleanup`, `receipt`, `detached`, and `next`; `--plan` also returns `plan` with byte and file counts, endpoint identities, work placements, space reports, publication method, direct limit, and route detail. Exit classes include `done`, `usage`, `refused`, `unreachable`, `failed`, `unknown`, `incomplete`, and `internal`. Applicable declared error codes include `config_invalid`, `site_unknown`, `no_remote_operand`, `selection_invalid`, `selection_missing`, `destination_exists`, `no_space`, `no_work_place`, `destination_parent_missing`, `destination_not_writable`, `unsupported_source`, `busy`, `confirmation_needed`, `route_not_allowed`, `already_published`, `no_publication_method`, `credential_timeout`, `credential_unavailable`, `remote_missing`, `rclone_missing`, `relay_unavailable`, `source_changed`, `verification_mismatch`, `archive_invalid`, `publication_uncertain`, `cleanup_pending`, `attempt_open`, and `internal`.

`--detach` performs the plan and any refusal in the foreground, saves the attempt and request mapping, then starts `hopcopy resume ATTEMPT` as a detached child. The child receives no terminal: a site that needs an interactive login works only through an existing shared SSH connection or a non-interactive key. The initial result includes `detached: true` and `next: "hopcopy follow ATTEMPT"`. Reuse a request ID only to retry the same start after a lost reply. Use a new ID for a corrected request after a recorded refusal.

## hopcopy resume

**Synopsis:** `hopcopy resume ATTEMPT [--direct] [--json]`

Continues an attempt from its saved phase, rechecking identity and recorded evidence. `--direct` can switch to direct after a recorded relay failure if the saved policy has `fallback = "evidence"`, even if `direct = "never"` governed the original route selection. Set both `direct = "never"` and `fallback = "never"` in the governing policy to forbid all direct transfers.

Flags: `--direct`, `--json`. The JSON result fields match `copy`. Exit classes include `done`, `usage`, `refused`, `unreachable`, `failed`, `unknown`, `incomplete`, and `internal`. Applicable declared error codes include `attempt_not_found`, `attempt_abandoned`, `busy`, `not_owner`, `identity_mismatch`, `unreachable`, `credential_timeout`, `credential_unavailable`, `remote_missing`, `rclone_missing`, `publication_uncertain`, `verification_mismatch`, `source_changed`, `relay_unavailable`, `cleanup_pending`, `attempt_open`, and `internal`.

## hopcopy cleanup

**Synopsis:** `hopcopy cleanup ATTEMPT [--abandon --reason TEXT] [--json]`

Retries cleanup of temporary work owned by the attempt. To abandon an unpublished attempt, supply both `--abandon` and `--reason TEXT`; reconcile evidence before doing so.

Flags: `--abandon`, `--json`, `--reason TEXT`. JSON result fields: `attempt`, `cleanup`, `abandoned`, and `owned` (owned work items and their states). Exit classes include `done`, `usage`, `refused`, `unreachable`, `unknown`, `incomplete`, and `internal`. Applicable declared error codes include `attempt_not_found`, `attempt_open`, `busy`, `not_owner`, `publication_uncertain`, `cleanup_pending`, `record_unreadable`, and `internal`.

## hopcopy inspect

**Synopsis:** `hopcopy inspect ATTEMPT [--json]`

Observes the attempt's endpoints, owned work, relay objects, and publication evidence without publishing or deleting anything.

Flags: `--json`. JSON result fields: `attempt`, `observed_at`, `phase`, `ends`, `publication`, `relay_objects`, and `next`. Endpoint reachability is reported in `ends`; an unreachable endpoint does not prevent the observation result. Exit classes include `done`, `usage`, and `internal`. Applicable declared error codes include `attempt_not_found`, `record_unreadable`, `site_unknown`, `config_invalid`, and `internal`.

## hopcopy follow

**Synopsis:** `hopcopy follow ATTEMPT [--json]`

Streams complete saved progress events until the attempt is no longer busy, then returns the replayed attempt result. It does not start or resume a transfer.

Flags: `--json`. JSON event lines precede the final envelope; its result fields match `copy`. Exit classes include `done`, `usage`, and `internal`. Declared error code: `attempt_not_found`.

## hopcopy version

**Synopsis:** `hopcopy version [--json]`

Prints package and caller-contract versions.

Flags: `--json`. JSON result fields: `package_version`, `contract_version`, and `conventions_version`. Exit classes: `done`, `usage`, and `internal`; there are no command-specific declared error codes.

## hopcopy receipt

**Synopsis:** `hopcopy receipt ATTEMPT [--files] [--json]`

Reads the saved compact receipt. `--files` includes the per-path manifest entries.

Flags: `--files`, `--json`. JSON result fields: `receipt`; with `--files`, also `files`. File entries report relative path and type, plus mode, size and SHA-256 for files, target for symlinks, and mode for directories. Exit classes include `done`, `usage`, `incomplete`, and `internal`. Declared error codes: `attempt_not_found`, `attempt_open`, and `internal`.

## hopcopy verify

**Synopsis:** `hopcopy verify PATH (--receipt FILE | --manifest FILE) [--json]`

Rehashes a published path and compares it with exactly one saved receipt or manifest. For `--receipt`, save the successful JSON envelope from `hopcopy receipt` and pass that file to `verify`.

```sh
hopcopy receipt ATTEMPT --json > saved.json
hopcopy verify PATH --receipt saved.json
```

Add `--files` to `hopcopy receipt` to include the entries needed for per-path differences if verification fails.

Flags: `--json`, `--manifest FILE`, `--receipt FILE`. JSON result fields: `path`, `observed_at`, `match`, and `differences`. Exit classes include `done`, `usage`, `failed`, `unreachable`, and `internal`. Declared error codes include `verification_mismatch`, `unreachable`, `identity_mismatch`, `attempt_not_found`, `config_invalid`, and `internal`.

## hopcopy show

**Synopsis:** `hopcopy show ATTEMPT [--json]`

Reads a saved attempt summary and its available actions.

Flags: `--json`. JSON result fields: `attempt`, `phase`, `status`, `ends`, `route`, `route_history`, `selection`, `sizes`, `hashes`, `owned`, `available_actions`, and `next`. Exit classes include `done`, `usage`, `unknown`, and `internal`. Declared error codes: `attempt_not_found`, `record_unreadable`, and `internal`.

## hopcopy ls

**Synopsis:** `hopcopy ls [FILTERS] [--json]`

Lists attempts needing attention and recent attempts. Lists are paginated; pass the returned opaque cursor to fetch the next page.

Flags: `--all`, `--cursor TEXT`, `--json`, `--min-size SIZE`, `--needs-attention`, `--project ID`, `--since DATE`, `--site SITE`. JSON result fields: `items`, `cursor`, and `unreadable`. Each item includes attempt ID, creation time, status, phase, route, labels, endpoints, byte count, and attention status. Unreadable records are listed in `unreadable` rather than returned as an error. Exit classes include `done`, `usage`, and `internal`. Declared error codes: `usage`, `config_invalid`, and `internal`.

## hopcopy owns

**Synopsis:** `hopcopy owns PATH|SITE:PATH [--json]`

Checks whether a path belongs to an attempt. Pass `SITE:PATH` for a directory on a site. A bare path is checked on the workstation.

Location kinds are `work_dir`, `stage`, `destination`, and `park` (the park name of an unsettled `park_link` attempt).

`result.contains` lists owned locations inside the requested path from this workstation's records and, for `SITE:PATH`, from the site's owner markers under its configured `[work] parents`. Each item has `evidence` set to `records` or `marker`. When both sources identify the same work directory, the item uses `records` and keeps the path as recorded.

Remove a directory recursively only when `result.owned` is false and both `result.contains` and `result.unreadable` are empty. A nonempty `result.unreadable` names the attempt records HopCopy could not read. The answer reflects one moment. A copy started afterwards can place work under that directory.

Flags: `--json`. JSON result fields: `path`, `site`, `owned`, `attempt`, `kind`, `role`, `evidence`, `matches`, `contains`, `unreadable`, and `observed_at`. Exit classes include `done`, `usage`, `unreachable`, `unknown`, and `internal`. Declared errors include `no_remote_operand`, `site_unknown`, `config_invalid`, `unreachable`, `identity_mismatch`, `record_unreadable`, and `internal`.

## hopcopy site ls

**Synopsis:** `hopcopy site ls [--json]`

Lists site files and reports each site's effective SSH alias and any site-file parse error.

Flags: `--json`. JSON result fields: `items` and `cursor`; each item contains `key`, `title`, `user`, `alias`, `alias_source`, `local`, `path`, and `error`. Exit classes include `done`, `usage`, and `internal`; declared configuration error: `config_invalid`.

## hopcopy site show

**Synopsis:** `hopcopy site show SITE [--json]`

Shows the normalized site facts and settings, their effective alias, and setting sources.

Flags: `--json`. JSON result fields: `key`, `path`, `schema`, `site`, `ssh`, `tables`, `alias`, and `sources`. Exit classes include `done`, `usage`, and `internal`. Declared error codes: `site_unknown` and `config_invalid`.

## hopcopy site check

**Synopsis:** `hopcopy site check SITE [--roundtrip [--with OTHER]] [--json]`

Checks site-file validity, SSH session, identity, interpreter, and work parents. It creates and removes small probe files in each usable work parent (or its nearest existing ancestor) to find its [file and directory publication methods](sites.md#endpoint-setup-and-relay-credentials). If `[relay]` exists, the command also checks rclone, config-file safety, credentials, and remote access. `--roundtrip` verifies visibility through a relay. With `--with OTHER` it checks two named sites, and both ends must have relay configuration.

Flags: `--json`, `--roundtrip`, `--with SITE`. JSON result fields: `site`, `observed_at`, and `checks`; each check has `name`, `ok`, `detail`, and `fix`. On `check_failed` (exit 1), read `detail` and `fix` in the failed entries of `result.checks`. Relay error codes appear in those entries' `detail`. Exit classes include `done`, `usage`, `failed`, `refused`, `unreachable`, and `internal`. Declared envelope error codes include `config_invalid`, `site_unknown`, `identity_mismatch`, `unreachable`, and `check_failed`.

## hopcopy site unlock

**Synopsis:** `hopcopy site unlock SITE [--json]`

Runs `[relay].unlock_command` interactively on the endpoint. It requires a terminal and a configured unlock command.

Flags: `--json`. JSON result fields: `site` and `status`. Exit classes include `done`, `usage`, `failed`, `unreachable`, and `internal`. Declared errors include `config_invalid`, `site_unknown`, and `unreachable`.

## hopcopy site setup

**Synopsis:** `hopcopy site setup SITE [--json]`

Runs interactive rclone remote setup on the endpoint, optionally enables configuration encryption when required, and checks the resulting site configuration. It requires a terminal.

Flags: `--json`. JSON result fields: `site`, `observed_at`, `steps`, and `checks`; setup steps report their name and exit status. Exit classes include `done`, `usage`, `failed`, `unreachable`, and `internal`. Declared error codes include `config_invalid`, `site_unknown`, `unreachable`, `credential_timeout`, `credential_unavailable`, `remote_missing`, `rclone_missing`, `relay_unavailable`, and `check_failed`.

## hopcopy rclone

**Synopsis:** `hopcopy rclone SITE -- RCLONE_ARGS...`

Runs a guarded rclone command on a site with a relay configuration. The wrapper supplies the configured file and credentials, removes sensitive inherited environment values, and refuses unsafe credential, diagnostic, configuration, and remote-serving options. Use this for administration, not file transfers.

Flags: no HopCopy options; `--` separates the site from the rclone argument remainder. JSON is not supported for the passthrough. Exit classes include `done`, `usage`, `failed`, `unreachable`, and `internal`. Declared error codes include `config_invalid`, `site_unknown`, `usage`, `unreachable`, `credential_timeout`, `credential_unavailable`, `remote_missing`, `rclone_missing`, and `relay_unavailable`.

## hopcopy config show

**Synopsis:** `hopcopy config show [--json]`

Shows configuration and state directories, effective workstation settings, each setting's source, and alias overrides.

Flags: `--json`. JSON result fields: `config_dir`, `state_dir`, `config_file`, `config_file_present`, `settings`, and `aliases`. Exit classes include `done`, `usage`, and `internal`; declared configuration error: `config_invalid`.

## hopcopy history plan

**Synopsis:** `hopcopy history plan [--json]`

Previews eligible verbose logs that would expire according to `[history].log_days`; it does not remove files.

Flags: `--json`. JSON result fields: `log_days`, `items`, `total_bytes`, and `unreadable`; when retention is unset, the result also includes `reason`. Exit classes include `done`, `usage`, and `internal`; declared errors include `config_invalid` and `internal`.

## hopcopy history apply

**Synopsis:** `hopcopy history apply [--json]`

Removes eligible regular `log.jsonl`, `progress.jsonl`, and `detached.log` files from settled attempts older than `[history].log_days`. It retains the attempt record, receipt, manifest, lock, and journal.

Flags: `--json`. JSON result fields: `removed`, `skipped`, `unreadable`, and `log_days`; when retention is unset, the result also includes `reason`. Exit classes include `done`, `usage`, and `internal`; declared errors include `config_invalid` and `internal`.

## hopcopy guard

**Synopsis:** `hopcopy guard [--command TEXT] [--json]`

Classifies proposed shell text without executing it. The text comes from `--command` or standard input. It denies `scp`, `sftp`, `rsync`, or `rclone` commands directed at configured protected sites, including recognized wrappers and command lists. Configure protected keys in `[guard].sites`.

Flags: `--command TEXT`, `--json`. JSON result fields: `verdict` (`allow` or `deny`), `reason`, `fix`, `site`, and `tool`. Exit classes include `done`, `refused`, `usage`, and `internal`. Declared error code: `guard_denied`.

An agent host can call `hopcopy guard --command "$COMMAND" --json` in a pre-command hook. Allow the proposed command only when `guard` exits 0 with `verdict` `allow`, and block it on every other outcome: a `usage` or `internal` exit, such as `config_invalid` from an unreadable site file, carries no verdict. The classifier never runs the proposed text.

## hopcopy mcp

**Synopsis:** `hopcopy mcp`

Serves JSON-RPC 2.0 messages over standard input and output, one message per line. A host registers the server with the command `hopcopy mcp`; no host product is required. The server handles `initialize`, `ping`, `tools/list`, and `tools/call`, ignores notifications, and writes diagnostics to standard error. Tool calls return the command envelope as text and in `result.structuredContent`. On command failure, `result.isError` is `true` and the code is in `result.structuredContent.error.code`. The top-level JSON-RPC `error` member is reserved for protocol failures.

There are no parser flags and no CLI JSON envelope for the server process. The six tools are `list_transfers` (`ls`), `get_transfer` (`show`), `plan_transfer` (`copy --plan`), `start_transfer` (`copy --detach` with a required `request_id`), `resume_transfer` (detached `resume`), and `cleanup_transfer` (`cleanup`). Input properties use command flag names with underscores, reject unknown properties, and never accept credentials or shell commands.
