"""The AutoNudge store's first-start seed is written whole or not at all.

The first locked read creates ``autonudge.json`` when it is absent. A seed the disk
cannot hold must leave no store, so the next start seeds it again, and a seed whose move
finds a store another start made first keeps that store. A symlink to a missing file is
seeded in place, where the open follows it.
"""

from __future__ import annotations

import errno
import json
import os
from pathlib import Path

import pytest

from conftest import requires_symlinks
from kiro_crew import owner_only_files
from kiro_crew.autonudge import AutoNudgeService
from kiro_crew.autonudge_service import store as store_module
from kiro_crew.config.paths import config_dir


@pytest.mark.parametrize("kept", [0.0, 0.5], ids=["nothing-written", "half-written"])
def test_a_first_start_the_disk_cuts_short_leaves_no_store_and_the_next_start_seeds_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kept: float
) -> None:
    real_write = store_module.write_text_owner_only_in_home

    def disk_full(path: Path, text: str, *, encoding: str = "utf-8") -> None:
        # The open makes the file and the disk takes part of the text, as when it fills.
        real_write(path, text[: int(len(text) * kept)], encoding=encoding)
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC), str(path))

    with monkeypatch.context() as patched:
        patched.setattr(store_module, "write_text_owner_only_in_home", disk_full)
        with pytest.raises(OSError) as raised:
            AutoNudgeService(base_dir=tmp_path)._load()
    assert raised.value.errno == errno.ENOSPC
    assert list(tmp_path.iterdir()) == []

    AutoNudgeService(base_dir=tmp_path)._load()
    stored = json.loads((tmp_path / "autonudge.json").read_text(encoding="utf-8"))
    assert stored == {"version": 1, "loops": []}


def test_a_seed_keeps_the_store_another_start_made_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "autonudge.json"
    theirs = {"version": 1, "loops": [{"id": "made-by-the-other-start"}]}
    real_write = store_module.write_text_owner_only_in_home

    def other_start_wins(path: Path, text: str, *, encoding: str = "utf-8") -> None:
        # The other start also found no store and made its own before this write.
        store.write_text(json.dumps(theirs), encoding="utf-8")
        real_write(path, text, encoding=encoding)

    monkeypatch.setattr(store_module, "write_text_owner_only_in_home", other_start_wins)
    with store_module._locked_file(store, "r") as fh:
        assert json.load(fh) == theirs
    assert [p.name for p in tmp_path.iterdir()] == ["autonudge.json"]


@requires_symlinks
@pytest.mark.parametrize("where", ["data-home-as-on-windows", "another-folder"])
def test_a_first_start_seeds_through_a_link_that_names_no_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    home = tmp_path
    if where == "data-home-as-on-windows":
        home = config_dir()
        # Windows has no O_NOFOLLOW, so the open in the data home follows a link there.
        monkeypatch.setattr(owner_only_files, "_O_NOFOLLOW", 0)
    link, target = home / "autonudge.json", tmp_path / "elsewhere.json"
    link.symlink_to(target)

    AutoNudgeService(base_dir=home)._load()
    assert link.is_symlink()
    assert json.loads(target.read_text(encoding="utf-8")) == {"version": 1, "loops": []}


@requires_symlinks
@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="the open follows a link here")
def test_a_link_in_the_data_home_that_names_no_file_is_refused_and_makes_none(
    tmp_path: Path,
) -> None:
    link, target = config_dir() / "autonudge.json", tmp_path / "elsewhere.json"
    link.symlink_to(target)

    with pytest.raises(OSError) as raised:
        AutoNudgeService()._load()
    assert raised.value.errno == errno.ELOOP
    assert link.is_symlink() and not target.exists()
    assert [p.name for p in link.parent.glob("*autonudge.json*")] == ["autonudge.json"]
