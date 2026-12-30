# Threadline

[中文](README.md) · [Installation](docs/INSTALL.md) · [Workflow examples](docs/WORKFLOWS.md) · [Architecture](docs/ARCHITECTURE.md) · [Contributing](CONTRIBUTING.md)

Keep editing in your original directory while a second coding assistant works in an isolated copy. Preview the combined result, ask for revisions, or apply the changes you approved. If you change your mind, undo checks for edits made since the apply.

Threadline is a local MCP server and CLI for macOS. It integrates with Codex, Antigravity, Claude Code and DeepSeek Harness. The core uses only the Python standard library.

## Try it without an account

Run these commands from the repository root with Python 3.9+ and Git.

```bash
python3 -B -m threadline demo
python3 -B -m threadline demo --conflict
python3 -B -m threadline doctor
```

The first demo changes `Hello!` to `Hello, Threadline!` and restores the original. The second simulates a conflicting edit and keeps your version. Only the peer editor is simulated. Both demos use real temporary files, the SQLite ledger and the normal review path. They do not open your project or assistant history.

`doctor` checks Git, the MCP handshake and 16 tools, private ledger permissions, and whether macOS can restrict writes to a copy. If a nested sandbox blocks the check, rerun it from a regular macOS terminal. Use `--json` with either command for structured output.

## Connect a host

Keep the checkout in a stable location. Inspect the plan before writing any configuration.

```bash
python3 -B scripts/install_local_mcp.py --dry-run --host codex
```

To accept the plan, rerun the command without `--dry-run` and restart the host. Repeat `--host` to select more than one of `codex`, `antigravity`, `claude_code` and `deepseek`. Omitting it targets every detected host. Use `bridge_status` to check the connection. Real collaboration requires the corresponding local CLIs and accounts.

**Check what you are allowed to share first.** Your chosen assistant may send prompts, files, screenshots and other context to its provider. Redaction covers known patterns only. The local ledger, sandbox copies, logs and recovery bundles can contain private data. See the [data handling policy](SECURITY.md).

## Review a change

1. Ask the host to use `peer_delegate` with a narrow `touch_files` scope and trusted `verify_cmds`. Give the task a name such as `fix-total`. The assistant edits the copy.
2. Use `peer_apply(action="list")` to find the ID. Use `peer_apply(action="preview", task_slug=ID)` to inspect the changes against the current files. Preview runs no project commands. Check conflicts, permission changes and `diff_incomplete`.
3. Request another round with `peer_iterate` or, **after approval**, call `peer_apply(action="apply", task_slug=ID, review_token=TOKEN)` using the ID and token from that preview. Changes to the tracked state invalidate the token. Configured verification commands run again.
4. Use `peer_apply(action="undo", task_slug=ID)` to undo a recent apply, or `discard` to close an unapplied task. Specify the ID when several tasks can be undone. Normal cleanup retains up to three undo bundles per project for up to 24 hours. Use Git for durable history.

New Git tasks copy one baseline commit from the local repository. They keep a private index, refs and objects. Checks that need earlier history or tags may fail. Use `include_dirty=false` or `--no-dirty` to base source excerpts, repository rules and in-project attachments on the committed version. Explicitly supplied external material, project pins and mounted dependencies remain separate inputs. If verification would require excluded edits, inspect `unverified_files` before dispatching again.

If you see `recovery_required`, pause other writers. Preserve the directory in `recovery_path`, the isolated copy and any later edits. Check the manifest, files and task status before retrying. Cleanup skips protected recovery bundles. See the [recovery guide](docs/WORKFLOWS.md) for details.

The terminal review view is read-only. Replace the path and task name below with your own. The CLI currently uses Chinese for human-readable output.

```bash
python3 -B -m threadline review --workspace /path/to/project
python3 -B -m threadline review fix-total --workspace /path/to/project
python3 -B -m threadline apply --action preview --slug fix-total --workspace /path/to/project
```

The last command prints JSON. A blocked preview is a successful query with `can_apply=false`. A refused write or a failed verification returns a nonzero exit code. The token is a version check and does not grant permission. Legacy clients can still apply without a token. Files are replaced individually, with compensation for caught errors. A crash or power loss may require manual recovery.

If you forget an ID, try `python3 -B -m threadline search 'old_flag' --workspace /path/to/project`. The search treats underscores and percent signs literally. Results cover matching exchanges, active pins and recent sessions. It checks up to 20 sessions per runtime and uses bounded excerpts for file-based histories. Each exchange includes its ID and the field that matched.

## Read long handoffs and check revisions

If `peer_sync_context` returns a partial batch, sync again for the remaining messages. By default, only messages whose full text fits in the response are marked as read. If a single message exceeds the MCP limit, run the CLI with the receiving host and the same ledger. For example, to preview the Codex inbox without marking messages as read, run `python3 -B -m threadline --runtime codex sync --workspace /path/to/project --keep-unread`. Omit `--keep-unread` to mark the returned messages as read.

For code revisions, check `round_changed` in the gate report. The file count covers the cumulative changes in the isolated copy. A revision that leaves the previous result unchanged requires another review, even when that count is positive.

## Verify a checkout

```bash
python3 -B scripts/check.py
python3 -B scripts/check_repository.py
```

See the [benchmark methodology and validation record](docs/VALIDATION-5.2.md) for the exact workloads and limitations. The [full tool table](README.md) is checked against the schema in CI. Most contributor documentation is in Chinese.

[MIT license](LICENSE)
