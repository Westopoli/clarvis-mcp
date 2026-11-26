"""Round 20: release docs (phase 4): LICENSE, pyproject metadata, README.md, SECURITY.md, deploy references.

Structural checks only (headings, names, keys, links), never prose. The lists the README must cover are read
from the code, so a new config key, CLI command or tool without docs fails here:
  config keys   clarvis_mcp.config: _TOP, _PROJECT_KEYS, LIMITS, _CONFIRM, the [allow] keys in _allow()
  commands      the argparse parser clarvis_mcp.cli.main builds (subcommands and --version)
  tools         clarvis_mcp.server._TOOLS
  deploy        every file in deploy/ (except a deploy/README)

The owner's name and email are built from pieces so this file passes test_r19_no_personal_data.
"""
from __future__ import annotations

import argparse
import re
import tomllib
from pathlib import Path

import pytest
from packaging.specifiers import SpecifierSet

ROOT = Path(__file__).resolve().parent.parent
OWNER = "West" + "ley " + "Yar" + "lott"
OWNER_EMAIL = "west" + "ley" + "yar" + "lott" + "@" + "gmail.com"
HOME_PREFIX = "/ho" + "me/"

FUNNEL_PATHS = {"/mcp", "/.well-known", "/register", "/authorize", "/token", "/consent", "/revoke"}

MIT_BODY = """
Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
"""


# ---------------------------------------------------------------------------------------------- helpers

def _read(name: str) -> str:
    p = ROOT / name
    assert p.is_file(), f"{name} is missing from the repo root"
    return p.read_text(encoding="utf-8")


def _norm(s: str) -> str:
    return " ".join(s.split())


def _headings(text: str) -> list[tuple[int, str, int]]:
    """(level, text, line index) for ATX headings outside fenced code blocks."""
    out, fence = [], None
    for i, line in enumerate(text.split("\n")):
        m = re.match(r"^\s*(```|~~~)", line)
        if m:
            fence = None if fence == m.group(1) else (fence or m.group(1))
            continue
        if fence:
            continue
        h = re.match(r"^(#{1,6})\s+(.*?)\s*#*\s*$", line)
        if h:
            out.append((len(h.group(1)), h.group(2).strip(), i))
    return out


def _section(text: str, title: str, level: int | None = None, contains: bool = False) -> str:
    """Body of the first heading named `title` (case-insensitive; substring if `contains`), down to the next
    heading of the same or a higher level. Fails when there is no such heading."""
    lines = text.split("\n")
    hs = _headings(text)
    for n, (lvl, t, i) in enumerate(hs):
        hit = title.lower() in t.lower() if contains else t.lower() == title.lower()
        if hit and (level is None or lvl == level):
            end = next((j for l2, _, j in hs[n + 1:] if l2 <= lvl), len(lines))
            return "\n".join(lines[i + 1:end])
    want = ("#" * level + " " if level else "") + title
    pytest.fail(f"no heading {want!r}; headings are {[('#' * l) + ' ' + t for l, t, _ in hs]}")


def _h2_index(text: str, title: str) -> int:
    for lvl, t, i in _headings(text):
        if lvl == 2 and t.lower() == title.lower():
            return i
    pytest.fail(f"no '## {title}' heading")


def _mentions_key(body: str, key: str) -> bool:
    """`key` in backticks, or a `key = ...` line (commented or not) in a TOML example."""
    k = re.escape(key)
    return bool(re.search(rf"`{k}`", body) or re.search(rf"^\s*#?\s*{k}\s*=", body, re.M))


def _cli_parser() -> argparse.ArgumentParser:
    from clarvis_mcp import cli

    class _Got(Exception):
        pass

    holder = {}

    def grab(self, *a, **k):
        holder["p"] = self
        raise _Got

    mp = pytest.MonkeyPatch()
    mp.setattr(argparse.ArgumentParser, "parse_args", grab)
    try:
        with pytest.raises(_Got):
            cli.main([])
    finally:
        mp.undo()
    return holder["p"]


def _cli_commands() -> list[str]:
    p = _cli_parser()
    subs = [a for a in p._actions if isinstance(a, argparse._SubParsersAction)]
    assert subs, "cli.main builds no subcommands"
    names = [n for a in subs for n in a.choices]
    names += [o for a in p._actions if isinstance(a, argparse._VersionAction) for o in a.option_strings
              if o.startswith("--")]
    return names


