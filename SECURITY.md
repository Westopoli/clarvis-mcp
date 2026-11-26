# Security

## What clarvis-mcp can do

clarvis-mcp gives a remote AI client (a Claude chat with the connector turned on) the same hands you have at
the keyboard of your Claude Code tabs. It can:

- read the screen and the full conversation of every allowed tab;
- type prompts into Claude Code and press Enter, answer permission prompts, pick options in question menus,
  send slash commands such as `/clear` and `/compact`, and switch permission modes, including into bypass;
- open new tmux windows with a shell or with Claude Code (in any mode, bypass included) in allowed directories.

Claude Code runs commands, edits files and reaches the network. So in practice, whoever controls the connected
chat can run commands on your machine as the user that runs Claude Code. Besides the allow-list, the passphrase and the
OAuth tokens are what stand between the internet and that power.

## Bypass mode

A Claude Code tab in bypass-permissions mode runs every tool call without asking you. A prompt typed into such a
tab through clarvis-mcp goes straight to execution, with no approval step anywhere.

clarvis-mcp has an optional confirm step, off by default. With `bypass_tabs = true` under `[confirm]` in
`config.toml`, any acting tool aimed at a tab whose mode line reads bypass does nothing and returns a
six-digit code and a summary of the call; `confirm_action` with that code runs it once, within 120 seconds, and
only from the same chat. Know its limits:

- The code goes back to the same chat. It is a pause that makes the call visible to you in the conversation,
  not a second factor: a model that has been misled can confirm its own call.
- It covers tabs that are already in bypass mode. Switching a tab into bypass (`set_mode`), and opening a new
  session in bypass mode (`open_session`, `run_plan` with its first prompt), are not held.
- Answering a question menu is never held.

The safest setup keeps bypass tabs out of the allow-list altogether.

## Prompt injection

The connected model reads text that other people may have written: web pages, issues, files, command output,
your tabs' own conversations. Text crafted to look like instructions can steer it into calling clarvis-mcp
tools you did not ask for. clarvis-mcp cannot tell a request you made from one a model was tricked into. Treat
everything a connected chat might read as able to type into your terminals, and keep an eye on what it does.

## Protecting yourself

- **Run it as a dedicated user or on a dedicated machine** that holds only the projects you want reachable,
  with no other credentials lying around.
- **Keep the allow-list small.** `[allow]` starts empty and empty allows nothing. Add only the window names
  and directories you mean to expose. Remember that `dirs` also decides where new sessions may be opened.
- **Keep the sign-in limits.** `[limits]` locks out an address after `per_address` wrong passphrases, and the
  whole sign-in page after `global` wrong passphrases, for `lockout_seconds`. Lockouts survive restarts.
- **Keep tokens short.** `access_token_seconds` (default 900) and `refresh_token_days` (default 30) under
  `[limits]`; lower `refresh_token_days` to make a connector sign in again more often.
- **Keep the passphrase in a password manager.** `clarvis-mcp init` shows it once. It is stored in
  `~/.config/clarvis-mcp/passphrase` with mode 0600; do not copy it anywhere else.
- **Revoke when in doubt.** `clarvis-mcp revoke-all` signs out every connector at once. If the passphrase may
  have leaked, `clarvis-mcp passphrase --rotate` replaces it and revokes everything too.
- **Unlock deliberately.** `clarvis-mcp unlock` clears sign-in lockouts. A lockout you did not cause means
  someone is guessing: rotate the passphrase before you unlock.
- **Publish only the seven paths** the server needs: `/mcp`, `/.well-known`, `/register`, `/authorize`,
  `/token`, `/revoke` and `/consent`. Keep `host` on `127.0.0.1` and let the tunnel or proxy do the
  publishing.
- **Run `clarvis-mcp doctor`** after any change; it flags an empty allow-list, loose file permissions and a
  non-https `public_url`.

## The audit log

Every call that types, presses keys, opens a window or saves a handoff is appended to
`~/.local/state/clarvis-mcp/audit.jsonl`, refusals included: the tool, the
tab, the arguments, the result, the time and which chat made the call. The arguments are recorded in full, so
the log contains the text of everything sent through clarvis-mcp: every prompt, draft and slash command. Treat
it as being as sensitive as the conversations themselves. Read-only tools are not logged. The file grows without limit; rotate or trim it yourself.

## Reporting a vulnerability

Please report security problems privately through GitHub private vulnerability reporting: open the
repository's Security tab and choose "Report a vulnerability". Do not open a public issue for a security
problem. Include what you found, how to reproduce it, and what an attacker could do with it.
