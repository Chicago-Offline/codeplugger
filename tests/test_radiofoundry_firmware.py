from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from codeplugger.artifacts import ArtifactStore
from codeplugger.backends.radiofoundry import (
    VERIFIED_REVISIONS,
    CheckoutRevision,
    RadioFoundryError,
    RadioFoundryTarget,
)
from codeplugger.backends.radiofoundry_firmware import (
    FirmwareBuilder,
    FirmwareImage,
    FirmwareInstaller,
    FirmwareTarget,
    load_lock,
    lock_path,
    lock_status,
    prepare_tree,
    toolchain_for,
    update_lock,
)
from codeplugger.catalog import available_radios
from codeplugger.cli import main
from codeplugger.profile import DEFAULT_RADIO_ROOT

VERIFIED = VERIFIED_REVISIONS[0]
SHORT = VERIFIED[:8]
MODULE = "codeplugger.backends.radiofoundry_firmware"

DM32 = {
    "id": "baofeng_dm32_radiofoundry",
    "radiofoundry_cps": {"dmrconf_radio_key": "openuv380", "offset": "0x700000"},
    "radiofoundry_firmware": {"board": "dm32"},
}

CSKY_IMAGE = "registry.example/csky-gcc14:1"
ARM_IMAGE = "registry.example/arm-ci:13.3.rel1@sha256:" + "a" * 64


def _image(
    directory: Path,
    *,
    board: str = "dm32",
    commit: str = VERIFIED,
    data: bytes = b"firmware image",
) -> FirmwareImage:
    """A packaged build as `tools/release.py` leaves one: image plus manifest."""

    directory.mkdir(parents=True, exist_ok=True)
    name = f"rfoundry-{board}-codeplugger-{commit[:8]}"
    (directory / f"{name}.bin").write_bytes(data)
    (directory / f"{name}.json").write_text(
        json.dumps(
            {
                "format": "rfoundry-release/1",
                "board": board,
                "version": f"codeplugger-{commit[:8]}",
                "git": commit[:8],
                "git_full": commit,
                "image": {
                    "file": f"{name}.bin",
                    "size": len(data),
                    "sha256": hashlib.sha256(data).hexdigest(),
                },
                "toolchain": "test-gcc 1.0",
            }
        )
    )
    return FirmwareImage.load(directory / f"{name}.bin")


def _tree(root: Path) -> Path:
    """The parts of a RadioFoundry tree a build reads its pins from."""

    for board, platform in (("dm32", "hrc7000"), ("dm1701", "stm32f4")):
        board_dir = root / "boards" / board
        board_dir.mkdir(parents=True)
        (board_dir / "board.mk").write_text(f"NAME := x\nPLATFORM   := {platform}\n")
    for platform, table in (
        ("hrc7000", f'id = "csky"\nversion = "14.2.0"\nimage = "{CSKY_IMAGE}"\n'),
        ("stm32f4", f'id = "arm"\nversion = "13.3.rel1"\nimage = "{ARM_IMAGE}"\n'),
    ):
        platform_dir = root / "platform" / platform
        platform_dir.mkdir(parents=True)
        (platform_dir / "platform.toml").write_text(f"[toolchain]\n{table}")
    return root


def _checkout(tmp_path: Path) -> Path:
    root = tmp_path / "RadioFoundry"
    (root / "tools" / "rfoundry" / "rfoundry").mkdir(parents=True)
    (root / "tools" / "rfoundry" / "rfoundry" / "__main__.py").write_text("# stub\n")
    (root / "tools" / "cps_client.py").write_text("# stub\n")
    return root


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "protocol.file.allow=always",
            *args,
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")


# -- the lock -------------------------------------------------------------


