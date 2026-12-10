# Changelog

## 0.1.2 — 2026-12-10

- Publishes on file systems that refuse hard links across directories and exclusive renames, such as BeeGFS: a file is renamed into the destination directory under a temporary `.hopcopy-<attempt>.park` name and linked from there, and a directory is renamed into place where the file system never lets a rename replace a directory. Existing file systems keep their methods. `resume`, `inspect`, `cleanup --abandon`, and `owns` handle the park name, and the checkpoint list gains `ep.parked`.
- `site check` reports each work parent's file and directory publication methods, found by creating and removing small probe files there, and fails a parent that has none. Before, the probe tested a link within one directory and could pass a file system on which publication then failed.
- Adds `skills/hopcopy/SKILL.md`, the agent guidance as an agent skill that a host such as Claude Code loads when a transfer comes up; the README says how to install it.
- Releases are uploaded to PyPI by a GitHub Actions workflow through trusted publishing, with build attestations, instead of from a maintainer's machine.

## 0.1.1 — 2026-12-10

- First release on PyPI: install with `uv tool install hopcopy` or `pip install hopcopy`. The package now carries its README as the project description, with project links, author, and classifiers.

## 0.1.0 — 2026-12-09

- Copies files and directories between a workstation and configured sites over SSH or an optional rclone relay, verifies published content, and saves a receipt.
- Records each attempt so it can be inspected, resumed, or cleaned up; `ls`, `show`, `receipt`, `verify`, `owns`, `follow`, and `history` help manage transfers and their evidence.
- Adds `site` commands for listing, inspecting, checking, setting up, and unlocking sites, plus `copy --detach` for long transfers, `hopcopy mcp` for typed transfer tools, and `hopcopy guard` for protected-site shell commands.
- Provides a `--json` result envelope and consistent exit classes for scripts and agent hosts.
