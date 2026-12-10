# HopCopy

HopCopy copies files and directories between your workstation and accounts you reach over SSH, such as a login on a research cluster, or between two such accounts. It answers the questions `scp` and `rsync` leave open after a transfer: did everything arrive, is it intact, and is anything left half done?

```text
hopcopy copy ~/project/inputs cluster1:/scratch/alice/inputs
hopcopy copy cluster1:/scratch/alice/run42/results.parquet ~/project/results.parquet
```

- **Checked before it appears.** HopCopy hashes the content at the source and checks it on the receiving side before the destination path appears.
- **Never overwrites.** A copy goes to a new path. An existing destination is refused, unless it already holds identical content and you pass `--if-exists same`.
- **A record of every copy.** Each copy is recorded as an attempt that you can list, follow, resume after a dropped connection, or clean up. A finished copy has a receipt that you can verify the destination against later.
- **No HopCopy install on the remote.** HopCopy sends what it needs over SSH, so a copy over SSH needs only Bash and Python 3.8 or newer there. A relay also needs rclone on both ends.
- **A relay for large copies.** With rclone on both ends, large copies can travel through shared cloud storage instead of through the SSH connection.
- **Ready for scripts and agents.** Every command has `--json` output and stable exit codes, and an MCP server is included.

HopCopy is not a sync tool and not a drop-in `scp`: each account needs a short site file first (the quick start writes them), and the SSH login must work without a prompt.

## Requirements

- Workstation: Linux or macOS, Python 3.11 or newer, and an OpenSSH client.
- Remote account: Linux, Bash, and Python 3.8 or newer; HopCopy itself is not installed there. Your SSH configuration needs a host alias for it that logs in without asking for anything, with a key (an SSH agent is fine) or a shared connection that is already open. HopCopy does not answer password or one-time-code prompts.
- Relay (optional): rclone 1.68 or newer on both ends; see step 3 of the quick start. Copies over SSH alone need no rclone.

## Install

```text
uv tool install hopcopy
```

`pipx install hopcopy`, or `pip install hopcopy` in a virtual environment, works as well. HopCopy has no dependencies outside the Python standard library, and `hopcopy version` confirms the installation.

To install from source, clone <https://github.com/flin2/hopcopy> and run `uv tool install ./hopcopy`. The repository uses SHA-256 object IDs, so cloning it needs Git 2.41 or newer.

## Quick start

The first two steps make a copy over SSH in a few minutes. You write two short site files, one for this workstation and one for the remote account, check the remote account, and copy one small file to it. Step 3 adds a relay for large copies; it is optional, but recommended if you copy large data.