def test_a_first_build_is_unlocked_and_a_repeat_is_locked(tmp_path: Path) -> None:
    path = tmp_path / "firmware.lock.json"
    image = _image(tmp_path / "out")

    assert lock_status(load_lock(path), image) == "unlocked"
    update_lock(path, image)
    lock = load_lock(path)
    assert lock_status(lock, image) == "locked"
    assert lock["board"] == "dm32"
    assert lock["images"][VERIFIED]["toolchain"] == "test-gcc 1.0"


def test_a_different_image_for_a_locked_commit_is_never_recorded(
    tmp_path: Path,
) -> None:
    """Otherwise --update-lock would turn a failed reproduction into the pin."""

    path = tmp_path / "firmware.lock.json"
    update_lock(path, _image(tmp_path / "first"))
    before = path.read_text()
    other = _image(tmp_path / "second", data=b"another compiler's image")

    with pytest.raises(RadioFoundryError, match="not the one that was locked"):
        update_lock(path, other)
    assert path.read_text() == before


def test_an_image_is_refused_when_its_manifest_describes_other_bytes(
    tmp_path: Path,
) -> None:
    """The commit comes from the manifest, so the manifest must be this file's."""

    image = _image(tmp_path)
    image.path.write_bytes(b"swapped after packaging")
    with pytest.raises(RadioFoundryError, match="does not match its manifest"):
        FirmwareImage.load(image.path)


def test_each_firmware_lock_is_for_the_board_its_radio_declares() -> None:
    for radio in available_radios():
        path = lock_path(DEFAULT_RADIO_ROOT, radio.id)
        if not path.is_file():
            continue
        board = FirmwareTarget.from_capabilities(radio.capabilities).board
        assert load_lock(path)["board"] == board, radio.id


# -- the source tree ------------------------------------------------------


@needs_git
def test_the_build_tree_is_the_commit_not_the_checkout(tmp_path: Path) -> None:
    """Uncommitted edits, a moved HEAD and stray files must not reach a build."""

    library = tmp_path / "library"
    library.mkdir()
    (library / "lib.c").write_text("library\n")
    _git(library, "init", "-q")
    _git(library, "add", "-A")
    _git(library, "commit", "-q", "-m", "library")

    root = tmp_path / "RadioFoundry"
    root.mkdir()
    (root / "main.c").write_text("pinned\n")
    _git(root, "init", "-q")
    _git(root, "submodule", "--quiet", "add", str(library), "third_party/library")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "pinned")
    pinned = _git(root, "rev-parse", "HEAD")

    (root / "main.c").write_text("later commit\n")
    _git(root, "commit", "-q", "-am", "later")
    (root / "main.c").write_text("uncommitted\n")
    (root / "stray.c").write_text("untracked\n")

    tree = prepare_tree(root, pinned, tmp_path / "cache" / "tree")

    assert (tree / "main.c").read_text() == "pinned\n"
    assert not (tree / "stray.c").exists()
    assert (tree / "third_party" / "library" / "lib.c").read_text() == "library\n"
    assert _git(tree, "rev-parse", "HEAD") == pinned
    assert _git(tree, "status", "--porcelain") == ""


def test_the_toolchain_is_read_from_the_tree_being_built(tmp_path: Path) -> None:
    tree = _tree(tmp_path)

    csky = toolchain_for(tree, "dm32")
    assert (csky.image, csky.tree_image) == (CSKY_IMAGE, None)

    # The Arm pin is a bare toolchain tree, so it is mounted into the one
    # image upstream pins that can actually run a build.
    arm = toolchain_for(tree, "dm1701")
    assert arm.image == CSKY_IMAGE
    assert arm.tree_image == ARM_IMAGE
    assert arm.tree_name == "arm-gnu-toolchain-13.3.rel1-x86_64-arm-none-eabi"

    with pytest.raises(RadioFoundryError, match="no board 'rt99'"):
        toolchain_for(tree, "rt99")


# -- building -------------------------------------------------------------


