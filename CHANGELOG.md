# Changelog

## 0.1.1 — 2026-12-10

- First release on PyPI: install with `uv tool install hopcopy` or `pip install hopcopy`. The package now carries its README as the project description, with project links, author, and classifiers.

## 0.1.0 — 2026-12-09

- Copies files and directories between a workstation and configured sites over SSH or an optional rclone relay, verifies published content, and saves a receipt.
- Records each attempt so it can be inspected, resumed, or cleaned up; `ls`, `show`, `receipt`, `verify`, `owns`, `follow`, and `history` help manage transfers and their evidence.
- Adds `site` commands for listing, inspecting, checking, setting up, and unlocking sites, plus `copy --detach` for long transfers, `hopcopy mcp` for typed transfer tools, and `hopcopy guard` for protected-site shell commands.
- Provides a `--json` result envelope and consistent exit classes for scripts and agent hosts.
