# herdr-usage

Account usage for Claude, Codex, Antigravity, Grok Build, and OpenCode Go in
[Herdr](https://github.com/herdrdev/herdr). Click **Usage** to see quota windows,
reset times, additional limits, plan details, and provider errors.
Click **System** for CPU utilization, RAM used/available, and used/free space on
the filesystem containing each machine's home directory. System readings update
every five seconds while the popup is open.

Subscription requests run when opening Usage, pressing `r`, or when an expired
Claude or Antigravity reading needs refreshing while Usage is open. Claude results
and failed attempts are cached for at least one hour on each machine, across
popup closes and client restarts. Repeated clicks and `--force` respect that
minimum, and longer provider retry delays are honored. Status-bar labels never
fetch subscription usage.

The patched client opens a **session-wide** overlay. Local and remote workspaces
show the same machine tabs, and opening or closing Usage preserves workspace
focus. Each tab reads the account signed in on that machine. SSH credentials
and provider credentials stay on their original machine.

This is an independent customization based on **Herdr 0.9.3**, distributed as Python
scripts and a version-pinned client patch. It is not an official Herdr feature.
The Python collector and terminal modal support macOS and Linux with Python 3.9+.
The client patch has been tested on macOS; other platforms need validation.

## Install the collector

Install and sign in to the providers you use on each machine you want to read.
Then run the installer from this repository:

```sh
python3 install.py
```

The installer copies scripts to `~/.local/share/herdr-usage/`, creates a default
`~/.config/herdr-usage/config.toml`, adds a Usage command to Herdr, and wraps
Claude's status line while preserving its previous output. Existing usage config
is preserved. Backups go to `~/.local/state/herdr-usage/backups/`.
Use `--no-reload` to install without contacting a running server. Installation
does not fetch account usage. Use `--home PATH` for an isolated installation.

## Configure

Copy or edit [config.example.toml](config.example.toml). No host names, account
identities, credentials, or personal paths are included in the defaults.

```sh
python3 install.py --config /path/to/your/config.toml
```

The default configuration discovers SSH targets from the local Herdr machine
catalog. The patched client passes the current session's machine IDs, so a remote
workspace never reads its own catalog to decide which tabs to show. Explicit
`[[machines]]` entries can override saved targets by ID. Set
`discover_saved_machines = false` to use only configured targets.

Settings include refresh/staleness intervals, the state directory, executable
paths, the remote collector command, and build/install paths. Set
`HERDR_USAGE_CONFIG` to use another config file. Keep private configuration outside
the repository; `config.toml`, `config.local.toml`, and `.env` files are ignored.
Provider login continues to use the CLIs' own credential stores.

## Build the client

Session-wide usage requires the patched **client**. Existing servers can keep
running. Use Rust stable, Zig 0.16.0, and the platform's native build tools.

```sh
git clone https://github.com/herdrdev/herdr.git /path/to/herdr
git -C /path/to/herdr checkout 7b116c05bfda646af39d2524c54e70c751f57ee8
python3 build-client.py /path/to/herdr --test
python3 install-client.py /path/to/herdr/target/release/herdr --shell-rc ~/.zshrc
```

Optional `[client]` settings select the checkout, Zig executable, Rust toolchain,
installation path, and macOS SDK. The SDK override is scoped to the build and
does not change system defaults. Build outputs and SDK paths are not published.
Use `--zig /path/to/zig-0.16.0/zig` to override an older configured Zig executable
for one build. The helper checks the Zig version before applying the patch.

Keep using **`herdr`** to launch and **`herdr update`** to update. The installer
adds a managed function to your shell's startup file (`~/.zshrc` above; select
the appropriate file for your shell). Existing shell settings are preserved and
backed up. For an already-open shell, activate it once:

```sh
source ~/.zshrc
```

New shells activate it automatically. Usage opens inside the same Herdr session;
no separate user-facing command is needed. Behind the scenes, UI launches use
the client at `~/.local/share/herdr-usage/client/herdr`, while CLI commands such
as `herdr update`, `herdr status`, and `herdr pane list` use stock Herdr.
Session attach and remote UI launches also retain Usage.