- The steps write `workstation.toml` and `cluster1.toml` under `$HOME/.config/hopcopy/sites/`, replacing them if they exist. Run them on a workstation without HopCopy configuration, with `XDG_CONFIG_HOME` unset; for an existing configuration, see [Sites and configuration](https://github.com/flin2/hopcopy/blob/main/docs/sites.md).
- They use an unused `hopcopy-quickstart` directory in your home on both ends.
- `cluster1` is the name HopCopy uses for the remote account. Keep it for the quick start; the only value to change is your SSH alias.

### 1. Describe the two ends

Set `ssh_alias` on the second line to the host alias you use with `ssh`. The block stops at the first command that fails.

```sh
(
  set -e
  ssh_alias=cluster1
  ssh -n -o BatchMode=yes "$ssh_alias" true
  remote_user="$(ssh -n "$ssh_alias" id -un)"
  remote_host="$(ssh -n "$ssh_alias" hostname -f)"
  sites="$HOME/.config/hopcopy/sites"
  mkdir -p "$sites" "$HOME/.cache/hopcopy-work" "$HOME/hopcopy-quickstart"
  ssh -n "$ssh_alias" 'mkdir -p "$HOME/.cache/hopcopy-work" "$HOME/hopcopy-quickstart"'
  cat > "$sites/workstation.toml" <<EOF
schema = 1

[site]
key = "workstation"
user = "$(id -un)"
hostnames = ["*"]

[ssh]
alias = "local"

[work]
parents = ["~/.cache/hopcopy-work"]
EOF
  cat > "$sites/cluster1.toml" <<EOF
schema = 1

[site]
key = "cluster1"
user = "$remote_user"
hostnames = ["$remote_host"]

[ssh]
alias = "$ssh_alias"

[work]
parents = ["~/.cache/hopcopy-work"]
EOF
  printf 'HopCopy quick start\n' > "$HOME/hopcopy-quickstart/input.txt"
)
```

- The `BatchMode` line prints nothing when the alias logs in without a prompt, which is what HopCopy needs. If it reports `Permission denied`, load your key into the SSH agent or open a shared connection first.
- A site file records which account and host HopCopy must find at that end, and HopCopy refuses to copy when it finds another. The workstation is a site too: `alias = "local"` marks it as this machine. Each end gets a work directory, where HopCopy stages a copy before it publishes it.
- `cluster1.toml` records the exact name of the login node that answered. If your alias can reach several login nodes, replace that name in `hostnames` with a pattern that matches all of them, such as `login*.example.org`, before the next step; otherwise a session that lands on another node stops with `identity_mismatch`.

### 2. Check the site and copy a file

```sh
hopcopy site check cluster1
hopcopy copy "$HOME/hopcopy-quickstart/input.txt" cluster1:~/hopcopy-quickstart/input.txt
```

Every line of `site check` should start with `ok`; a `FAIL` line comes with a `fix:` hint. The copy ends with these lines:

```text
outcome: published
verdict: published via direct (small_payload)
```

The file is now at `~/hopcopy-quickstart/input.txt` on the remote account, checked against its hash. `hopcopy ls` lists the copy with its attempt ID, and `hopcopy receipt ATTEMPT` shows its receipt. Each copy needs a new destination, so choose a new file name to copy again.

### 3. Optional but recommended: a relay for large copies

A relay is an rclone remote that both ends can reach, such as a bucket in cloud storage. Once both site files have a `[relay]` table, copies above 1 MiB (`direct_max_bytes`) go through the relay by default and smaller ones still go over SSH. From then on a large copy fails while the relay does not work, so add the tables when both ends are ready.

You need:

- rclone 1.68 or newer on both ends. Distribution packages can be older (Debian 13 ships 1.60), so check `rclone version`; rclone's own installer or its release downloads give the current version.
- An rclone remote on each end that points to the same storage. This example calls it `standin` and uses rclone's default configuration file, unencrypted; set `rclone_remote` to your remote's name. For an encrypted rclone configuration and its credential command, see [Sites and configuration](https://github.com/flin2/hopcopy/blob/main/docs/sites.md#endpoint-setup-and-relay-credentials).

Run the three blocks of this step in one terminal, in order: the later blocks use the variables the first one sets. First find rclone on both ends, using the same `ssh_alias` as in step 1.

```sh
ssh_alias=cluster1
rclone_remote=standin
RCLONE="$(command -v rclone)"
REMOTE_RCLONE="$(ssh -n "$ssh_alias" 'command -v rclone')"
REMOTE_HOME="$(ssh -n "$ssh_alias" 'printf %s "$HOME"')"
printf 'workstation rclone: %s\nremote rclone: %s\n' "$RCLONE" "$REMOTE_RCLONE"
```

Both lines must show an absolute path. The lookup over SSH uses the remote's non-interactive `PATH`, so an empty remote path usually means rclone is installed outside it: set `REMOTE_RCLONE` (or `RCLONE`) to rclone's absolute path by hand before you continue.

Then add the relay to both site files. Run this block once: it appends a `[relay]` table to each file, and a second `[relay]` table makes a file invalid, after which HopCopy refuses every copy until it is fixed. To start over, rerun step 1, which rewrites both files.

```sh
cat >> "$HOME/.config/hopcopy/sites/workstation.toml" <<EOF

[relay]
rclone = "$RCLONE"
config = "$HOME/.config/rclone/rclone.conf"
remote = "$rclone_remote"
root = "hopcopy-quickstart"
EOF
cat >> "$HOME/.config/hopcopy/sites/cluster1.toml" <<EOF

[relay]
rclone = "$REMOTE_RCLONE"
config = "$REMOTE_HOME/.config/rclone/rclone.conf"
remote = "$rclone_remote"
root = "hopcopy-quickstart"
EOF
```

Finally check the relay and copy a 2 MiB file through it:

```sh
hopcopy site check workstation
hopcopy site check cluster1 --roundtrip --with workstation
dd if=/dev/zero of="$HOME/hopcopy-quickstart/large-input.bin" bs=1048576 count=2
hopcopy copy "$HOME/hopcopy-quickstart/large-input.bin" cluster1:~/hopcopy-quickstart/input-relay.bin
```

The second check sends a small object through the relay in both directions and removes it. The copy should end with `verdict: published via relay (large_payload)`. If you repeat this step, give the copy a new destination name.

If the rclone remote does not exist yet on one end, `hopcopy site setup workstation` or `hopcopy site setup cluster1` runs rclone's interactive setup there and then checks the site. To return to SSH only, delete the `[relay]` tables from both site files, or rerun step 1.

## Next steps

- **Copy to other filesystems.** HopCopy stages a copy on the destination's filesystem. Before copying to another one, such as a scratch area, add a directory on it to `[work] parents` in that site's file; otherwise the copy is refused with `wrong device`. See [Sites and configuration](https://github.com/flin2/hopcopy/blob/main/docs/sites.md).
- **Long copies.** `hopcopy copy SRC DST --detach` runs the copy in the background and prints a `hopcopy follow ATTEMPT` command for live progress; `hopcopy resume ATTEMPT` continues an interrupted copy. See [Commands](https://github.com/flin2/hopcopy/blob/main/docs/commands.md).
- **Scripts and agents.** Add `--json` to any command for one JSON envelope with a stable error code. `hopcopy mcp` serves typed transfer tools to any host that supports MCP. `hopcopy guard` classifies shell commands that would copy to a protected site directly; a pre-command hook should allow a command only when `guard` exits 0 with `verdict` `allow`. [Agent guidance](https://github.com/flin2/hopcopy/blob/main/docs/agent-guidance.md) is a one-page guide for agent hosts. The same guide comes as an [agent skill](https://github.com/flin2/hopcopy/tree/main/skills/hopcopy), so an agent loads it when a transfer comes up: copy the `skills/hopcopy` folder into your host's skills folder, such as `~/.claude/skills/` for Claude Code.

## Documentation

- [Commands](https://github.com/flin2/hopcopy/blob/main/docs/commands.md): every command, result, exit class, and error code.
- [Sites and configuration](https://github.com/flin2/hopcopy/blob/main/docs/sites.md): site files, workstation settings, routes, and relay credentials.
- [Conventions](https://github.com/flin2/hopcopy/blob/main/docs/conventions.md): the JSON envelope, exit codes, and progress events.
- [Example files](https://github.com/flin2/hopcopy/tree/main/examples): a `config.toml` and three site files with every setting, using `alice`, `example.org` host patterns, and the `standin` remote as placeholders.
- [Changelog](https://github.com/flin2/hopcopy/blob/main/CHANGELOG.md).

## License

HopCopy is licensed under [GPL-3.0-or-later](https://github.com/flin2/hopcopy/blob/main/LICENSE).
