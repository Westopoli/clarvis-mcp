# clarvis-mcp design

MCP server that lets Claude Talk (a claude.ai custom connector) read and drive Claude Code tabs running in tmux
on the machine where the server runs.

## Shape
- Python 3.11+, `mcp>=1.2,<2` (FastMCP), streamable HTTP on `127.0.0.1:8766` (config.toml `host`/`port`) at
  path `/mcp`. A tunnel or reverse proxy (for example Tailscale Funnel or Cloudflare Tunnel) publishes it at the
  https `public_url`.
- OAuth: `clarvis_mcp/oauth.py`, passphrase consent. Every tool requires a valid token.
- Run as a service with restart on failure: `deploy/clarvis-mcp.service` (systemd user unit, Linux) or
  `deploy/com.clarvis-mcp.plist` (launchd LaunchAgent, macOS). Both run `clarvis-mcp serve`.
- Replies are short plain text or small JSON so Claude can speak them. Tools never narrate; Claude Talk does
  the talking.
- Every tool publishes a typed JSON schema (each parameter annotated), so the connector sends JSON integers,
  booleans and arrays rather than strings; the tools' own runtime validators stay strict.

## Files (one responsibility each)
| File | Job |
|---|---|
| `clarvis_mcp/tmux.py` | async tmux wrapper: list, capture (plain and styled), text delivery through buffers, named keys, new-window. argv lists only, no shell strings. Per-tab `asyncio.Lock`. Every call has a timeout (`CLARVIS_TMUX_TIMEOUT`, default 5 s; killed on expiry, then recovery). `pane_mode` |
| `clarvis_mcp/pane.py` | Claude Code pane parser: `parse_input_box` (recognised, draft, placeholder, mode_line) and cleaned scrollback lines |
| `clarvis_mcp/menu.py` | question-menu (AskUserQuestion) parser |
| `clarvis_mcp/identity.py` | is-this-pane-Claude (session registry, pane command, ps child scan) |
| `clarvis_mcp/modes.py` | mode names, aliases, Shift+Tab cycling with verify |
| `clarvis_mcp/sessions.py` | open session (shell window then `send-keys claude ...`), registry wait, startup sequence |
| `clarvis_mcp/plans.py` | read a tab's current plan file from its session JSONL |
| `clarvis_mcp/transcript.py` | read a tab's conversation from its session JSONL |
| `clarvis_mcp/handoff.py` | save and load chat handoff summaries |
| `clarvis_mcp/artifacts.py` | local artifact registry |
| `clarvis_mcp/projects.py` | read config.toml `[projects]` (or `$CLARVIS_PROJECTS_FILE`), resolve alias or path |
| `clarvis_mcp/allow.py` | the allow-list |
| `clarvis_mcp/config.py` | config and state directories, config.toml |
| `clarvis_mcp/audit.py` | append-only JSONL, `<state dir>/audit.jsonl` |
| `clarvis_mcp/tools_read.py`, `tools_act.py`, `tools_open.py` | the tools |
| `clarvis_mcp/server.py` | FastMCP wiring: tool definitions only, no logic |
| `clarvis_mcp/cli.py` | the `clarvis-mcp` command |
| `clarvis_mcp/oauth.py` | OAuth provider and consent page |

## Tools
A tab is a window index or name in the configured tmux session (default `main`). Every tool that acts requires
the tab argument; there is no "current tab".

Read
- `roster()` — windows: index, name, cwd, is_claude, mode, busy or idle, draft present, pane_mode, menu.
- `read_tab(tab, lines=40)` — cleaned scrollback; first line flags a pane that is in a tmux mode.
- `tab_status(tab)` — mode, model line if visible, idle or working, draft, pending permission prompt text,
  pane_mode, menu.
