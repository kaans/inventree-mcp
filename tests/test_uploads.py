"""Path rules for upload_attachment."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from inventree_mcp.uploads import (
    UploadRefused,
    check_file_name,
    check_upload_path,
    guess_content_type,
    same_file_name,
)

LIMIT = 1_000


@pytest.fixture
def tree(tmp_path: Path) -> dict[str, Path]:
    work = tmp_path / "work"
    (work / "footprints").mkdir(parents=True)
    (work / ".git").mkdir()
    (work / "footprints" / "R_0603.kicad_mod").write_text("(module R_0603)")
    (work / ".git" / "config").write_text("[core]")
    (work / ".env").write_text("SECRET=1")
    (work / "big.step").write_bytes(b"x" * (LIMIT + 1))
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret")
    state = tmp_path / "home" / ".inventree-mcp"
    state.mkdir(parents=True)
    (state / "token-abc").write_text("token")
    return {"work": work, "outside": outside, "state": state, "root": tmp_path}


def check(path: str | Path, tree: dict[str, Path], **kw) -> tuple[Path, int]:
    kw.setdefault("protected_dirs", [tree["state"]])
    return check_upload_path(str(path), [tree["work"]], LIMIT, cwd=tree["work"], **kw)


def test_file_inside_is_accepted(tree):
    path, size = check(tree["work"] / "footprints" / "R_0603.kicad_mod", tree)
    assert path == (tree["work"] / "footprints" / "R_0603.kicad_mod").resolve()
    assert size == len("(module R_0603)")


def test_relative_path_resolves_against_cwd(tree):
    path, _ = check("footprints/R_0603.kicad_mod", tree)
    assert path.name == "R_0603.kicad_mod"


def test_file_outside_is_refused(tree):
    with pytest.raises(UploadRefused, match="outside the upload folders"):
        check(tree["outside"] / "secret.txt", tree)


def test_dotdot_escape_is_refused(tree):
    with pytest.raises(UploadRefused, match="outside the upload folders"):
        check("../outside/secret.txt", tree)


def test_dotdot_inside_is_fine(tree):
    path, _ = check("footprints/../footprints/R_0603.kicad_mod", tree)
    assert path.name == "R_0603.kicad_mod"


def _symlink(link: Path, target: Path) -> None:
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError):
        pytest.skip("cannot create symlinks here (Windows needs developer mode)")


def test_symlink_pointing_out_is_refused(tree):
    link = tree["work"] / "model.step"
    _symlink(link, tree["outside"] / "secret.txt")
    with pytest.raises(UploadRefused, match="outside the upload folders"):
        check(link, tree)


def test_symlink_into_dot_folder_is_refused(tree):
    link = tree["work"] / "config.txt"
    _symlink(link, tree["work"] / ".git" / "config")
    with pytest.raises(UploadRefused, match="dot"):
        check(link, tree)


def test_dot_folder_is_refused(tree):
    with pytest.raises(UploadRefused, match="dot"):
        check(tree["work"] / ".git" / "config", tree)


def test_dot_file_is_refused(tree):
    with pytest.raises(UploadRefused, match="dot"):
        check(".env", tree)


def test_dot_folder_above_upload_dir_is_fine(tmp_path):
    work = tmp_path / ".cache" / "work"
    work.mkdir(parents=True)
    (work / "a.step").write_text("step")
    path, _ = check_upload_path(str(work / "a.step"), [work], LIMIT)
    assert path.name == "a.step"


@pytest.mark.parametrize("upload_dir", ["home", "state"])
def test_token_cache_is_refused_wherever_upload_dirs_point(tree, upload_dir):
    upload_dirs = [tree["root"] / "home"] if upload_dir == "home" else [tree["state"]]
    with pytest.raises(UploadRefused, match="token cache"):
        check_upload_path(
            str(tree["state"] / "token-abc"), upload_dirs, LIMIT, protected_dirs=[tree["state"]]
        )


def test_env_file_is_refused_even_inside_upload_dir(tree):
    env = tree["work"] / "mcp.env"
    env.write_text("INVENTREE_TOKEN=x")
    with pytest.raises(UploadRefused, match="env files"):
        check(env, tree, protected_files=[env])


def test_missing_file_is_refused(tree):
    with pytest.raises(UploadRefused, match="not found"):
        check("footprints/missing.kicad_mod", tree)


def test_folder_is_refused(tree):
    with pytest.raises(UploadRefused, match="not a regular file"):
        check("footprints", tree)


def test_file_over_limit_is_refused(tree):
    with pytest.raises(UploadRefused, match="over the limit"):
        check("big.step", tree)


@pytest.mark.parametrize("where", ["outside", "dotfolder", "too_big"])
def test_error_does_not_contain_file_content(tree, where):
    content = "S3CR3T-CONTENT"
    path = {
        "outside": tree["outside"] / "creds.txt",
        "dotfolder": tree["work"] / ".git" / "creds.txt",
        "too_big": tree["work"] / "creds.txt",
    }[where]
    path.write_text(content * (100 if where == "too_big" else 1))
    with pytest.raises(UploadRefused) as e:
        check(path, tree)
    assert content not in str(e.value)


@pytest.mark.parametrize(
    "name, expected",
    [
        ("R_0603.kicad_mod", "text/plain"),
        ("Device.kicad_sym", "text/plain"),
        ("R_0603.step", "model/step"),
        ("R_0603.STP", "model/step"),
        ("datasheet.pdf", "application/pdf"),
        ("blob.unknownext", "application/octet-stream"),
    ],
)
def test_content_type(name, expected):
    assert guess_content_type(name) == expected


def test_file_name_must_not_contain_folders():
    assert check_file_name(" R.step ") == "R.step"
    for bad in ("", "..", "a/b.step", "a\\b.step"):
        with pytest.raises(UploadRefused):
            check_file_name(bad)


def test_same_file_name():
    assert same_file_name("R_0603.kicad_mod", "R_0603.kicad_mod")
    assert same_file_name("R_0603_PssRpaz.kicad_mod", "R_0603.kicad_mod")  # renamed on a clash
    assert not same_file_name("R_0603_long.kicad_mod", "R_0603.kicad_mod")
    assert not same_file_name("R_0805.kicad_mod", "R_0603.kicad_mod")
    assert not same_file_name(None, "R_0603.kicad_mod")
    assert same_file_name("README_abcdefg", "README")