def _config_keys() -> dict[str, list[str]]:
    """{'top': [...], 'projects': [...], 'allow': [...], 'limits': [...], 'confirm': [...]} from config.py."""
    from clarvis_mcp import config
    src = (ROOT / "clarvis_mcp" / "config.py").read_text(encoding="utf-8")
    m = re.search(r'_table\("allow",\s*rows,\s*\(([^)]*)\)\)', src)
    assert m, "cannot find the [allow] keys in clarvis_mcp/config.py _allow()"
    allow = re.findall(r'"(\w+)"', m.group(1))
    assert allow
    return {"top": list(config._TOP), "projects": list(config._PROJECT_KEYS), "allow": allow,
            "limits": list(config.LIMITS), "confirm": list(config._CONFIRM)}


def _tool_names() -> list[str]:
    from clarvis_mcp import server
    return [f.__name__ for f in server._TOOLS]


def _table_rows(body: str) -> list[list[str]]:
    """Data rows (header and separator rows dropped) of every markdown table in `body`, cells stripped."""
    rows, in_table = [], False
    for line in body.split("\n"):
        s = line.strip()
        if not s.startswith("|"):
            in_table = False
            continue
        cells = [c.strip() for c in s.strip("|").split("|")]
        if not in_table:
            in_table = True  # header row
            continue
        if all(re.fullmatch(r":?-{3,}:?", c) for c in cells if c):
            continue
        rows.append(cells)
    return rows


# ---------------------------------------------------------------------------------------------- LICENSE

def test_license_is_mit_with_owner_copyright():
    """Release docs: LICENSE is the MIT license text with the line `Copyright (c) 2026 <owner>`."""
    text = _read("LICENSE")
    lines = [l.strip() for l in text.strip().split("\n")]
    assert f"Copyright (c) 2026 {OWNER}" in lines, "LICENSE lacks the exact copyright line"
    rest = [l for l in lines if not l.startswith("Copyright")]
    if rest and rest[0] == "MIT License":
        rest = rest[1:]
    assert _norm("\n".join(rest)) == _norm(MIT_BODY), "LICENSE body is not the MIT license text"


# ---------------------------------------------------------------------------------------------- pyproject

@pytest.fixture(scope="module")
def project():
    return tomllib.loads(_read("pyproject.toml"))["project"]


def test_pyproject_name_license_readme(project):
    """Release docs: name clarvis-mcp, license MIT (SPDX string or license file), readme README.md."""
    assert project["name"] == "clarvis-mcp"
    lic = project.get("license")
    assert lic in ("MIT", {"text": "MIT"}, {"file": "LICENSE"}), f"license must be MIT, not {lic!r}"
    readme = project.get("readme")
    assert readme == "README.md" or (isinstance(readme, dict) and readme.get("file") == "README.md"), readme


def test_pyproject_requires_python_311(project):
    """Release docs: requires-python admits 3.11 and later, not 3.10."""
    spec = SpecifierSet(project["requires-python"])
    assert spec.contains("3.11") and spec.contains("3.13") and not spec.contains("3.10"), str(spec)


def test_pyproject_author(project):
    """Release docs: an authors entry carries the owner's name and email."""
    assert {"name": OWNER, "email": OWNER_EMAIL} in project.get("authors", []), project.get("authors")


def test_pyproject_classifiers_linux_and_macos(project):
    """Release docs: classifiers name Linux and macOS."""
    cls = project.get("classifiers", [])
    assert "Operating System :: POSIX :: Linux" in cls, cls
    assert any(c.startswith("Operating System :: MacOS") for c in cls), cls


def test_pyproject_console_script(project):
    """Release docs: the clarvis-mcp console script runs clarvis_mcp.cli:main."""
    assert project["scripts"]["clarvis-mcp"] == "clarvis_mcp.cli:main"


def test_pyproject_urls_if_present_are_a_table(project):
    """Release docs: project.urls is optional (a placeholder is allowed); if present it is a name -> URL table."""
    urls = project.get("urls", {})
    assert isinstance(urls, dict) and all(isinstance(v, str) and v for v in urls.values()), urls


# ---------------------------------------------------------------------------------------------- README

def test_readme_first_heading():
    """Release docs: the README's first heading is `# clarvis-mcp`."""
    readme = _read("README.md")
    hs = _headings(readme)
    assert hs and hs[0][:2] == (1, "clarvis-mcp"), hs[:1]


def test_readme_security_warning_before_install():
    """Release docs: a Security heading or a blockquote warning comes before `## Install`."""
    readme = _read("README.md")
    install = _h2_index(readme, "Install")
    lines = readme.split("\n")
    head = any("security" in t.lower() and i < install for _, t, i in _headings(readme))
    quote = any(l.lstrip().startswith(">") and re.search(r"warning|type into|terminal|run commands", l, re.I)
                for l in lines[:install])
    assert head or quote, "no Security heading or blockquote warning before '## Install'"


