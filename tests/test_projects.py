"""DESIGN Projects: no built-in list, no allow-list; aliases from projects.toml (CLARVIS_PROJECTS_FILE)
with per-project defaults; any existing absolute dir works; list_projects() returns them.

Interfaces assumed:
  clarvis_mcp/projects.py: resolve(project: str) -> dict-or-object with path (str|Path), alias (str|None),
      mode, model, effort, prompt (None when unset); raises ClarvisError. Sync or async (tests accept both).
  clarvis_mcp/tools_open.py: list_projects() -> list[dict] each with alias, path and the set defaults
      (mode/model/effort/prompt); sync or async.
"""
import pytest

from open_fixtures import call, get
from clarvis_mcp import projects as P
from clarvis_mcp import tools_open as T
from clarvis_mcp.errors import ClarvisError


@pytest.fixture
def pf(tmp_path, monkeypatch):
    f = tmp_path / "projects.toml"
    monkeypatch.setenv("CLARVIS_PROJECTS_FILE", str(f))
    d = tmp_path / "dir_a"
    d.mkdir()
    f.write_text(f'[projects.alpha]\npath = "{d}"\n\n[projects.full]\npath = "{d}"\n'
                 f'mode = "plan"\nmodel = "opus"\neffort = "high"\nprompt = "go"\n')
    return f, d


async def test_alias_resolves(pf):
    """DESIGN Projects: open_session/run_plan take an alias."""
    f, d = pf
    r = await call(P.resolve, "alpha")
    assert str(get(r, "path")) == str(d)


async def test_absolute_path_resolves_without_alias(pf, tmp_path):
    """DESIGN Projects: 'no allow-list: any existing directory works' (dir not in the toml)."""
    other = tmp_path / "not_listed"
    other.mkdir()
    r = await call(P.resolve, str(other))
    assert str(get(r, "path")) == str(other)


async def test_absolute_path_works_with_no_projects_file(tmp_path, monkeypatch):
    """DESIGN Projects: no built-in project list; a missing toml is not an obstacle for a path."""
    monkeypatch.setenv("CLARVIS_PROJECTS_FILE", str(tmp_path / "absent.toml"))
    r = await call(P.resolve, str(tmp_path))
    assert str(get(r, "path")) == str(tmp_path)


async def test_unknown_alias_refused(pf):
    """DESIGN Rules fail closed: unknown alias gives an error naming it."""
    with pytest.raises(ClarvisError, match="nosuch"):
        await call(P.resolve, "nosuch")


async def test_nonexistent_dir_refused(pf, tmp_path):
    """DESIGN Projects: 'any existing directory'; a missing one is refused."""
    with pytest.raises(ClarvisError):
        await call(P.resolve, str(tmp_path / "ghost"))


async def test_alias_to_missing_dir_refused(pf, tmp_path):
    """DESIGN Projects: an alias whose dir vanished is refused, not passed on."""
    f, _ = pf
    f.write_text(f'[projects.gone]\npath = "{tmp_path / "vanished"}"\n')
    with pytest.raises(ClarvisError):
        await call(P.resolve, "gone")


async def test_file_path_is_not_a_project(pf, tmp_path):
    """DESIGN Projects: a project is a directory; a file path is refused."""
    fl = tmp_path / "afile"
    fl.write_text("x")
    with pytest.raises(ClarvisError):
        await call(P.resolve, str(fl))


async def test_empty_project_refused(pf):
    """DESIGN Rules fail closed: empty project is an error, not a cwd guess."""
    with pytest.raises(ClarvisError):
        await call(P.resolve, "")


async def test_defaults_per_project(pf):
    """DESIGN Projects: per-project defaults (mode, model, effort, prompt)."""
    r = await call(P.resolve, "full")
    assert (get(r, "mode"), get(r, "model"), get(r, "effort"), get(r, "prompt")) == ("plan", "opus", "high", "go")
    a = await call(P.resolve, "alpha")
    assert get(a, "mode") is None and get(a, "model") is None and get(a, "effort") is None


async def test_toml_read_at_call_time(pf, tmp_path):
    """DESIGN Projects: 'Adding a project is one line in the file; no code change' (no restart)."""
    f, d = pf
    new = tmp_path / "added"
    new.mkdir()
    with pytest.raises(ClarvisError):
        await call(P.resolve, "added")
    f.write_text(f.read_text() + f'\n[projects.added]\npath = "{new}"\n')
    assert str(get(await call(P.resolve, "added"), "path")) == str(new)


async def test_list_projects_output(pf):
    """DESIGN list_projects(): returns the aliases with their defaults."""
    f, d = pf
    rows = await call(T.list_projects)
    by = {r["alias"]: r for r in rows}
    assert set(by) >= {"alpha", "full"}
    assert str(by["alpha"]["path"]) == str(d)
    assert (by["full"]["mode"], by["full"]["model"], by["full"]["effort"]) == ("plan", "opus", "high")