- `read_draft(tab)` — also pane_mode ('none' or the mode name). Reads never cancel a mode.
- `pending_permission(tab)` — the prompt and its options, verbatim.
- `read_plan(tab)` — latest plan file for that tab (plan-mode sessions), only under `<claude home>/plans`.
- `read_transcript(tab, offset=0, limit=50, include_tools=False, search=None, include_cleared=False)` — the
  tab's conversation, read-only (no audit line, no key, no file written). There is no path parameter: the file
  is found from the tab (session registry for the pane pid or a child pid, then `<claude home>/projects/*/
  <session id>.jsonl`, which must lie under `projects/`). User and assistant messages, numbered; thinking
  blocks, sidechain and meta records dropped. `limit` 1-200, paged. `search` returns matches with context.
  `include_cleared=True` follows `/clear` back through earlier sessions (cycle-safe, at most 20 hops), oldest
  first, with a boundary line between sessions; by default only the current session is read and the older ids
  are listed in `previous_sessions`.

Act (all refuse non-Claude panes, unrecognised box layout)
- `send_prompt(tab, text)` — draft check, type, verify, Enter. Refuses if a draft is parked; `clear_draft`
  first. A parked draft equal to `text` just gets Enter.
- `send_slash(tab, command, draft=True)` — `/model`, `/effort`, `/compact`, `/clear`, `/caveman:caveman`,
  installed skills (a `SKILL.md` under `<claude home>/skills/<name>/` or `<claude home>/commands/<name>.md`).
  Per-tab lock. See Draft package for `draft`.
- `set_manager_mode(tab, text, draft=True)` — the line `/manager-mode <text>` (text required: spec path or short
  instruction; single line, same limits as send_slash). Goes through the send_slash path, so all its checks
  apply. No refusal or warning on bypass tabs. `/manager-mode-hardcore` stays reachable through `send_slash`.
- `set_caveman_mode(tab, level="ultra", draft=True)` — the line `/caveman:caveman <level>`; level in lite, full,
  ultra, wenyan-lite, wenyan-full, wenyan-ultra, off. Switch only: it never sends a message; the message is a
  separate `send_prompt` call. Same checks as send_slash.
- `interrupt(tab)` — Escape (also cancels a question menu whole).
- `clear_draft(tab)` — C-u until empty (see Draft package).
- `write_draft(tab, text)` — types text into the input line and never presses Enter, so the user can review or
  edit it. Refuses over a real parked draft (clear_draft or replace_draft), over a pending permission prompt,
  non-Claude pane, unrecognised layout, newline or control characters. Verifies the box holds exactly the text.
- `replace_draft`, `append_draft`, `submit_draft` — see Draft package.
- `answer_permission(tab, allow|deny)` — Enter or Escape; option digits via `choose_option(tab, n)`.
- `choose_option`, `menu_next`, `menu_submit` — see Question menus.
- `set_mode(tab, auto|plan|accept-edits|bypass|default)` — BTab up to 6, re-read after each, error if not
  reached, reports where it ended.
- `confirm_action(code)` — see Security posture.
- Allowed keys: Enter, Escape, Up, Down, Left, Right, Tab, BTab, Space, C-c, C-u, digits 1-9. Nothing else is sent.

Open
- `list_projects()`
- `open_session(project, name, mode?, model?, effort?)` — shell window, then claude with `--session-id`.
  Returns tab index.
- `open_window(dir, name)` — plain shell.
- `run_plan(project, plan_path, mode?, model?, effort?, prompt?)` — open_session, startup sequence, then the
  prompt `Run the plan at <plan_path>` (default; the project's `prompt` or the `prompt` argument overrides,
  e.g. `/manager-mode <spec>`). Returns the new tab.

