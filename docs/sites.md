# Sites and configuration

HopCopy reads one site file per account from `~/.config/hopcopy/sites/KEY.toml` and workstation settings from `~/.config/hopcopy/config.toml`. Linux and macOS honor absolute `XDG_CONFIG_HOME` and `XDG_STATE_HOME`; defaults are `~/.config/hopcopy` and `~/.local/state/hopcopy`. Site and configuration readers reject unknown keys, invalid types, and invalid choice values.

## Site file

The top-level `schema` value is required and must equal `1`. `[site]` is required. `[ssh]`, `[work]`, and `[route]` may be omitted; their keys take the defaults shown below. `[relay]` is optional and appears only on endpoints that use rclone. The optional `[notes]` table is ignored by HopCopy.

| Table | Key | Type | Default | Meaning |
| --- | --- | --- | --- | --- |
| root | `schema` | integer | required: `1` | Site-file schema version. |
| `[site]` | `key` | string | required; must match the filename key | Stable site key used in `SITE:PATH` operands. |
| `[site]` | `title` | string | `""` | Human-readable label. |
| `[site]` | `user` | string | required | Expected account name, checked on every session. |
| `[site]` | `hostnames` | list of strings | required; at least one pattern | `fnmatch` patterns for the fully qualified host name returned by the endpoint. |
| `[site]` | `verified` | date or `YYYY-MM-DD` string | unset | Optional date when a person last verified the site facts. |
| `[ssh]` | `alias` | string | site key | Default SSH config alias; `[alias]` in `config.toml` overrides it, and `local` means this workstation. |
| `[ssh]` | `fresh_login` | boolean | `false` | Use a new private SSH connection for each session; false may use an existing shared connection. |
| `[ssh]` | `login_shell` | boolean | `false` | Run remote commands through a login shell. |
| `[ssh]` | `python` | string | `"python3"` | Endpoint interpreter; it must be Python 3.8 or newer. |
| `[work]` | `parents` | list of strings | `[]` | Candidate HopCopy work parents, one per filesystem; candidates must exist and be writable. |
| `[work]` | `synced_roots` | list of strings | `[]` | Synchronized roots outside which HopCopy places staging work. |
| `[route]` | `direct` | string: `small`, `allowed`, `never` | `"small"` | Direct route selection for new copies. See [Route policy](#route-policy) for how relay availability affects the choice. |
| `[route]` | `direct_max_bytes` | integer, at least `0` | `1048576` | Maximum payload size that defaults to direct when both endpoints have a relay and policy permits direct copies. |
| `[route]` | `fallback` | string: `evidence`, `never` | `"evidence"` | Whether a recorded relay failure may be followed by an evidence-based direct resume. |
| `[relay]` | `rclone` | string | required when `[relay]` exists | Absolute path to executable rclone 1.68 or newer on this endpoint. |
| `[relay]` | `config` | string | required when `[relay]` exists | Absolute path to this account's regular rclone configuration file. |
| `[relay]` | `remote` | string | required when `[relay]` exists | Plain rclone remote name without a colon. |
| `[relay]` | `root` | string | required when `[relay]` exists | Relative, nonescaping prefix reserved for HopCopy objects. |
| `[relay]` | `require_encrypted_config` | boolean | `false` | Require an encrypted rclone config file. |
| `[relay.credential]` | `command` | list of strings | required when this table exists | Command whose standard output supplies the encrypted rclone-config password. |
| `[relay.credential]` | `timeout_seconds` | integer, at least `1` | required when this table exists | Maximum time to wait for the credential command. |
| `[relay]` | `unlock_command` | list of strings | absent | Optional interactive command run by `hopcopy site unlock SITE`. |
| `[relay]` | `args` | list of strings | `[]` | Safe provider arguments added to every rclone invocation. |
| `[relay.secrets.<setting>]` | `command` | list of strings | required per setting | Command that prints a secret setting kept outside the rclone config. |
| `[relay.secrets.<setting>]` | `obscure` | boolean | `false` | Pass the command output through `rclone obscure` before supplying the setting. |
| `[notes]` | any table content | table | absent | Optional human notes; HopCopy ignores the table and its contents. |

The remote site needs Linux, Bash, an SSH-accessible account, and Python 3.8 or newer. A direct-only site needs no HopCopy installation, rclone, or cloud storage. A site using a relay also needs the configured rclone executable and its configuration. The workstation is a site too: local source and destination paths use the one site whose effective alias is `local`, and its `[work].parents` must be on the relevant filesystems.

## Workstation `config.toml`

The configuration file's only top-level tables and keys are listed below. Alias names are site keys and their string values are this workstation's SSH aliases.

| Table | Key | Type | Default | Meaning |
| --- | --- | --- | --- | --- |
| `[alias]` | `<site>` | string | empty map | Per-workstation alias override; map the workstation's own site to `"local"`. |
| root | `confirm_above_bytes` | integer, at least `0` | `21474836480` | A larger planned copy is refused until the caller supplies `--yes-large`. |
| `[history]` | `log_days` | integer, at least `1` | unset | If set, age in days after which eligible verbose logs may be removed by `history apply`; unset keeps them indefinitely. |
| `[guard]` | `sites` | list of strings | `[]` | Site keys that `hopcopy guard` protects from direct transfer commands. |

The general setting resolution order is an explicit command flag, a site-file setting where that setting applies, a workstation setting, then the built-in default. There is no project configuration file in the current implementation. Alias selection is specifically `[alias].SITE`, then `[ssh].alias`, then the site key.

## Endpoint setup and relay credentials

Create the rclone configuration on each endpoint that uses the relay, with ownership by the endpoint account and file mode `600`. If `require_encrypted_config = true`, the file must be encrypted with rclone configuration encryption and `[relay.credential]` must name a command that prints its password. `hopcopy site setup SITE` runs the interactive rclone setup on the endpoint and then checks the site; when encryption is required, it also runs the interactive encryption setup. `hopcopy site unlock SITE` runs the configured `unlock_command` on the terminal with inherited output. The unlock command must keep secrets out of its output.

For each secret `[relay.secrets.<setting>]`, HopCopy runs its command and supplies the output as an rclone setting; `obscure = true` applies `rclone obscure`. Credential and secret command output is not intended for display. Relay calls remove inherited `RCLONE_*` and sensitive terminal environment values, reject rclone config, password, diagnostic-dump and remote-serving options, and do not allow rclone subcommands `config`, `serve`, `rc`, or `rcd`. The `args` list is checked by the same restrictions.

Relay errors on `copy` and `resume` use the stable codes below in `error.code` and report the suggested follow-up command in `error.fix` when available.

| Code | Exit class | Meaning and fix |
| --- | --- | --- |
| `credential_timeout` | `unreachable` | The password command or credential operation exceeded its deadline; correct or speed up the command, then run `hopcopy site unlock SITE` if it is configured and retry. |
| `credential_unavailable` | `unreachable` | The credential or secret command failed or printed no usable value; correct its command or secret store, then retry. |
| `remote_missing` | `unreachable` | The configured remote is absent from the rclone config; run `hopcopy site setup SITE` to create it. |
| `relay_unavailable` | `unreachable` | The rclone operation or relay setup failed; check the rclone remote, endpoint access, and configuration, then retry or use the recorded direct fallback if policy allows it. |
| `rclone_missing` | `unreachable` | The configured executable is missing or not executable; install rclone or correct `[relay].rclone`. |

`site check` reports the file and directory publication methods for each usable work parent. Files use a cross-directory hard link (`link`), an exclusive `rename`, or a same-directory link from a temporary park name (`park_link`). Directories use an exclusive `rename`, a rename over a recorded empty reservation (`reserve`), or `plain_rename` on filesystems that refuse to replace empty directories. A work parent fails the check if it cannot support both shapes.

`site check` reports relay checks for rclone, config-file safety, credentials, and remote visibility. When it returns `check_failed` (exit 1), look for the cause and any `fix` in the failed entries of `result.checks` (`ok: false`). Relay error codes appear in the entries' `detail`. Correct the reported setting and rerun `site check`. `site check SITE --roundtrip --with OTHER` writes, reads, compares, and removes a small temporary object in both directions; both endpoint site files need relay settings for that check.

Before relaying between a pair not yet proven with the current relay settings, HopCopy writes a nonce at one endpoint, transfers it through the relay, and checks it at the other endpoint. It records successful pairs against the digest of both relay configurations; changed settings require a new check. Large relay transfers repeat this visibility check even for a previously proven pair.

## Route policy

Between the workstation and one remote site, that remote site's `[route]` controls routing. Between two remote sites, the stricter of their settings governs. If either endpoint lacks `[relay]`, every payload goes direct regardless of size unless `direct = "never"`. When both endpoints have a relay, payloads up to `direct_max_bytes` go direct by default unless `direct = "never"`. Larger payloads use the relay by default. To send a larger payload direct in this case, use `--direct --reason TEXT` with `direct = "allowed"`.

`direct = "never"` governs route selection for a new copy. An attempt with `fallback = "evidence"` can still switch to direct via `resume --direct` after a recorded relay failure. Set both `direct = "never"` and `fallback = "never"` in the governing policy to forbid all direct transfers. HopCopy saves the policy, selected route, and reason in each attempt.

## Unknown and refused settings

Unknown keys are rejected in `config.toml`, site-file tables, and nested credential and secret tables. The `[relay.secrets]` setting names are intentionally open-ended, but each setting entry must contain only `command` and `obscure`. Site keys must match the filename and use lowercase letters, digits, underscores, or hyphens. Relay path, remote, root, command, secret-name, and override validation also rejects unsafe values and credential-bearing flags.
