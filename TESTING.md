# Testing

Tests are written before the code, by a different author than the implementer, and the
implementer never edits them. A test changes only in a commit with a `Test-defect:` trailer
naming why. Every test names the DESIGN.md rule it proves.

## Gate
`scripts/check.sh` runs the whole suite (`uv run pytest -q`). Tests that need tmux run against a
throwaway tmux server (`tmux -L clarvis-test-<pid>`); the suite never touches your real tmux session,
config, state or passphrase (an autouse fixture points the config and state directories at temp dirs).

## Harness
- `tests/fake_claude.py`: a fake Claude Code pane (input box, mode line, BTab cycling, wrapped drafts,
  slash menu, lag, permission prompts, question menus). Flags reproduce layouts seen in real captures.
- `tests/fixtures/`: captures the parsers must keep recognising, plain (`_plain.txt`) and styled (`.ansi`).
  - `pane_win*`: synthetic text laid out exactly like real Claude Code pane captures (box, rule lines,
    mode line, status rows, SGR styling); the words are invented.
  - `menu_*`: real captures of question menus in a scratch Claude Code session, with personal data
    removed.
- `tests/stub_claude.py`: records the argv of the `claude` command that `open_session` types.
- Real pty-attached tmux clients (`tests/conftest.py`): a wheel hammer that writes mouse-wheel events
  during a send, and a probe for stacked copy-mode prompts.
- `tests/test_r19_no_personal_data.py`: the tree and the built sdist and wheel carry no personal data.

## Proof pointers: one test per safety rule
| Rule (DESIGN.md) | Proof |
|---|---|
| Refuse a pane that is not Claude | `test_r2_act.py::test_every_acting_tool_refusal_kinds` (non-claude cases) |
| Refuse an unrecognised input-box layout | same test, unrecognised-layout cases |
| Refuse to type over a parked draft | `test_tools_act.py::test_send_prompt_refuses_parked_draft` |
| Key allow-list | `test_r2_act.py` allow-list tests, `test_tools_act.py::test_allowed_key_list` |
| No current-tab default, no broadcast | `test_r2_act.py` three-tab test, `test_tools_act.py::test_no_current_tab_default` |
| Every acting call is audited, refusals too | `test_r2_act.py::test_every_acting_tool_refusal_kinds` |
| Audit must be writable before any key is sent | `test_r2_act.py` unwritable-audit test |
| Mode change fails closed after 6 presses | `test_modes.py::test_unreachable_raises_and_stops_at_six` |
| `/exit` returns to a shell | `test_open_session.py::test_open_session_shell_window_then_claude_child` |
| No shell injection from names, dirs, model, effort | `test_open_session.py` metacharacter tests |
| Every tool requires an OAuth token | `test_server.py::test_no_or_bad_token_is_401` |
| Artifact sources must be under $HOME, no symlink escape | `test_artifacts.py` |
| Text survives a pane in copy-mode | `test_r13_delivery.py` (wheel hammer) |
| Allow-list, sign-in limits, token lifetimes, bypass confirm | `test_r18_security.py` |
| No personal data in the tree or packages | `test_r19_no_personal_data.py` |

## Mutation checks
A saboteur copies the repo, injects one deliberate bug at a time, and runs the suite. A bug that
leaves the suite green is a missing test.
- Round 1 (156 tests): 46 mutations, 15 survived; round 2 tests killed them.
- Round 2 (371 tests): 151 mutations, 50 survived; round 4 tests targeted them.
- Confirmation pass: 57 of those re-applied, 48 caught, 9 survived. Three were real gaps and are now
  covered by `test_r5_survivors.py`, each proved red under its mutant. The other six are equivalent
  or unobservable (a second guard already refuses the same input, or the mutated line has no
  observable effect): `_send` key check, `_check_slash` skill-arg newline, `choose_option` bool
  guard, `parse_input_box` empty-inner guard and placeholder-draft guard, `new_window` refetch by index.
- Rule: no new code lands without its tests; re-run the saboteur after any change to a safety path.

## Not yet verified against the real UI
- Permission prompt wording (no real capture yet).
- Mode strings other than bypass.
- A live voice run through Claude Talk.