Handoffs
- `compact_chat(goal, decisions, open_items, tab_notes, bugs, recap)` — saves a markdown summary with the
  sections Goal and current state, Decisions, Open items and pending approvals, What each tab is doing, Known
  bugs, and a server-written Facts at save time block (the roster, the tool count and git revision, and this
  chat's last 30 acting calls from the audit). Validated before any
  file is written: strings only, no control characters except newline, each item at most 2000 characters and
  the whole at most 40000, never the passphrase, no token-like string of 32 or more characters. Files go to
  `$CLARVIS_SUMMARIES_DIR` (default `<state dir>/summaries`), dir 0700, files 0600, newest 20 kept. One audit
  line; over the wire its `source` is the MCP session id, never a caller-supplied value.
- `list_handoffs()` — newest first. `load_handoff(name="latest", offset=0, limit=8000)` — paged by characters;
  `name` must be a bare `.md` file name from the list.

## Artifacts
- `list_artifacts()`, `read_artifact(id)` from `<config dir>/artifacts.json` (or `$CLARVIS_ARTIFACTS_FILE`,
  mode 0600, read at call time): url, title, source path, updated, short description. `read_artifact` returns
  the stored description plus the source file text (capped at 20000 characters), so Claude Talk can say what
  the page shows.
- `register_artifact(url, title, source_path, description)` — called by a Claude Code hook or by hand after
  publishing. A fresh registry is empty.
- Policy: a source file must be a regular file under `$HOME`; `..` and symlinks (the file or any directory
  component) cannot escape; the check repeats at read time.

## Projects
No built-in project list: any existing directory works, subject to the allow-list (Security posture).
`[projects.<alias>]` tables in config.toml (see Release setup) hold optional aliases (`path`) plus per-project
defaults (mode, model, effort, prompt template). `list_projects()` returns them. `open_session` and `run_plan`
take either an alias or an absolute path. Adding a project is one table in the file; no code change.

## Rules
- Fail closed: non-Claude pane, unknown input-box layout, parked draft, or a mode that never reached its target
  all return an error that says why.
- A tab is addressed by index or name. Never send to a tab not named in the call. No broadcast.
- Bypass and `/clear` are plain calls (minimal safety by choice; Security posture adds an opt-in confirm); they
  are always audit-logged.
- Audit every acting call, refusals too: tool, tab, resolved args, result, time, source (MCP session id, or
  "local" for direct calls). The audit must be writable before any key is sent.
- Claude Code's chrome may change: parser fixtures live in `tests/fixtures/`, and an unparseable pane is
  refused, never guessed.

## Tests
See `TESTING.md`.
- Fake claude: a script that draws a Claude-style input box and mode line, cycles mode on BTab, echoes typed
  text, and reproduces menus and permission prompts. It runs in a throwaway tmux server, never the user's.
- Fixtures: pane and menu captures for the parsers.
- Protocol: MCP SDK client against the server over HTTP with a test token.

## Question menus (AskUserQuestion), UI findings on Claude Code 2.1.332
Fixtures: `tests/fixtures/menu_*` (plain `_plain.txt` and styled `.ansi`).
- Header row `←  ☐ Color  ☒ Fruits  ✔ Submit  →`: one tab per question (☐ unanswered, ☒ answered), plus
  Submit. Then the question text, then numbered options; each option has a description line under it (often
  repeating the label). `❯` marks the cursor row.
- The menu replaces the input box: `parse_input_box` reports "not recognised" while it is up, so menu detection
  runs before it.
- Auto-added entries: `N. Type something.` (free text) then, below a rule line, `N+1. Chat about this`.
- Keys: Up/Down move the cursor; Enter selects (single); Tab moves to the next question tab; Esc cancels the
  whole menu.
- Multi-select: options show `[ ]`/`[✔]`. Space toggles the option under the cursor; a digit toggles that
  option without moving the cursor. `N. [ ] Type something`: moving the cursor onto it and typing replaces its
  label with the typed text (and checks it); the digit only toggles the checkbox, it does not focus text entry.
- Multi-select has an unnumbered `Submit` row under the last option. Cursor on it + Enter opens a Review
  screen: `Review your answers`, the answers listed (`⚠ Some questions are unanswered` when applicable), then
  `1. Submit answers` / `2. Cancel`. Digit `2` cancels back to the normal prompt.
- Single-question menus: a one-question single-select menu has a bare header (` ☐ Color`: no arrows, no Submit
  tab), may prefix its question line with `│ `, and ends the moment an option is chosen (no Review screen). A
  one-question multi-select still has the tab bar, the Submit row and the Review screen. A lone checkbox row
  such as a todo list is not a menu.
- Tools: `choose_option(tab, n=None, label=None, text=None)` acts on the current question: single-select
  selects; multi-select toggles; `label` matches option text (case-insensitive, unique); `text` selects the
  free-text entry and types it (chunked, verified); validates against the options actually shown; refuses if the
  menu changed since read. On a single-question menu the result carries `finished: true`. `menu_next(tab,
  direction="next")` moves between question tabs (refused on a single-question menu).
  `menu_submit(tab, confirm=False)` moves to the Submit row and presses Enter to reach the Review screen;
  `confirm=True` also picks `1. Submit answers` (refused on a single-select single-question menu: choose_option
  submits). Cancel is `interrupt`. `tab_status`, `roster`, `pending_permission` report `menu` with question,
  step (question|review), multi_select, single_question, options [{n,label,description,checked,cursor,kind:
  option|free_text|chat|submit}]. Audit records the chosen label.
- Safety net: a screen showing the menu footer (`Enter to select` and `Esc to cancel`) that the parser cannot
  read is reported as `menu: {"unparsed": true, "footer": <row>}`, and every acting tool except `interrupt`
  refuses with "a question menu is up".

## Text delivery that ignores pane mode
Evidence: a drill on a throwaway tmux server and a spike on real Claude Code 2.1.332. Typed `send-keys -l` into
a pane in copy-mode (for example one left there by a mouse-wheel scroll) runs the text as copy-mode commands:
f/F/t/T each open a `command-prompt` that stacks on the user's attached terminal (one Escape each; dozens in
practice), the call blocks, and `-X cancel` clears only the active prompt. A separate "check mode, then send"
guard loses text and blocks when the mouse wheel fires between the two calls.
- **Text** goes through tmux buffers, never `send-keys -l`: `tmux load-buffer -b <unique> -` (text on stdin,
  never as an argument: `a;` breaks as an argument) then `tmux paste-buffer -r -d -b <unique> -t <pane_id>`; no
  `-p`. Chunks of at most 200 characters with a short gap (~30 ms); a single paste over roughly 500-800
  characters makes Claude Code collapse it into `[Pasted text #N]`, 200-character chunks never do. Verified on
  real Claude Code: delivers while the pane is in copy-mode, mode unchanged, no prompts, text intact.
