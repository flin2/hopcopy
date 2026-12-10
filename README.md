# HopCopy

HopCopy copies files and directories between a workstation and configured remote sites over SSH, or through an optional rclone relay, and verifies published content against a saved receipt. Each copy is recorded as an attempt that can be inspected, followed, resumed, and cleaned up.

## Requirements

- Workstation: Linux or macOS, Python 3.11 or newer, and an OpenSSH client.
- Remote site: Linux, Bash, and Python 3.8 or newer; nothing is installed there.
- Relay: rclone 1.68 or newer on each endpoint configured with `[relay]`; no relay is needed for direct copies. Distribution packages can be older (Debian 13 ships 1.60), so check `rclone version`; rclone's own installer or release downloads give the current version.

## Install

Install a release from its tag in this repository. The repository uses SHA-256 object IDs, so cloning it needs Git 2.41 or newer.

```
git clone --branch v0.1.0 https://github.com/flin2/hopcopy.git
uv tool install ./hopcopy
```

`pip install ./hopcopy` into a virtual environment works as well. HopCopy has no dependencies outside the Python standard library.

## Quick start

This example assumes that your SSH configuration has a host alias named `cluster1`. Replace it with the alias you use for your site. It creates the local site first, then configures and checks the remote site, makes a direct copy, and finally shows where to add relay settings before a relay copy. The remote destination directory must be writable by your account.

Run the quick start on a workstation without existing HopCopy configuration and with `XDG_CONFIG_HOME` unset. It writes to HopCopy's default configuration directory, `$HOME/.config/hopcopy`, replacing `config.toml`, `sites/workstation.toml`, and `sites/cluster1.toml` if they exist.

```sh
mkdir -p "$HOME/.config/hopcopy/sites" "$HOME/.cache/hopcopy-work" "$HOME/hopcopy-quickstart"
cat > "$HOME/.config/hopcopy/config.toml" <<'EOF'
[alias]
workstation = "local"
cluster1 = "cluster1"
EOF
cat > "$HOME/.config/hopcopy/sites/workstation.toml" <<EOF
schema = 1

[site]
key = "workstation"
title = "This workstation"
user = "$(id -un)"
hostnames = ["*"]

[ssh]
alias = "local"

[work]
parents = ["$HOME/.cache/hopcopy-work"]
EOF
REMOTE_USER="$(ssh -n cluster1 id -un)"
REMOTE_HOST="$(ssh -n cluster1 hostname -f)"
cat > "$HOME/.config/hopcopy/sites/cluster1.toml" <<EOF
schema = 1

[site]
key = "cluster1"
title = "Example site"
user = "$REMOTE_USER"
hostnames = ["$REMOTE_HOST"]

[ssh]
alias = "cluster1"
python = "python3"

[work]
parents = ["\$HOME/.cache/hopcopy-work"]
EOF
ssh -n cluster1 'mkdir -p "$HOME/.cache/hopcopy-work" "$HOME/hopcopy-quickstart"'
printf 'HopCopy quick start\n' > "$HOME/hopcopy-quickstart/input.txt"
hopcopy site check cluster1
hopcopy copy "$HOME/hopcopy-quickstart/input.txt" cluster1:~/hopcopy-quickstart/input.txt
```

The block records the exact name of the login node that answered. If the `cluster1` alias can reach several login nodes, replace that name in `hostnames` with a pattern that matches all of them, such as `login*.example.org`; otherwise a session that lands on another node stops with `identity_mismatch`.

These commands assume the `standin` rclone remote is configured on both endpoints with unencrypted rclone configs; see [Sites and configuration](docs/sites.md#endpoint-setup-and-relay-credentials) for setup with `hopcopy site setup` and the additional settings for encrypted configurations.

The `command -v rclone` lookup over SSH uses the remote's non-interactive `PATH`; if `REMOTE_RCLONE` (or `RCLONE`) is empty, set it to rclone's absolute path on that endpoint before the `cat >>` lines. The block appends a `[relay]` table to each site file, so run it once: to repeat it, first rerun the three `cat >` commands of the first block, which rewrite the files. A second `[relay]` table makes the site file invalid, and HopCopy then refuses every copy until it is fixed.

```sh
RCLONE="$(command -v rclone)"
cat >> "$HOME/.config/hopcopy/sites/workstation.toml" <<EOF
[relay]
rclone = "$RCLONE"
config = "$HOME/.config/rclone/rclone.conf"
remote = "standin"
root = "hopcopy-quickstart"
require_encrypted_config = false
EOF
REMOTE_RCLONE="$(ssh -n cluster1 'command -v rclone')"
REMOTE_HOME="$(ssh -n cluster1 'printf %s "$HOME"')"
cat >> "$HOME/.config/hopcopy/sites/cluster1.toml" <<EOF
[relay]
rclone = "$REMOTE_RCLONE"
config = "$REMOTE_HOME/.config/rclone/rclone.conf"
remote = "standin"
root = "hopcopy-quickstart"
require_encrypted_config = false
EOF
hopcopy site check workstation
hopcopy site check cluster1 --roundtrip --with workstation
dd if=/dev/zero of="$HOME/hopcopy-quickstart/large-input.bin" bs=1048576 count=2
hopcopy copy "$HOME/hopcopy-quickstart/large-input.bin" cluster1:~/hopcopy-quickstart/input-relay.bin --json
```

The example site files use `alice`, `example.org` host patterns, and the `standin` remote as placeholders. Replace them with your remote account, host pattern, and configured rclone remote. Large copies may require `--yes-large` according to `confirm_above_bytes`.

## Documentation

- [Commands](docs/commands.md) describes every command, result, exit class, and error code.
- [Sites and configuration](docs/sites.md) describes site files, workstation settings, routes, and relay credentials.
- [Agent guidance](docs/agent-guidance.md) gives a short operating guide for agent hosts.
- [Conventions](docs/conventions.md) describes the JSON envelope, exit-code conventions, and progress events.

## Following and long copies

Use `hopcopy copy --detach` to start a long copy after its plan has passed in the foreground. The result includes an attempt ID and a `next` command; use `hopcopy follow ATTEMPT` to see live progress, `hopcopy inspect ATTEMPT` to reconcile endpoint and publication evidence, and `hopcopy resume ATTEMPT` to continue an interrupted attempt. `hopcopy cleanup ATTEMPT` retries cleanup of owned temporary work.

## MCP server

`hopcopy mcp` serves six typed transfer tools over standard input and output for any host that supports MCP. Register the server with the command `hopcopy mcp`; see [Commands](docs/commands.md#hopcopy-mcp) for the tool list.

## Guard

`hopcopy guard` classifies shell text for direct `scp`, `sftp`, `rsync`, or `rclone` use against configured protected sites. An agent host can call it from a pre-command hook; see [Commands](docs/commands.md#hopcopy-guard).

## License

HopCopy is licensed under [GPL-3.0-or-later](LICENSE).