def _fake_build(monkeypatch, tmp_path: Path, *, stamp: str, parallel_fails: bool):
    """Stand in for git and docker; returns the commands that were run."""

    commands: list[list[str]] = []
    tree = _tree(tmp_path / "tree")
    monkeypatch.setattr(f"{MODULE}.resolve_commit", lambda _root, _revision: VERIFIED)
    monkeypatch.setattr(f"{MODULE}.prepare_tree", lambda _root, _commit, _tree: tree)

    def fake_run(command: list[str], **_: object) -> object:
        commands.append(command)
        stdout = ""
        returncode = 0
        if "make" in command:
            if parallel_fails and command[-1].startswith("-j"):
                returncode, stdout = 2, "lto1: internal compiler error: in return_token\n"
            else:
                stdout = f"image build/dm32/rfoundry_dm32.bin: 14 bytes, version {stamp}\n"
        elif "tools/release.py" in command:
            _image(Path(command[command.index("--out") + 1]))
        elif command[1:3] == ["image", "inspect"]:
            stdout = "sha256:c0ffee\n"
        return SimpleNamespace(returncode=returncode, stdout=stdout, stderr="")

    monkeypatch.setattr(f"{MODULE}.subprocess.run", fake_run)
    return commands, tree


def test_a_build_retries_serially_and_packages_under_the_codeplugger_label(
    tmp_path: Path, monkeypatch
) -> None:
    """Under emulation the parallel link aborts; the serial one finishes it."""

    commands, tree = _fake_build(monkeypatch, tmp_path, stamp=SHORT, parallel_fails=True)
    store = ArtifactStore(tmp_path, "baofeng_dm32_radiofoundry", "firmware")
    builder = FirmwareBuilder(
        root=tmp_path, artifact_store=store, cache_root=tmp_path / "cache", jobs=8
    )

    image = builder.build("dm32", VERIFIED, tmp_path / "out")

    makes = [command for command in commands if "make" in command]
    assert [command[-1] for command in makes] == ["-j8", "BOARD=dm32"]
    # Every build step runs in the image the tree pins, on the cloned tree.
    assert all(CSKY_IMAGE in command and f"{tree}:{tree}" in command for command in makes)
    package = next(command for command in commands if "tools/release.py" in command)
    assert package[package.index("--version") + 1] == f"codeplugger-{SHORT}"

    assert image.path.parent == tmp_path / "out"
    assert image.sha256 == hashlib.sha256(b"firmware image").hexdigest()
    record = json.loads(store.log_path.read_text().splitlines()[-1])
    assert (record["operation"], record["status"]) == ("firmware-build", "success")
    assert image.sha256 in record["detail"] and "sha256:c0ffee" in record["detail"]


def test_an_image_stamped_dirty_is_not_packaged(tmp_path: Path, monkeypatch) -> None:
    """A dirty stamp means build-time bytes in the image: not reproducible."""

    commands, _ = _fake_build(
        monkeypatch, tmp_path, stamp=f"{SHORT}-dirty", parallel_fails=False
    )
    builder = FirmwareBuilder(root=tmp_path, cache_root=tmp_path / "cache")

    with pytest.raises(RadioFoundryError, match="not a reproducible build"):
        builder.build("dm32", VERIFIED, tmp_path / "out")
    assert not any("tools/release.py" in command for command in commands)
    assert (tmp_path / "out" / "build.log").is_file()


# -- installing -----------------------------------------------------------


def _installer(tmp_path: Path, monkeypatch, *, reports: str, **options: bool):
    """An installer whose rfoundry and radio are faked; returns it and the calls."""

    flashes: list[list[str]] = []

    # One stand-in for both tools: the two modules share `subprocess.run`.
    def fake_run(command: list[str], **_: object) -> object:
        if "rfoundry" in command:
            flashes.append(command)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(
            returncode=0, stdout=f"radio_type=6\ngit={reports}\n", stderr=""
        )

    monkeypatch.setattr(f"{MODULE}.subprocess.run", fake_run)
    monkeypatch.setattr(
        "codeplugger.backends.radiofoundry.checkout_revision",
        lambda _root: CheckoutRevision(commit=VERIFIED),
    )
    store = ArtifactStore(tmp_path, "baofeng_dm32_radiofoundry", "firmware")
    installer = FirmwareInstaller(
        root=_checkout(tmp_path), artifact_store=store, port="/dev/cu.test", **options
    )
    return installer, flashes, store


