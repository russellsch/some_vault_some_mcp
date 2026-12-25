# Run shared vaults on Linux with systemd

Run one user service for all local MCP clients. It listens on `http://127.0.0.1:3789/mcp` and also serves authenticated SSE at `/sse`. Each client gets its own token and permissions. The service owns each vault exclusively, so remove old stdio launches for the same vaults.

Use this setup for **trusted processes on your workstation**. A process running as your Linux user may read vaults or tokens directly. For untrusted agents, isolate them from the service account, its files and other agents’ credentials. Give each agent only its own token and network access to MCP.

## 1. Install a reviewed revision

Use an existing Linux account that owns the vault files. Start with local, backed-up vaults on always-mounted storage. Keep config, indexes, locks and credentials outside every vault and sync folder.

**Before switching servers**, follow [upgrade and recovery](README.md#splitting-a-note). Stop old servers and confirm the physical lock directory. The default is `~/.local/state/some-vault-mcp/locks`. If you already use another directory, including the [Docker example](README.md#docker), keep it. Set the same absolute `VAULT_LOCK_DIR` in your shell and the service environment file below. Never start against an empty replacement.

Run these commands in a clean checkout of the release or commit you want, with [uv](https://docs.astral.sh/uv/) installed. Use the same shell for setup. Reserve this virtual environment for the service. Reinstalling the project refreshes its code and templates even when the version number stays the same.

```bash
config="$HOME/.config/some-vault-mcp"
venv="$HOME/.local/share/some-vault-mcp/.venv"
units="$HOME/.config/systemd/user"
install -d -m 700 "$config" "$HOME/.local/share/some-vault-mcp"
mkdir -p "$units"
UV_PROJECT_ENVIRONMENT="$venv" uv sync --locked --no-dev --no-editable --python 3.12 \
  --reinstall-package some-vault-some-mcp
```

The wheel includes the [unit](src/some_vault_some_mcp/systemd/some-vault-mcp.service) and [example policy](src/some_vault_some_mcp/systemd/vaults.example.yaml). Copy them once. Existing files are preserved.

```bash
templates=$("$venv/bin/python" -c 'from pathlib import Path; import some_vault_some_mcp as m; print(Path(m.__file__).parent / "systemd")')
test -e "$units/some-vault-mcp.service" || install -m 644 "$templates/some-vault-mcp.service" "$units/"
test -e "$config/vaults.yaml" || install -m 600 "$templates/vaults.example.yaml" "$config/vaults.yaml"
```

## 2. Configure vaults and credentials

Edit `~/.config/some-vault-mcp/vaults.yaml`. Replace all three example paths with absolute paths. Use existing vault directories and a private index directory. YAML paths do not expand `~` or `$HOME`.

| Identity | Work (default) | Personal |
| --- | --- | --- |
| `codex` | Read except `Private/`. Also create and edit under `Projects/`. | No access |
| `claude` | Read except `Private/`. | Blind append to the existing `Inbox.md` only |

Review the [permission rules and tag privacy settings](README.md#shared-vaults) before using real notes. The service can index private content. The unit selects [Snowflake Arctic Embed M v1.5](README.md#shared-vaults) for local English search. FastEmbed downloads about 436 MB of weights on first use into `~/.cache/some-vault-mcp/fastembed`. Leave queries in plain language. The server supplies the search instruction.

Existing units keep their model until you update them. To switch, set `Environment=EMBEDDING_PROVIDER=fastembed` and `Environment=FASTEMBED_MODEL=Snowflake/snowflake-arctic-embed-m-v1.5` under `[Service]`. Check that `tokens.env` does not override either setting. Reload the user manager and restart the service. Allow time for the indexes to rebuild. To keep the CLI's Nomic default, omit the model setting.

Generate credentials once. This creates a private file and refuses to overwrite existing tokens. Match each `token_env` in the YAML to one unique token. Keep the file out of source control.

```bash
"$venv/bin/python" - <<'PY'
import os
from pathlib import Path
from secrets import token_urlsafe

os.umask(0o077)
with (Path.home() / ".config/some-vault-mcp/tokens.env").open("x") as output:
    for name in ("CODEX_VAULT_TOKEN", "CLAUDE_VAULT_TOKEN"):
        print(f"{name}={token_urlsafe(32)}", file=output)
PY
```

If needed, add `VAULT_LOCK_DIR=/absolute/path/to/existing/locks` to that file. Leave single-vault settings such as `VAULT_PATH` unset. Check both storage entries say `available` and the denied path has no actions. The network server checks token values at startup.

```bash
export VAULT_CONFIG="$config/vaults.yaml"
"$venv/bin/some-vault-some-mcp" config validate
"$venv/bin/some-vault-some-mcp" access explain --identity codex --vault work --path Private/Plan.md
systemd-analyze --user verify "$units/some-vault-mcp.service"
```

## 3. Start the service

The unit restarts on failure. Use this login setup only for always-mounted local vaults that are ready for writable access.

**For [locally synced folders](README.md#splitting-a-note), skip automatic startup.** Set `Restart=no` in the unit and leave it disabled. Reload the user manager and use `systemctl --user start some-vault-mcp.service` manually only after following the paused-sync procedure.

```bash
systemctl --user daemon-reload
systemctl --user enable --now some-vault-mcp.service
systemctl --user status some-vault-mcp.service
```

By default the service follows your user manager. For unattended startup, [enable lingering](https://man7.org/linux/man-pages/man1/loginctl.1.html) with `loginctl enable-linger "$USER"` only if home, vaults and state are available before login.

## 4. Connect agents

Give each client only its own token through its environment. Do not source the entire `tokens.env` file into a client. For [Codex](https://developers.openai.com/codex/mcp/), add this table to `~/.codex/config.toml`.

```toml
[mcp_servers.some-vault-mcp]
url = "http://127.0.0.1:3789/mcp"
bearer_token_env_var = "CODEX_VAULT_TOKEN"
```

For [Claude Code](https://code.claude.com/docs/en/mcp#environment-variable-expansion-in-mcpjson), merge this entry into the trusted project’s `.mcp.json`. Keep the variable reference literal.

```json
{
  "mcpServers": {
    "some-vault-mcp": {
      "type": "http",
      "url": "http://127.0.0.1:3789/mcp",
      "headers": {"Authorization": "Bearer ${CLAUDE_VAULT_TOKEN}"}
    }
  }
}
```

On a trusted workstation, launch each client from its own terminal with the corresponding command. For isolated clients, provision each token separately through the client’s secret manager.

```bash
CODEX_VAULT_TOKEN="$(sed -n 's/^CODEX_VAULT_TOKEN=//p' ~/.config/some-vault-mcp/tokens.env)" codex
CLAUDE_VAULT_TOKEN="$(sed -n 's/^CLAUDE_VAULT_TOKEN=//p' ~/.config/some-vault-mcp/tokens.env)" claude
```

Call `list_vaults` in each client. Codex should see only `work`. Claude should see both vaults. Verify a permitted read and a denied read before enabling writes in your workflow. For remote clients, use the [TLS reverse proxy settings](README.md#connect-clients).

For agents that share project memory, adapt the [suggested agent instructions](README.md#suggested-agent-instructions) to the vault each client can use. In this guide, use `work` for shared notes. Give read-only clients only the lookup instructions.

## Operations and upgrades

- **Logs** — `journalctl --user -u some-vault-mcp.service -n 100 -f`. Check for missing tokens, offline roots or another server holding a lock.
- **Policy or token changes** — drain active calls, validate the updated policy, run `systemctl --user restart some-vault-mcp.service` and reconnect clients with fresh credentials.
- **Shutdown** — the shared server gives open connections up to 10 seconds to drain. Active vault workers can take longer. They finish before the server releases each vault lock. If a client loses a write response, check the note before retrying.
- **Retire the service** — run `systemctl --user disable --now some-vault-mcp.service` after draining work. Preserve vaults, locks and private state for recovery.

### Upgrade a running installation

1. Drain active calls and finish pending splits with the original version. Run `systemctl --user stop some-vault-mcp.service`.
2. Follow the [backup and recovery procedure](README.md#splitting-a-note). Preserve the vaults, indexes, journals and lock directory together.
3. Repeat step 1 of this guide at the new revision. Compare the installed unit with the new template and merge changes. Keep the policy and tokens.
4. Rerun the validation commands, then `systemctl --user daemon-reload` and `systemctl --user start some-vault-mcp.service`. Repeat the client checks.