Detach and reattach after installation (`Ctrl+B`, then `q`, activate the shell
function if needed, then run `herdr`). Existing servers and panes keep running. Stock updates cannot
replace the separately installed Usage client, and its own self-update is
disabled. The installer rejects stock binaries and old builds lacking that guard.
The Usage client stays on its reviewed version until explicitly rebuilt and
reinstalled; newer upstream UI features require a new reviewed client patch.

For diagnostics, `herdr --usage-client-info` identifies the UI client, and
`command herdr` bypasses the shell function. Use `--upstream /path/to/herdr` if
stock Herdr is not on PATH, and `--dry-run` to review the installation paths.
The internal `herdr-usage` launcher remains available for scripts or installations
without shell integration.

Older installations replaced `~/.local/bin/herdr` directly, which let updates
erase Usage's click handler. Remove any old `client.install_path` pointing at
the stock binary before using this installer. Keep stock Herdr installed at its
normal path. The stock client's keyboard popup remains available, but its status
bar has no plugin hook for a clickable session-wide Usage overlay.

## Remote machines

Install the collector on each remote machine using that machine's own login.
The source-only installer can be generated and sent to an SSH target:

```sh
python3 package.py
ssh YOUR_SSH_ALIAS python3 - --no-reload < install-remote.py
```

The bundle contains the source and example config, never your local config,
credentials, usage cache, or projects. The remote collector does not require
the patched client or a reverse SSH connection. By default, reads use batch
authentication, verified host keys, and bounded timeouts. An unavailable remote
stays visible with an error, without substituting another machine's readings.
Older remote collectors can still show Claude and Codex and display a notice to
update for Antigravity, Grok, and OpenCode Go. The collector checks common CLI
install directories when the SSH shell's `PATH` lacks them. Set `agy_binary`,
`grok_binary`, or `opencode_binary` on that machine for other locations.

## Use and diagnose

Click **Usage**, or press `Ctrl+B`, then `u` (the installer chooses an alternate
shortcut if occupied). Use `Tab`/arrow keys, numbers, or mouse clicks to select a
machine; `r` requests a refresh; `Esc`/`q` closes. Quotas remain separate per account.
Open **System** the same way, or use `Ctrl+B`, then `Shift+S` by default. Reinstall
the collector and rebuild/install the patched client to add the System button;
remote machines need the updated collector too.

The stock client can run the terminal popup shortcut, but that fallback uses the
machine where the popup runs. Install the client patch for session-wide behavior.

```sh
python3 ~/.local/share/herdr-usage/usage_status.py --refresh --json
python3 ~/.local/share/herdr-usage/usage_modal.py --machines
python3 ~/.local/share/herdr-usage/usage_modal.py --text
python3 ~/.local/share/herdr-usage/usage_modal.py --system --text
```

Each quota bar fills to the percentage **used**, with the remaining percentage
and reset time alongside. Count-based quotas show their remaining balance.
Missing or expired windows are marked unavailable. Failed reads can use an
account-matched Claude status-line cache, and stale values are marked.
Cached readings past their display lifetime are labeled **aged out**. On macOS,
SSH collectors run Claude and Antigravity reads in the logged-in user's session
when available so the CLIs can access the user's Keychain. `claude_cache_seconds`
can extend the one-hour endpoint cooldown.

Codex reads use its app-server `account/read` and `account/rateLimits/read`.
Claude uses fresh, account-matched readings from Claude Code's usage cache or
status line. It can request its OAuth usage endpoint when no fresh reading is
available.