def _install(installer: FirmwareInstaller, image: FirmwareImage, lock: dict, **kwargs):
    return installer.install(
        image,
        target=RadioFoundryTarget.from_capabilities(DM32),
        firmware=FirmwareTarget.from_capabilities(DM32),
        lock=lock,
        **kwargs,
    )


def _locked(tmp_path: Path, image: FirmwareImage) -> dict:
    path = tmp_path / "firmware.lock.json"
    update_lock(path, image)
    return load_lock(path)


def test_install_shows_the_plan_and_flashes_nothing_without_confirm(
    tmp_path: Path, monkeypatch
) -> None:
    installer, flashes, _ = _installer(tmp_path, monkeypatch, reports=SHORT)
    image = _image(tmp_path / "out")

    assert _install(installer, image, _locked(tmp_path, image)) is False
    assert len(flashes) == 1 and flashes[0][-1] == "--dry-run"


def test_install_is_confirmed_by_the_commit_the_radio_reports(
    tmp_path: Path, monkeypatch
) -> None:
    installer, flashes, store = _installer(tmp_path, monkeypatch, reports=SHORT)
    image = _image(tmp_path / "out")

    assert _install(installer, image, _locked(tmp_path, image), confirm=True) is True

    plan, flash = flashes
    assert plan[-1] == "--dry-run" and "--dry-run" not in flash
    assert flash[flash.index("--board") + 1] == "dm32"
    assert flash[flash.index("--port") + 1] == "/dev/cu.test"
    # rfoundry's flash report is how upstream sees a codeplugger install.
    assert "--no-reporting" not in flash
    record = json.loads(store.log_path.read_text().splitlines()[-1])
    assert (record["operation"], record["status"]) == ("firmware-install", "success")


def test_a_radio_still_reporting_other_firmware_is_not_a_finished_install(
    tmp_path: Path, monkeypatch
) -> None:
    """rfoundry exiting cleanly is not the radio running what was sent."""

    installer, _, store = _installer(tmp_path, monkeypatch, reports="0ldf1rm0")
    image = _image(tmp_path / "out")

    with pytest.raises(RadioFoundryError, match="0ldf1rm0.*not confirmed"):
        _install(installer, image, _locked(tmp_path, image), confirm=True)
    record = json.loads(store.log_path.read_text().splitlines()[-1])
    assert (record["operation"], record["status"]) == ("firmware-install", "failure")


def test_a_radio_that_goes_silent_after_the_flash_says_the_flash_finished(
    tmp_path: Path, monkeypatch
) -> None:
    """An RT3S on the bench answered nothing until it was reset and recabled."""

    installer, flashes, store = _installer(tmp_path, monkeypatch, reports=SHORT)
    image = _image(tmp_path / "out")
    lock = _locked(tmp_path, image)

    def silent_radio(command: list[str], **_: object) -> object:
        if "rfoundry" in command:
            flashes.append(command)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(
            returncode=1, stdout="", stderr="error: R 9 0x0 32: reply b''"
        )

    monkeypatch.setattr(f"{MODULE}.subprocess.run", silent_radio)
    monkeypatch.setattr("codeplugger.backends.radiofoundry.time.sleep", lambda _: None)

    with pytest.raises(RadioFoundryError, match="finished flashing.*not confirmed"):
        _install(installer, image, lock, confirm=True)
    assert len(flashes) == 2
    record = json.loads(store.log_path.read_text().splitlines()[-1])
    assert (record["operation"], record["status"]) == ("firmware-install", "failure")
    assert "did not answer" in record["detail"]