- **A pasted CR does NOT submit** in Claude Code. Enter, Escape, arrows, digits and every other named key stay
  `send-keys`, but always as ONE tmux invocation that cancels copy-mode itself: `tmux if-shell -F -t <pane_id>
  '#{pane_in_mode}' 'send-keys -t <pane_id> -X cancel' \; send-keys -t <pane_id> <key>`. Verified on real
  Claude Code from copy-mode: submitted and left the mode. Never a separate check then send.
- Text delivery needs no guard. A result reports `cancelled_mode` when the key guard cancelled a mode (read
  once before the call, best effort: it cannot be read atomically with the key).
- **Timeout recovery:** a tmux call that exceeds its timeout is killed (this drops queued prompts but not the
  active one). If the pane is in a mode, run `send-keys -t <pane> -X cancel` and, for each attached client
  (`list-clients -F '#{client_name}'`), `send-keys -K -c <client> C-g` once; C-g only when the pane was in a
  mode (otherwise it would reach the app). Everything is bounded; the error reports what was done.
- Long text needs no placeholder workaround: chunking is the delivery layer, so `write_draft`, `send_prompt`,
  `send_slash`, menu free text and `run_plan` prompts all benefit; the verification (`_wait_draft`) stays.
- Regression test: a wheel hammer (real client pty writing mouse-wheel events) during a multi-chunk send must
  deliver the text exactly with zero blocked calls and zero stacked prompts.

## Draft package
- **Draft-only defaults.** `send_slash`, `set_manager_mode` and `set_caveman_mode` take `draft: bool = True`:
  the line is written to the input box (same path and checks as `write_draft`, nothing submitted) and the result
  is `{"drafted": "<line>", "submitted": false}`. `draft=False` types and presses Enter; result `{"sent": ...}`.
  Internal callers (`run_plan` startup sequence, `tools_open`) pass `draft=False`. `send_prompt` always
  submits. To submit a drafted line: `submit_draft`.
