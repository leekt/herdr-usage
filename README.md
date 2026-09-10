# herdr-usage

Claude and Codex account usage in [Herdr](https://github.com/herdrdev/herdr).
Click **Usage** to see 5-hour and weekly quotas, reset times, additional limits,
plan details, and provider errors.

The patched client opens a **session-wide** overlay. Local and remote workspaces
show the same machine tabs, and opening or closing Usage preserves workspace
focus. Each tab reads the account signed in on that machine. SSH credentials
and provider credentials stay on their original machine.

This is an independent customization for **Herdr 0.9.0**, distributed as Python
scripts and a version-pinned client patch. It is not an official Herdr feature.
The Python collector and terminal modal support macOS and Linux with Python 3.9+.
The client patch has been tested on macOS; other platforms need validation.

## Install the collector

Install the Claude and/or Codex CLI and sign in on each machine you want to read.
Then, from this repository:

```sh
python3 install.py
```

The installer copies scripts to `~/.local/share/herdr-usage/`, creates a default
`~/.config/herdr-usage/config.toml`, adds a Usage command to Herdr, and wraps
Claude's status line while preserving its previous output. Existing usage config
is preserved. Backups go to `~/.local/state/herdr-usage/backups/`.
Use `--no-reload` to install without contacting a running server or refreshing
account usage. Use `--home PATH` for an isolated installation.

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
running. Use Rust stable, Zig 0.15.2, and the platform's native build tools.

```sh
git clone https://github.com/herdrdev/herdr.git /path/to/herdr
git -C /path/to/herdr checkout b9ce96869e89937278d673d70ae4c135dd318469
python3 build-client.py /path/to/herdr --test
python3 install-client.py /path/to/herdr/target/release/herdr
```

Optional `[client]` settings select the checkout, Zig executable, Rust toolchain,
installation path, and macOS SDK. The SDK override is scoped to the build and
does not change system defaults. Build outputs and SDK paths are not published.

Detach and reattach the client after installing (`Ctrl+B`, then `q`, then run
`herdr`). A future Herdr update may replace the customization; the patch must be
reviewed against a new upstream version before rebuilding.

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

## Use and diagnose

Click **Usage**, or press `Ctrl+B`, then `u` (the installer chooses an alternate
shortcut if occupied). Use `Tab`/arrow keys, numbers, or mouse clicks to select a
machine; `r` refreshes; `Esc`/`q` closes. Quotas remain separate per account.

The stock client can run the terminal popup shortcut, but that fallback uses the
machine where the popup runs. Install the client patch for session-wide behavior.

```sh
python3 ~/.local/share/herdr-usage/usage_status.py --refresh --json
python3 ~/.local/share/herdr-usage/usage_modal.py --machines
python3 ~/.local/share/herdr-usage/usage_modal.py --text
```

Percentages mean **used**. Missing/expired windows are unavailable, not assumed
to be zero. Failed reads can use an account-matched Claude status-line cache;
stale values are marked. No token-to-quota estimates are used.

Codex reads use its app-server `account/read` and `account/rateLimits/read`.
Claude reads use its OAuth usage endpoint with an account-matched status-line
fallback. These provider interfaces may change. Expired credentials must be
refreshed through the relevant CLI. The collector never starts a conversation
or rewrites provider credentials.

## Development

```sh
python3 package.py
python3 -m unittest discover -v
python3 build-client.py /path/to/herdr --test
python3 smoke_herdr_popup.py --stock /path/to/stock/herdr --patched /path/to/patched/herdr
```

Python tests use temporary state and mocked providers. The optional terminal
smoke test creates and removes a disposable session. CI runs Python tests on
macOS and Linux; it does not sign into providers or contact saved SSH machines.

## Remove

Remove the `herdr-usage-status` and `herdr-usage-popup` managed blocks from Herdr's
config. Restore Claude's `statusLine` from
`~/.local/state/herdr-usage/previous-statusline.json`, then reload Herdr config.
Restore the previous client binary from the installation backup and reattach.
The installed scripts and usage config can then be removed.

## License

Apache-2.0. The client patch contains modifications to Herdr (Apache-2.0).
Bundled Tomli retains its MIT license. See [NOTICE](NOTICE).