@pytest.mark.parametrize(
    ("commit", "lock_it", "reason"),
    [
        ("f" * 40, True, "not a verified revision"),
        # A verified commit built by some other compiler is another image.
        (VERIFIED, False, "lock has no image"),
    ],
)
def test_install_refuses_an_unverified_image_before_running_rfoundry(
    tmp_path: Path, monkeypatch, commit: str, lock_it: bool, reason: str
) -> None:
    installer, flashes, _ = _installer(tmp_path, monkeypatch, reports=SHORT)
    image = _image(tmp_path / "out", commit=commit)
    lock = _locked(tmp_path, image) if lock_it else load_lock(tmp_path / "none.json")

    with pytest.raises(RadioFoundryError, match=f"{reason}.*--allow-unverified-firmware"):
        _install(installer, image, lock, confirm=True)
    assert flashes == []


def test_the_opt_in_flashes_an_image_that_differs_from_the_lock(
    tmp_path: Path, monkeypatch
) -> None:
    installer, flashes, store = _installer(
        tmp_path, monkeypatch, reports=SHORT, allow_unverified_firmware=True
    )
    lock = _locked(tmp_path, _image(tmp_path / "locked"))
    other = _image(tmp_path / "other", data=b"built with another compiler")

    assert _install(installer, other, lock, confirm=True) is True
    assert len(flashes) == 2
    gate = json.loads(store.log_path.read_text().splitlines()[0])
    assert gate["operation"] == "firmware-image"
    assert "unverified, allowed" in gate["detail"]


def test_install_refuses_another_board_s_image(tmp_path: Path, monkeypatch) -> None:
    """Cross-flashing within this family is how a radio is bricked."""

    installer, flashes, _ = _installer(
        tmp_path, monkeypatch, reports=SHORT, allow_unverified_firmware=True
    )
    image = _image(tmp_path / "out", board="dm1701")

    with pytest.raises(RadioFoundryError, match="'dm1701'.*takes 'dm32'"):
        _install(installer, image, load_lock(tmp_path / "none.json"), confirm=True)
    assert flashes == []


# -- the command ----------------------------------------------------------


def test_firmware_build_records_a_first_image_and_fails_a_different_one(
    tmp_path: Path, monkeypatch, capsys: pytest.CaptureFixture[str]
) -> None:
    radio_root = tmp_path / "radios"
    shutil.copytree(
        DEFAULT_RADIO_ROOT / "baofeng_dm32_radiofoundry",
        radio_root / "baofeng_dm32_radiofoundry",
        ignore=shutil.ignore_patterns("firmware.lock.json"),
    )
    monkeypatch.setattr(f"{MODULE}.resolve_commit", lambda _root, _revision: VERIFIED)
    built = {"data": b"first build"}
    monkeypatch.setattr(
        f"{MODULE}.FirmwareBuilder.build",
        lambda self, board, commit, out_dir: _image(out_dir, data=built["data"]),
    )
    arguments = [
        "firmware",
        "build",
        "--radio",
        "baofeng_dm32_radiofoundry",
        "--radio-root",
        str(radio_root),
        "--rfoundry-root",
        str(_checkout(tmp_path)),
        "--artifact-root",
        str(tmp_path),
    ]
    lock_file = lock_path(radio_root, "baofeng_dm32_radiofoundry")

    assert main(arguments) == 0
    assert not lock_file.exists()
    assert "--update-lock" in capsys.readouterr().out

    assert main([*arguments, "--update-lock"]) == 0
    recorded = lock_file.read_text()
    assert hashlib.sha256(b"first build").hexdigest() in recorded

    built["data"] = b"a build that did not reproduce"
    assert main([*arguments, "--update-lock"]) == 1
    assert "not the one that was locked" in capsys.readouterr().err
    assert lock_file.read_text() == recorded