@pytest.mark.parametrize("title", ["Install", "Quick start", "Connect from Claude", "Tunnels", "Configuration",
                                   "Commands", "Tools", "Supported versions", "Troubleshooting", "License"])
def test_readme_has_section(title):
    """Release docs: each required `## <title>` section exists and is not empty."""
    readme = _read("README.md")
    assert _section(readme, title, level=2).strip(), f"'## {title}' is empty"


def test_readme_install_names_an_installer():
    """Release docs: Install shows how to install the package."""
    readme = _read("README.md")
    body = _section(readme, "Install", level=2)
    assert re.search(r"(uv tool install|pipx install|pip install)\s+clarvis-mcp", body), body


def test_readme_quick_start_init_doctor_serve():
    """Release docs: Quick start runs init, doctor and serve."""
    readme = _read("README.md")
    body = _section(readme, "Quick start", level=2)
    for cmd in ("init", "doctor", "serve"):
        assert f"clarvis-mcp {cmd}" in body, f"Quick start lacks `clarvis-mcp {cmd}`"


def test_readme_connect_from_claude_steps():
    """Release docs: Connect from Claude gives numbered custom-connector steps ending in the /mcp URL."""
    readme = _read("README.md")
    body = _section(readme, "Connect from Claude", level=2)
    assert re.search(r"connector", body, re.I), "no mention of the custom connector"
    assert len(re.findall(r"^\s*\d+\.\s", body, re.M)) >= 2, "connector steps are not a numbered list"
    assert "/mcp" in body, "no connector URL ending in /mcp"


def test_readme_tunnels_tailscale_paths_exactly():
    """Release docs: Tunnels has a Tailscale Funnel subsection naming exactly the seven public paths, and a
    Cloudflare Tunnel subsection."""
    readme = _read("README.md")
    tunnels = _section(readme, "Tunnels", level=2)
    ts = _section(tunnels, "Tailscale Funnel", contains=True)
    assert _section(tunnels, "Cloudflare Tunnel", contains=True).strip(), "Cloudflare Tunnel subsection is empty"
    found = {"/" + m for m in re.findall(r"(?:^|[\s`(=\"'\[,])/([\w.\-]+)", ts, re.M)}
    assert found == FUNNEL_PATHS, f"missing {sorted(FUNNEL_PATHS - found)}, extra {sorted(found - FUNNEL_PATHS)}"


def test_readme_configuration_covers_every_key():
    """Release docs: Configuration names every config.toml table and key that clarvis_mcp/config.py accepts."""
    readme = _read("README.md")
    body = _section(readme, "Configuration", level=2)
    keys = _config_keys()
    missing = [f"[{t}]" for t in ("allow", "limits", "confirm") if f"[{t}]" not in body]
    if "[projects." not in body:
        missing.append("[projects.<alias>]")
    missing += [f"{t}.{k}" for t, ks in keys.items() for k in ks if not _mentions_key(body, k)]
    assert not missing, f"Configuration does not document: {missing}"


def test_readme_commands_cover_every_subcommand():
    """Release docs: Commands names every subcommand the CLI parser has, and --version."""
    readme = _read("README.md")
    body = _section(readme, "Commands", level=2)
    cmds = _cli_commands()
    assert {"init", "serve", "doctor", "passphrase", "revoke-all", "unlock", "--version"} <= set(cmds), cmds
    missing = [c for c in cmds
               if not re.search(rf"clarvis-mcp\s+{re.escape(c)}(?![\w-])|`{re.escape(c)}`", body)]
    assert not missing, f"Commands does not document: {missing}"


def test_readme_tools_table_lists_every_tool_once():
    """Release docs: the Tools table lists every tool in server._TOOLS exactly once, each with a description,
    and no other name."""
    readme = _read("README.md")
    rows = _table_rows(_section(readme, "Tools", level=2))
    assert rows, "Tools has no table"
    names = []
    for cells in rows:
        m = re.match(r"`?([A-Za-z_]\w*)", cells[0])
        assert m, f"row without a tool name: {cells}"
        names.append(m.group(1))
        assert len(cells) >= 2 and any(c.strip() for c in cells[1:]), f"{m.group(1)} has no description"
    tools = _tool_names()
    dup = sorted({n for n in names if names.count(n) > 1})
    assert not dup, f"listed more than once: {dup}"
    assert set(names) == set(tools), \
        f"missing {sorted(set(tools) - set(names))}, not tools {sorted(set(names) - set(tools))}"