- **`replace_draft(tab, text)`**: clears the box (clear loop below), types `text`, verifies; never submits. The
  explicit overwrite; `write_draft` still refuses over a real draft.
- **`append_draft(tab, text)`**: types `text` after the existing real draft (a single space is inserted if the
  draft does not end with whitespace and text does not start with one), verifies the whole box equals
  old+joiner+text; refuses if there is no real draft (use `write_draft`). Never submits.
- **`submit_draft(tab, expected_text)`**: `expected_text` is REQUIRED: the exact text the user reviewed.
  Presses Enter only if the box holds a real draft equal to it (whitespace-insensitive); otherwise refuses and
  returns what the box holds. Refuses on a placeholder, empty box, a `[Pasted text #N]` box, a menu, a pane not
  Claude. Returns `{"submitted": <text>}`. The only tool that submits an existing draft (`send_prompt` with the
  same text also works).
- **`clear_draft`**: presses C-u in batches until the box is empty; bound 200 presses total, check after every
  5; raises if still not empty (long wrapped drafts need more than 10).
- Edits and writes never submit; all audited; tab required; refusals audited; same Claude-pane, layout,
  permission-prompt and menu refusals as `write_draft`.

## Release setup: config file and commands
- **Directories.** Config dir `$CLARVIS_CONFIG_DIR` (default `$XDG_CONFIG_HOME/clarvis-mcp`, else
  `~/.config/clarvis-mcp`), mode 0700. State dir `$CLARVIS_STATE_DIR` (default `$XDG_STATE_HOME/clarvis-mcp`,
  else `~/.local/state/clarvis-mcp`), mode 0700. Finer env overrides (`CLARVIS_AUDIT_PATH`,
  `CLARVIS_PROJECTS_FILE`, `CLARVIS_SUMMARIES_DIR`, `CLARVIS_ARTIFACTS_FILE`, `CLARVIS_PASSPHRASE_FILE`, ...)
  win over the directories.
- **Config file** `<config dir>/config.toml`, read at call time: `public_url` (https URL the connector uses,
  without `/mcp`), `host` (default 127.0.0.1), `port` (default 8766), `tmux_session` (default "main"),
  `[projects.<alias>]` tables (path, mode, model, effort, prompt; a separate projects.toml still works through
  `CLARVIS_PROJECTS_FILE`), and the `[allow]`, `[limits]`, `[confirm]` sections (Security posture). Unknown
  keys and wrong types are refused with a message naming the key (typo protection). Env vars
  (`CLARVIS_PUBLIC_URL`, `CLARVIS_HOST`, `CLARVIS_PORT`, `CLARVIS_TMUX_SESSION`) beat the file.
- **Secrets.** Passphrase file `<config dir>/passphrase` (0600). OAuth clients and tokens in
  `<state dir>/oauth.json` (0600, written atomically). Nothing is read at import time: the passphrase is read
  when the consent form is posted; a missing passphrase makes `serve` refuse to start and the consent page
  answer 503 with "server not initialised".
- **Commands** (`clarvis-mcp <command>`):
  - `init [--public-url URL] [--force]`: creates both dirs (0700), writes a commented `config.toml` template
    (example values only) unless one exists (`--force` rewrites the template but NEVER the passphrase),
    generates the passphrase only if absent (`secrets.token_urlsafe(18)`, 0600) and prints it once with a note
    to store it in a password manager. Idempotent.
  - `serve [--insecure-local]`: runs the server with the config; refuses with a clear message when not
    initialised, when `public_url` is missing or not https (unless `--insecure-local` with a loopback host, for
    testing), when `CLARVIS_ALLOW_ALL` is set without `--insecure-local`, or when the port is taken.
  - `doctor [--offline]`: PASS/WARN/FAIL lines for tmux installed and version (>= 3.2), the configured tmux
    session existing, Claude panes found, config valid, passphrase present with 0600, dirs 0700, public_url
    https, port free or our own server answering, the allow-list not empty, and (unless `--offline`) the public
    URL's `/.well-known/oauth-authorization-server` reachable. Exit code 0 only when no FAIL.
  - `passphrase --rotate`: writes a new passphrase (0600), prints it once, and revokes every OAuth client and
    token (rotation is the compromise response).
  - `revoke-all`: clears every OAuth client and token, prints how many were removed.
  - `unlock`: clears the sign-in limiter (Security posture), prints what it cleared.
  - `--version`.
