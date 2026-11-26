"""Release rule: the published tree and its built packages carry no personal data of the owner.

The owner's name and email may appear only in LICENSE and in the `authors` entry of pyproject.toml (and in
the metadata headers a build derives from them: PKG-INFO / METADATA, header block only). Everything else
fails: the unix user name, the tailnet host, private machine and project names, session links, absolute
home-directory paths. Fixtures additionally carry no dollar cost in a status row and no `user@host:` row
with a real-looking user.

Every denylisted word is built from pieces below, so this file passes its own scan.
"""
import re
import subprocess
import tarfile
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

_NAME = ("West" + "ley " + "Yar" + "lott").lower()
_EMAIL = ("west" + "ley" + "yar" + "lott" + "@" + "gmail.com").lower()
DENY = [t.lower() for t in (
    "westo" + "poli",                  # unix user name / GitHub handle
    "tail7e" + "9284", "ago" + "ra.tail",  # tailnet host
    "ago" + "ra", "ouro" + "boros", "jar" + "vis", "west" + "ley-career",  # machine / project names
    "west" + "ley", "yar" + "lott", _EMAIL,  # owner's name and email
    "claude.ai/code/" + "session",     # session links
    "/ho" + "me/",                     # absolute home paths
    "8YJh" + "VNwQnRo7FCuXYSS6RG",     # the owner's private claude.ai artifact id
)]
ALLOWED = [_NAME.encode(), _EMAIL.encode()]  # only on exception lines, see _exception_lines

_ANSI = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[^\[\]]")
_COST = re.compile(r"\$\d+\.\d{2}")
_USERHOST = re.compile(r"([A-Za-z0-9._-]+)@([A-Za-z0-9._-]+):[~/]")
NEUTRAL_USERS, NEUTRAL_HOSTS = {"user", "fake"}, {"host", "box"}


def _exception_lines(name: str, lines: list[bytes]) -> set[int]:
    """0-based line numbers where the owner's name/email may appear."""
    base = name.rsplit("/", 1)[-1]
    if base.startswith("LICENSE"):
        return set(range(len(lines)))
    if base == "pyproject.toml":
        out, inside = set(), False
        for i, l in enumerate(lines):
            s = l.strip()
            if re.match(rb"(authors|maintainers)\s*=", s):
                inside = True
            if inside:
                out.add(i)
                if s.endswith(b"]"):
                    inside = False
        return out
    if base in ("PKG-INFO", "METADATA"):  # header block only, never the long description
        out = set()
        for i, l in enumerate(lines):
            if not l.strip():
                break
            out.add(i)
        return out
    return set()


def _hits(name: str, data: bytes) -> list[str]:
    lines = data.split(b"\n")
    allowed = _exception_lines(name, lines)
    out = []
    for i, line in enumerate(lines):
        low = line.lower()
        if i in allowed:
            for a in ALLOWED:
                low = low.replace(a, b"")
        found = [t for t in DENY if t.encode() in low]
        if found:
            out.append(f"{name}:{i + 1}: {', '.join(found)}")
    return out


def _tree_files() -> list[str]:
    r = subprocess.run(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"], cwd=ROOT,
                       capture_output=True, check=True)
    return sorted({p for p in r.stdout.decode().split("\0") if p and (ROOT / p).is_file()})


def test_tree_has_no_personal_data():
    """Release: every file git would publish (tracked, or new and not ignored) is free of the denylist."""
    hits = [h for p in _tree_files() for h in _hits(p, (ROOT / p).read_bytes())]
    assert not hits, "personal data in the tree:\n" + "\n".join(hits)


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    out = tmp_path_factory.mktemp("dist")
    r = subprocess.run(["uv", "build", "--out-dir", str(out)], cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    sdists, wheels = sorted(out.glob("*.tar.gz")), sorted(out.glob("*.whl"))
    assert len(sdists) == 1 and len(wheels) == 1, list(out.iterdir())
    return sdists[0], wheels[0]


def _sdist_members(path):
    with tarfile.open(path) as t:
        for m in t.getmembers():
            if m.isfile():
                yield m.name, t.extractfile(m).read()


def _wheel_members(path):
    with zipfile.ZipFile(path) as z:
        for n in z.namelist():
            if not n.endswith("/"):
                yield n, z.read(n)


@pytest.mark.parametrize("kind", ["sdist", "wheel"])
def test_built_packages_have_no_personal_data(built, kind):
    """Release: the sdist and the wheel `uv build` makes are free of the denylist, member by member."""
    path = built[0] if kind == "sdist" else built[1]
    members = list(_sdist_members(path) if kind == "sdist" else _wheel_members(path))
    assert members
    hits = [f"{path.name}!{h}" for n, data in members for h in _hits(n, data)]
    assert not hits, f"personal data in the {kind}:\n" + "\n".join(hits)


def _fixture_rows():
    for p in _tree_files():
        if p.startswith("tests/fixtures/"):
            text = _ANSI.sub("", (ROOT / p).read_bytes().decode("utf-8", "replace"))
            for i, line in enumerate(text.split("\n")):
                yield f"{p}:{i + 1}", line


def test_fixtures_show_no_dollar_cost_in_status_rows():
    """Release: no fixture status row (`┃`-separated) shows a session cost such as `$136.20`."""
    bad = [f"{where}: {row.strip()}" for where, row in _fixture_rows() if "┃" in row and _COST.search(row)]
    assert not bad, "\n".join(bad)


def test_fixtures_show_only_neutral_user_at_host():
    """Release: every `user@host:path` row in a fixture uses a neutral user and host."""
    bad = [f"{where}: {m.group(0)}" for where, row in _fixture_rows() for m in _USERHOST.finditer(row)
           if m.group(1) not in NEUTRAL_USERS or m.group(2) not in NEUTRAL_HOSTS]
    assert not bad, "\n".join(bad)


def test_scanner_catches_and_excuses_correctly():
    """Self-check of the scanner: a planted hit is found with file:line; the name/email are excused only on
    LICENSE, pyproject authors lines and the metadata header block."""
    name, email, user = _NAME.title().encode(), _EMAIL.encode(), ("westo" + "poli").upper().encode()
    assert _hits("a/b.py", b"ok\nx " + user + b" y\n") == [f"a/b.py:2: {DENY[0]}"]
    assert _hits("x.bin", b"\x00\xff" + ("/ho" + "me/").encode() + b"\x00") == [f"x.bin:1: {'/ho' + 'me/'}"]
    assert _hits("LICENSE", b"Copyright (c) 2026 " + name + b"\n") == []
    assert _hits("pkg-0.1/LICENSE", b"Copyright " + name + b" <" + email + b">\n") == []
    py = b'[project]\nname = "x"\nauthors = [\n  { name = "' + name + b'", email = "' + email + b'" },\n]\n'
    assert _hits("pyproject.toml", py) == []
    assert _hits("pyproject.toml", py + b'description = "by ' + name + b'"\n')  # outside authors
    assert _hits("pyproject.toml", b'authors = [{ name = "' + name + b' ' + user + b'" }]\n')  # other terms stay
    meta = b"Metadata-Version: 2.4\nAuthor-email: " + name + b" <" + email + b">\n\n# Readme by " + name + b"\n"
    assert _hits("x.dist-info/METADATA", meta) == [f"x.dist-info/METADATA:4: {DENY[7]}, {DENY[8]}"]
    assert _hits("README.md", name) and _hits("README.md", email)