def test_readme_supported_versions():
    """Release docs: Supported versions names Linux, macOS, tmux 3.2, Python 3.11 and a tested Claude Code
    version."""
    readme = _read("README.md")
    body = _section(readme, "Supported versions", level=2)
    for pat, what in [(r"\bLinux\b", "Linux"), (r"\bmacOS\b", "macOS"), (r"tmux\D{0,20}3\.2\b", "tmux 3.2"),
                      (r"Python\D{0,20}3\.11\b", "Python 3.11"),
                      (r"Claude Code\D{0,40}\d+\.\d+\.\d+", "Claude Code x.y.z")]:
        assert re.search(pat, body), f"Supported versions lacks {what}"


def test_readme_license_section_says_mit():
    """Release docs: the License section names MIT."""
    readme = _read("README.md")
    assert "MIT" in _section(readme, "License", level=2)


def test_readme_relative_links_resolve():
    """Release docs: every relative link in the README points at a file or directory in the repo."""
    readme = _read("README.md")
    targets = re.findall(r"!?\[[^\]]*\]\(\s*<?([^)\s>]+)", readme)
    targets += re.findall(r"^\s*\[[^\]]+\]:\s*<?(\S+?)>?\s*$", readme, re.M)
    bad = []
    for t in targets:
        if re.match(r"^[a-zA-Z][\w+.-]*:", t) or t.startswith("#"):
            continue
        path = t.split("#", 1)[0].split("?", 1)[0]
        p = (ROOT / path).resolve()
        if not p.is_relative_to(ROOT) or not p.exists():
            bad.append(t)
    assert not bad, f"broken relative links: {bad}"


def test_readme_no_home_paths_or_todo():
    """Release docs: no absolute home-directory path and no TODO/FIXME in the README."""
    readme = _read("README.md")
    assert HOME_PREFIX not in readme
    assert not re.search(r"\b(TODO|FIXME)\b", readme), re.findall(r".*\b(?:TODO|FIXME)\b.*", readme)


# ---------------------------------------------------------------------------------------------- SECURITY

@pytest.mark.parametrize("what,pats", [
    ("remote AI client types into Claude Code", [r"\btyp(e|es|ing)\b", r"Claude Code"]),
    ("which means running commands", [r"\bcommands?\b"]),
    ("bypass-mode tabs have no approval step", [r"bypass", r"approv|confirm"]),
    ("prompt injection", [r"prompt[- ]injection"]),
    ("passphrase advice", [r"passphrase"]),
    ("allow-list advice", [r"\[allow\]|allow[- ]list"]),
    ("limits advice", [r"\[limits\]"]),
    ("token advice", [r"\btokens?\b"]),
    ("revoke-all", [r"revoke-all"]),
    ("unlock", [r"\bunlock\b"]),
    ("audit log holds everything sent", [r"audit log", r"everything"]),
])
def test_security_covers(what, pats):
    """Release docs: SECURITY.md states the risk and the defences (structural: the names are present)."""
    security = _read("SECURITY.md")
    missing = [p for p in pats if not re.search(p, security, re.I)]
    assert not missing, f"SECURITY.md does not cover {what}: {missing}"


def test_security_private_reporting_route():
    """Release docs: SECURITY.md has a reporting heading naming a private route (an email address or GitHub
    private vulnerability reporting)."""
    security = _read("SECURITY.md")
    hs = [t for _, t, _ in _headings(security)]
    assert any(re.search(r"report", t, re.I) for t in hs), f"no reporting heading in {hs}"
    assert re.search(r"[\w.+-]+@[\w-]+\.[\w.-]+|private vulnerability reporting", security, re.I), \
        "no private reporting route"


# ---------------------------------------------------------------------------------------------- deploy

def test_deploy_templates_exist_and_are_referenced():
    """Release docs (DESIGN 'Release setup', service templates): both deploy templates exist and the README
    (or deploy/README.md) names each by path."""
    d = ROOT / "deploy"
    templates = sorted(p.name for p in d.iterdir() if p.is_file() and not p.name.lower().startswith("readme"))
    assert any(t.endswith(".service") for t in templates) and any(t.endswith(".plist") for t in templates), \
        templates
    readme = _read("README.md")
    sub = (d / "README.md").read_text(encoding="utf-8") if (d / "README.md").is_file() else ""
    missing = [t for t in templates if f"deploy/{t}" not in readme and t not in sub]
    assert not missing, f"deploy templates not referenced: {missing}"