- **Migration from a tether install:** `init --import-tether` copies `passphrase` and `state.json` (as
  oauth.json) from `$CLARVIS_TETHER_DIR` (default `~/.config/tether`) if present and not already in place, so a
  switch-over keeps the connector signed in. Does nothing when the files are absent.
- **Service templates** in `deploy/`: a systemd user unit and a launchd LaunchAgent, each running
  `clarvis-mcp serve` with no settings of its own (config.toml holds them), restarting on failure; install
  steps are in the comments at the top of each file.
- Tests never read the real config: an autouse fixture points `CLARVIS_CONFIG_DIR` and `CLARVIS_STATE_DIR` at
  temp dirs with a test passphrase.

## Security posture
- **Allow-list, refuse until configured.** `[allow]` in config.toml: `tabs` (list of tmux window names, exact
  or shell-style globs such as `"api-*"`; never bare indexes, which shift: an index entry is a config error)
  and `dirs` (list of directories; `~` expanded). A tab is allowed if its window name matches a `tabs` entry OR
  its pane cwd is inside an allowed dir. Empty or missing `[allow]` allows nothing: every tab tool (read and
  act) refuses with `tab N (name) is not allowed; add its name or directory to [allow] in config.toml`, and
  `roster` lists only allowed tabs plus a count of hidden ones. `open_session`, `open_window` and `run_plan`
  require the project dir (and plan file) inside an allowed dir. `doctor` WARNs when the allow-list is empty.
  Env `CLARVIS_ALLOW_ALL=1` exists only for tests and is refused by `serve` unless `--insecure-local`.
- **Sign-in limits, persistent.** `[limits]`: `per_address` (default 5), `global` (default 20),
  `window_seconds` (default 900), `lockout_seconds` (default 900). Per address: `per_address` wrong passphrases
  within the window lock that address out. Global: `global` wrong passphrases from any mix of addresses within
  the window lock the consent form for everyone for `lockout_seconds` (429 + Retry-After; the passphrase is not
  checked). Limiter state is stored in `<state dir>/limiter.json` (0600, atomic writes, wall-clock epoch
  seconds) and survives restarts; expired entries are dropped on load. `revoke-all` does not reset the limiter;
  `clarvis-mcp unlock` does.
- **Shorter tokens.** `[limits]` `access_token_seconds` (default 900) and `refresh_token_days` (default 30);
  expired refresh tokens are refused and swept on save.
- **Bypass confirm (built, off by default).** `[confirm]` `bypass_tabs` (default false). When true, any acting
  tool aimed at a tab whose permission mode is bypass does not act: it returns `{"needs_confirmation": true,
  "code": "<6 digits>", "summary": "<tool> on tab N: <short args>"}` and stores the pending call (tool name and
  arguments) for 120 s. `confirm_action(code)` runs that exact pending call once, only from the same MCP
  session (source) that created it; wrong, expired, reused or other-session codes are refused. Read tools never
  need confirmation. Audit lines record the pending code (not as a secret) and the confirmation.
- Unknown keys inside these sections are refused like the rest of the config.

## Release docs
- `README.md` (security warning before install; install, quick start, connecting from Claude, tunnel recipes for Tailscale Funnel and Cloudflare Tunnel, every config key, every command, every tool, supported versions, troubleshooting, license), `SECURITY.md` (what the server can do, bypass-mode risk, prompt injection, protective settings, audit log contents, reporting through GitHub private vulnerability reporting), `LICENSE` (MIT), and project metadata in `pyproject.toml`. `tests/test_r20_docs.py` keeps them in step with the code: a new config key, command or tool without documentation fails it.