- **Antigravity** shows limits per model group, including count-based balances
  when reported. Sign in with a Google account. The collector runs `agy usage
  --json` on CLI 1.5.22 or later and uses the read-only `/usage` command on
  versions 1.1.11 through 1.5.21. [Antigravity quota docs](https://antigravity.google/docs/cli/commands/usage/)
- **Grok Build** shows the weekly or monthly subscription period reported by
  Grok. Sign in with `grok login`. The collector uses `grok usage --json`, with a
  billing RPC fallback for legacy versions. [Grok usage docs](https://docs.grok.com/build/agents-window/help/models-and-usage/usage-limits)
- **OpenCode Go** shows the 5-hour, weekly, and monthly subscription limits. It
  uses the OpenCode CLI login when available. For a Go API key, set
  `OPENCODE_API_KEY` in the collector's environment or connect Go in an OpenCode
  version that stores API keys in `auth.json`. [OpenCode Go usage docs](https://opencode.ai/docs/console/go/#usage)

The collector requests account data without sending model prompts. Reinstall the
collector on each machine to add these providers to the existing Usage popup.

## Auto-approve tool requests

Auto-approve starts off. Register the Codex and Antigravity (`agy`) hooks on
each machine where you want to use them:

```sh
python3 install.py --auto-approve
ssh YOUR_SSH_ALIAS python3 - --no-reload --auto-approve < install-remote.py
```

Open `/hooks` in Codex and trust the installed hook. Restart agent processes
after registering a hook so they load it. Antigravity lists the registered
hook under `/hooks`. [Codex hooks](https://learn.chatgpt.com/docs/hooks#permissionrequest),
[Antigravity hooks](https://antigravity.google/docs/hooks/#antigravity-cli)

In Herdr, press the prefix followed by `Shift+A` to open **Auto-approve** for the
focused session. Press `c` for Codex or `g` for Antigravity to toggle that agent
for 30 minutes. The popup shows the state of both agents. The installer reports
the assigned shortcut if the default is occupied.

The managed launcher exposes `herdr approve` from your shell. Existing
installations can run the collector command directly or reinstall the launcher
using the existing patched binary.

```sh
herdr approve on
herdr approve status
herdr approve on --machine development --minutes 45
herdr approve off --machine development
herdr approve off
python3 ~/.local/share/herdr-usage/approval.py status
```

`on` enables Codex and Antigravity for 30 minutes by default. In a Herdr pane
it applies to the pane’s session. `--session NAME` selects a named session.
`--machine` uses an enabled saved machine’s SSH target and session. Approval
expires on its own, or when the Herdr server replaces that session’s socket.
The permission adapters handle individual tool requests. Questions and
requests to accept a plan remain interactive.

Install the additional adapters with `--approval-agent claude` or
`--approval-agent opencode`. OpenCode requires version 2 and a server launched
inside the target Herdr session. Use `herdr approve on --agent claude` or
`herdr approve on --agent opencode` to enable them. `off` clears all adapters
for the selected session unless you supply `--agent`.
[Claude Code hooks](https://code.claude.com/docs/en/hooks#permissionrequest),
[OpenCode permission hooks](https://opencode.ai/docs/build/plugins/server/#permissions-1)

Grok Build’s `PreToolUse` hook delegates to its normal permission flow when it
returns `allow`. Manage its approval mode within the Grok CLI.
[Grok terminal hooks](https://docs.grok.com/build/features/hooks),
[Grok hook decision semantics](https://github.com/xai-org/grok-build/blob/main/crates/codegen/xai-grok-pager/docs/user-guide/10-hooks.md)

## Development

```sh
python3 package.py
python3 -m unittest discover -v
python3 build-client.py /path/to/herdr --test
python3 smoke_herdr_popup.py --stock /path/to/stock/herdr --patched /path/to/patched/herdr
# Exercise the separate launcher after an atomic replacement of stock Herdr:
python3 smoke_herdr_popup.py --stock /path/to/older/herdr --patched /path/to/patched/herdr --simulate-update /path/to/newer/herdr
```

Python tests use temporary state and mocked providers. The optional terminal
smoke test creates and removes a disposable session. CI runs Python tests on
macOS and Linux; it does not sign into providers or contact saved SSH machines.

## Remove

Run `herdr approve off` in any armed session, including saved SSH sessions, and
remove the `approval.py hook` entries added to Codex or Claude Code, the
`herdr-usage-auto-approve` hook in Antigravity, and the OpenCode plugin if installed.
Remove the `herdr-usage-status`, `herdr-usage-popup`, and `herdr-system-popup` managed blocks from Herdr's
config. Restore Claude's `statusLine` from
`~/.local/state/herdr-usage/previous-statusline.json`, then reload Herdr config.
Remove the `herdr-usage-launcher` managed block from your shell startup file,
open a new shell, and reattach using stock `herdr`. The `herdr-usage` launcher,
private client, installed scripts, and usage config can then be removed.

## License

Apache-2.0. The client patch contains modifications to Herdr (Apache-2.0).
Bundled Tomli retains its MIT license. See [NOTICE](NOTICE).
