"""An app's file manager (apps.files): paths, volumes kept, mods checked, atomic changes."""

import zipfile
from pathlib import Path

import pytest

from hivora.apps import files as f
from hivora.core.errors import PermissionDeniedError


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """/srv/hivora/<app>: one volume, data, with a mods folder."""
    r = tmp_path / "app"
    (r / "data" / "mods").mkdir(parents=True)
    (r / "data" / "server.properties").write_text("motd=Hello\n")
    return r


def jar(path: Path, member: str) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(member, "{}")
    return path


def stage(root: Path, data: bytes, name: str = ".hivora-upload-1") -> Path:
    p = root / name
    p.write_bytes(data)
    return p


@pytest.mark.parametrize("rel", ["/etc", "../x", "data/../../x", "data//x", "a\\b", "data/./x",
                                 ".hivora-edit-1", "x\x00"])  # fmt: skip
def test_bad_paths_are_refused(rel: str) -> None:
    with pytest.raises(f.InvalidPathError):
        f.check_path(rel)


def test_links_on_the_path_are_refused(root: Path, tmp_path: Path) -> None:
    (tmp_path / "outside").mkdir()
    (root / "data" / "out").symlink_to(tmp_path / "outside")
    for call in (lambda: f.list_dir(root, "data/out"), lambda: f.read_text(root, "data/out/x"),
                 lambda: f.make_dir(root, "data/out/x")):  # fmt: skip
        with pytest.raises(PermissionDeniedError):
            call()
    assert next(e for e in f.list_dir(root, "data")[0] if e.name == "out").kind == "link"


def test_volumes_themselves_never_change(root: Path) -> None:
    for call in (lambda: f.remove(root, "data"), lambda: f.move(root, "data", "data2"),
                 lambda: f.make_dir(root, "new")):  # fmt: skip
        with pytest.raises(f.ProtectedPathError):
            call()
    assert (root / "data").is_dir()


def test_list_folders_first_hides_staged_files_and_reads_loaders(root: Path) -> None:
    stage(root, b"x")
    (root / "logs").mkdir()
    assert [e.name for e in f.list_dir(root, "")[0]] == ["data", "logs"]
    jar(root / "data/mods/fabric-api.jar", "fabric.mod.json")
    jar(root / "data/mods/jei.jar", "META-INF/mods.toml")
    (root / "data/mods/broken.jar").write_bytes(b"not a zip")
    loaders = {e.name: e.loader for e in f.list_dir(root, "data/mods")[0]}
    assert loaders == {"broken.jar": "invalid", "fabric-api.jar": "fabric", "jei.jar": "forge"}
    assert [e.kind for e in f.list_dir(root, "data")[0]] == ["dir", "file"]


def test_an_app_without_a_folder_lists_nothing(tmp_path: Path) -> None:
    assert f.list_dir(tmp_path / "none", "") == ([], False)


def test_edit_replaces_atomically_and_keeps_the_mode(root: Path) -> None:
    (root / "data/server.properties").chmod(0o640)
    base = f.read_text(root, "data/server.properties").sha256
    staged = root / ".hivora-edit-1"
    f.stage_text(root, "data/server.properties", "motd=Bye\n", base, staged)
    assert f.apply_text(root, "data/server.properties", staged, base) is False
    assert (root / "data/server.properties").read_text() == "motd=Bye\n"
    assert (root / "data/server.properties").stat().st_mode & 0o777 == 0o640
    assert not staged.exists()


def test_edit_refuses_a_stale_base_and_binary_files(root: Path) -> None:
    base = f.read_text(root, "data/server.properties").sha256
    (root / "data/server.properties").write_text("motd=Changed\n")
    with pytest.raises(f.FileChangedError):
        f.check_base(root, "data/server.properties", base)
    with pytest.raises(f.PathExistsError):  # a new file over an existing one
        f.check_base(root, "data/server.properties", None)
    (root / "data/level.dat").write_bytes(b"\x00\x01")
    with pytest.raises(f.NotTextError):
        f.read_text(root, "data/level.dat")


def test_upload_adds_replaces_only_when_asked_and_refuses_broken_jars(root: Path) -> None:
    good = jar(root / ".hivora-upload-1", "fabric.mod.json")
    assert f.apply_upload(root, "data/mods/a.jar", good, overwrite=False) is False
    assert zipfile.is_zipfile(root / "data/mods/a.jar")
    with pytest.raises(f.PathExistsError):
        f.apply_upload(root, "data/mods/a.jar", stage(root, b"x"), overwrite=False)
    with pytest.raises(f.InvalidJarError):
        f.apply_upload(root, "data/mods/a.jar", stage(root, b"x"), overwrite=True)
    assert zipfile.is_zipfile(root / "data/mods/a.jar")  # the old one kept
    with pytest.raises(f.PathExistsError):  # never over a folder
        f.apply_upload(root, "data/mods", stage(root, b"x"), overwrite=True)


def test_folders_move_and_remove(root: Path) -> None:
    f.make_dir(root, "data/config")
    (root / "data/config/a.json").write_text("{}")
    with pytest.raises(f.InvalidPathError):
        f.move(root, "data/config", "data/config/inner")
    f.move(root, "data/config", "data/mods/config")
    assert (root / "data/mods/config/a.json").is_file()
    with pytest.raises(f.PathExistsError):
        f.move(root, "data/server.properties", "data/mods/config")
    assert f.remove(root, "data/mods/config") == "dir"
    assert f.remove(root, "data/server.properties") == "file"
    with pytest.raises(f.AppFileNotFoundError):
        f.remove(root, "data/server.properties")
