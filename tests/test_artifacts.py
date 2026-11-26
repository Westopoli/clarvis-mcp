"""DESIGN Artifacts: list_artifacts(), read_artifact(id), register_artifact(url, title, source_path,
description) over the JSON registry CLARVIS_ARTIFACTS_FILE (default ~/.config/clarvis-mcp/artifacts.json).

Interfaces assumed (clarvis_mcp/artifacts.py; sync or async, tests accept both):
  register_artifact(url, title, source_path, description) -> dict with "id" (str)
  list_artifacts() -> list[dict] with id, url, title, source_path, updated, description
  read_artifact(id) -> dict with "description" and "text" (source file text, capped at 20000 chars)
ClarvisError on: unknown id, missing source file, symlinked source, source outside $HOME.
Policy: source_path must be a regular file under $HOME, no symlink anywhere (file or parent dir).
Registry file mode 0600; a fresh registry is empty.
"""
import os
import stat

import pytest

from open_fixtures import blob, call
from clarvis_mcp import artifacts as A
from clarvis_mcp.errors import ClarvisError



@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.setenv("CLARVIS_ARTIFACTS_FILE", str(tmp_path / "cfg" / "artifacts.json"))
    return h


@pytest.fixture
def src(home):
    p = home / "page.html"
    p.write_text("<h1>hello page</h1>")
    return p


async def test_register_list_read_round_trip(home, src):
    """DESIGN Artifacts: register, list and read round-trip; read returns description plus source text."""
    r = await call(A.register_artifact, "https://claude.ai/artifact/abc", "My page", str(src), "shows hello")
    aid = r["id"]
    rows = await call(A.list_artifacts)
    row = next(x for x in rows if x["id"] == aid)
    assert row["url"] == "https://claude.ai/artifact/abc" and row["title"] == "My page"
    assert row["source_path"] == str(src) and row["description"] == "shows hello" and row["updated"]
    out = await call(A.read_artifact, aid)
    assert out["description"] == "shows hello" and "<h1>hello page</h1>" in out["text"]


async def test_read_caps_source_at_20000(home):
    """DESIGN read_artifact: source file text is capped (20000 chars)."""
    big = home / "big.txt"
    big.write_text("A" * 30000)
    r = await call(A.register_artifact, "https://x/y", "big", str(big), "desc here")
    b = blob(await call(A.read_artifact, r["id"]))
    assert "A" * 20000 in b and "A" * 20001 not in b and "desc here" in b


async def test_unknown_id_refused(home):
    """DESIGN read_artifact: unknown id gives ClarvisError."""
    with pytest.raises(ClarvisError):
        await call(A.read_artifact, "no-such-id")


async def test_missing_source_refused_on_register_or_read(home, src):
    """DESIGN read_artifact: a source file that is missing gives ClarvisError (at register or at read)."""
    with pytest.raises(ClarvisError):
        r = await call(A.register_artifact, "https://x/y", "t", str(home / "ghost.txt"), "d")
        await call(A.read_artifact, r["id"])
    r = await call(A.register_artifact, "https://x/y", "t", str(src), "d")
    src.unlink()
    with pytest.raises(ClarvisError):
        await call(A.read_artifact, r["id"])


async def test_outside_home_refused(home, tmp_path):
    """DESIGN Artifacts policy: only files under $HOME."""
    out = tmp_path / "outside.txt"
    out.write_text("secret")
    with pytest.raises(ClarvisError):
        await call(A.register_artifact, "https://x/y", "t", str(out), "d")


async def test_dotdot_out_of_home_refused(home, tmp_path):
    """DESIGN Artifacts policy: `..` cannot climb out of $HOME."""
    (tmp_path / "outside2.txt").write_text("secret")
    with pytest.raises(ClarvisError):
        await call(A.register_artifact, "https://x/y", "t", str(home / ".." / "outside2.txt"), "d")


async def test_symlink_source_refused(home, tmp_path):
    """DESIGN Artifacts policy: no symlink escapes; a symlinked source is refused even into $HOME."""
    real = home / "real.txt"
    real.write_text("x")
    link = home / "link.txt"
    os.symlink(real, link)
    with pytest.raises(ClarvisError):
        await call(A.register_artifact, "https://x/y", "t", str(link), "d")
    out = tmp_path / "o.txt"
    out.write_text("secret")
    esc = home / "esc.txt"
    os.symlink(out, esc)
    with pytest.raises(ClarvisError):
        await call(A.register_artifact, "https://x/y", "t", str(esc), "d")


async def test_symlinked_parent_dir_refused(home, tmp_path):
    """DESIGN Artifacts policy: a symlinked directory component is an escape too."""
    outdir = tmp_path / "outdir"
    outdir.mkdir()
    (outdir / "f.txt").write_text("secret")
    os.symlink(outdir, home / "dirlink")
    with pytest.raises(ClarvisError):
        await call(A.register_artifact, "https://x/y", "t", str(home / "dirlink" / "f.txt"), "d")


async def test_source_swapped_for_symlink_refused_at_read(home, src, tmp_path):
    """DESIGN Artifacts policy: the check repeats at read time (file replaced by an escaping symlink)."""
    r = await call(A.register_artifact, "https://x/y", "t", str(src), "d")
    out = tmp_path / "o2.txt"
    out.write_text("TOPSECRET")
    src.unlink()
    os.symlink(out, src)
    with pytest.raises(ClarvisError) as e:
        await call(A.read_artifact, r["id"])
    assert "TOPSECRET" not in str(e.value)


async def test_directory_source_refused(home):
    """DESIGN Artifacts: source must be a file."""
    d = home / "adir"
    d.mkdir()
    with pytest.raises(ClarvisError):
        await call(A.register_artifact, "https://x/y", "t", str(d), "d")


async def test_registry_file_is_0600(home, src, tmp_path):
    """DESIGN Artifacts: registry file created with mode 0600."""
    await call(A.register_artifact, "https://x/y", "t", str(src), "d")
    f = tmp_path / "cfg" / "artifacts.json"
    assert stat.S_IMODE(f.stat().st_mode) == 0o600


async def test_fresh_registry_is_empty(home, tmp_path):
    """DESIGN Artifacts: a fresh registry lists nothing (no built-in entries) and creates no file."""
    assert await call(A.list_artifacts) == []
    assert not (tmp_path / "cfg" / "artifacts.json").exists()


async def test_registered_entries_listed(home, src):
    """DESIGN Artifacts: registered entries are listed."""
    await call(A.register_artifact, "https://x/y", "mine", str(src), "d")
    rows = await call(A.list_artifacts)
    assert [r["title"] for r in rows] == ["mine"]


async def test_registry_persists_across_calls(home, src):
    """DESIGN Artifacts: registry is a file, read at call time (a second call sees the first)."""
    r = await call(A.register_artifact, "https://x/y", "t", str(src), "d")
    assert r["id"] in [x["id"] for x in await call(A.list_artifacts)]
