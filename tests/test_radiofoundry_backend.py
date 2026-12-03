from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace

import pytest
import yaml

from codeplugger.artifacts import ArtifactStore
from codeplugger.backends.radiofoundry import (
    VERIFIED_REVISIONS,
    CheckoutRevision,
    RadioFoundryCps,
    RadioFoundryError,
    RadioFoundryTarget,
    checkout_revision,
    conversion_losses,
    firmware_verified,
    qdmr_style,
    radiofoundry_root,
)

DM1701 = {
    "id": "baofeng_dm1701_radiofoundry",
    "radiofoundry_cps": {
        "dmrconf_radio_key": "openuv380",
        "regions": "codeplug",
        "model": "DM-1701",
    },
}

DM32 = {
    "id": "baofeng_dm32_radiofoundry",
    "radiofoundry_cps": {
        "dmrconf_radio_key": "openuv380",
        "regions": "codeplug",
        "offset": "0x700000",
    },
}

INFO = "struct=2\nradio_type=5\nmodel=DM-1701 (RGB panel)\nflash_id=0x4018\n"


def _target(caps: dict = DM1701) -> RadioFoundryTarget:
    return RadioFoundryTarget.from_capabilities(caps)


def _checkout(tmp_path: Path) -> Path:
    """A directory shaped enough like a RadioFoundry checkout to be found."""

    tools = tmp_path / "RadioFoundry" / "tools"
    tools.mkdir(parents=True)
    (tools / "cps_client.py").write_text("# stub\n")
    (tools / "codeplug_port.py").write_text("# stub\n")
    return tmp_path / "RadioFoundry"


def _fake_run(calls: list[list[str]], stdout_by_subcommand: dict[str, str]):
    def fake_run(command: list[str], **_: object) -> object:
        calls.append(command)
        subcommand = command[-2] if len(command) > 1 else ""
        stdout = stdout_by_subcommand.get(subcommand, "")
        if command[-1] == "info":
            stdout = stdout_by_subcommand.get("info", "")
        return type(
            "Result", (), {"returncode": 0, "stdout": stdout, "stderr": ""}
        )()

    return fake_run


# -- capabilities parsing -------------------------------------------------


def test_target_reads_the_capabilities_block() -> None:
    target = _target()
    assert target.dmrconf_radio_key == "openuv380"
    assert target.regions == "codeplug"
    assert target.offset == 0
    assert target.model == "DM-1701"


def test_dm32_offset_is_parsed_from_hex() -> None:
    """The DM-32's flash is mapped high on the wire; a wrong base bricks it."""

    assert _target(DM32).offset == 0x700000


def test_target_rejects_a_radio_without_the_block() -> None:
    with pytest.raises(RadioFoundryError, match="radiofoundry_cps"):
        RadioFoundryTarget.from_capabilities({"id": "baofeng_dm32"})


# -- command construction -------------------------------------------------


def test_offset_and_board_reach_the_command_line(tmp_path: Path, monkeypatch) -> None:
    calls: list[list[str]] = []
    root = _checkout(tmp_path)
    cps = RadioFoundryCps(root=root, port="/dev/cu.usbmodem1", python="python3")
    monkeypatch.setattr(
        "codeplugger.backends.radiofoundry.subprocess.run",
        _fake_run(calls, {"info": INFO}),
    )
    cps.info(_target(DM32))

    command = calls[0]
    assert "--offset" in command and command[command.index("--offset") + 1] == "0x700000"
    assert "--regions" in command and command[command.index("--regions") + 1] == "codeplug"
    assert "--port" in command and command[command.index("--port") + 1] == "/dev/cu.usbmodem1"
    # cps_client takes its global flags before the subcommand, not after.
    assert command[-1] == "info"


def test_info_parses_key_value_output(tmp_path: Path, monkeypatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(
        "codeplugger.backends.radiofoundry.subprocess.run",
        _fake_run(calls, {"info": INFO}),
    )
    fields = RadioFoundryCps(root=_checkout(tmp_path)).info(_target())
    assert fields["model"] == "DM-1701 (RGB panel)"
    assert fields["flash_id"] == "0x4018"


def test_identify_refuses_a_radio_of_the_wrong_model(
    tmp_path: Path, monkeypatch
) -> None:
    """Cross-flashing within the MD-UV380 family is how one gets bricked."""

    monkeypatch.setattr(
        "codeplugger.backends.radiofoundry.subprocess.run",
        _fake_run([], {"info": "model=RT3S\n"}),
    )
    with pytest.raises(RadioFoundryError, match="refusing to continue"):
        RadioFoundryCps(root=_checkout(tmp_path)).identify(_target())


def test_identify_allows_a_board_that_declares_no_radio_type(
    tmp_path: Path, monkeypatch
) -> None:
    """Type 6 is the firmware's fallback, not an answer.

    cps_openfw.c reports 6 when a board installs no radio_type callback, and
    prints it as MD-UV380. The DM-32 is such a board -- RadioFoundry's own
    dm32_migrate.py asserts radio_type == 6 for it -- so reading 6 as an
    identity refused every correct DM-32 write.
    """

    monkeypatch.setattr(
        "codeplugger.backends.radiofoundry.subprocess.run",
        _fake_run([], {"info": "radio_type=6\nmodel=MD-UV380\nflash_id=0x4018\n"}),
    )
    fields = RadioFoundryCps(root=_checkout(tmp_path)).identify(_target())
    assert fields["model"] == "MD-UV380"


def test_identify_still_refuses_a_declared_mismatch(
    tmp_path: Path, monkeypatch
) -> None:
    """A board that did answer still has to answer correctly."""

    monkeypatch.setattr(
        "codeplugger.backends.radiofoundry.subprocess.run",
        _fake_run([], {"info": "radio_type=7\nmodel=RT3S\n"}),
    )
    with pytest.raises(RadioFoundryError, match="refusing to continue"):
        RadioFoundryCps(root=_checkout(tmp_path)).identify(_target())


def test_info_retries_a_silent_first_reply(tmp_path: Path, monkeypatch) -> None:
    """A silent first frame does not mean a silent radio.

    info is the liveness gate, so one empty reply used to abort the whole
    program run before anything was built or backed up. A DM-32 on this bench
    answered on attempt 3 after two empty replies.
    """

    calls: list[int] = []

    def flaky(command, **kwargs):
        calls.append(1)
        if len(calls) < 3:
            return SimpleNamespace(
                returncode=1, stdout="", stderr="error: R 9 0x0 32: reply b''"
            )
        return SimpleNamespace(
            returncode=0, stdout="radio_type=6\nmodel=MD-UV380\n", stderr=""
        )

    monkeypatch.setattr(
        "codeplugger.backends.radiofoundry.subprocess.run", flaky
    )
    monkeypatch.setattr(
        "codeplugger.backends.radiofoundry.time.sleep", lambda _seconds: None
    )
    fields = RadioFoundryCps(root=_checkout(tmp_path)).info(_target())
    assert fields["model"] == "MD-UV380"
    assert len(calls) == 3


def test_info_gives_up_after_the_last_attempt(tmp_path: Path, monkeypatch) -> None:
    """Retrying forever would hide a radio that is genuinely not there."""

    calls: list[int] = []

    def silent(command, **kwargs):
        calls.append(1)
        return SimpleNamespace(
            returncode=1, stdout="", stderr="error: R 9 0x0 32: reply b''"
        )

    monkeypatch.setattr(
        "codeplugger.backends.radiofoundry.subprocess.run", silent
    )
    monkeypatch.setattr(
        "codeplugger.backends.radiofoundry.time.sleep", lambda _seconds: None
    )
    with pytest.raises(RadioFoundryError, match="info failed"):
        RadioFoundryCps(root=_checkout(tmp_path)).info(_target(), attempts=3)
    assert len(calls) == 3


# -- the retry guard ------------------------------------------------------


def test_read_retries_across_the_post_session_reboot(
    tmp_path: Path, monkeypatch
) -> None:
    """The radio drops USB for ~5s after a session closes; one try is not enough."""

    attempts = {"n": 0}

    def flaky(command: list[str], **_: object) -> object:
        attempts["n"] += 1
        if attempts["n"] < 3:
            return type(
                "Result",
                (),
                {"returncode": 1, "stdout": "", "stderr": "Device not configured"},
            )()
        return type("Result", (), {"returncode": 0, "stdout": "read ok\n", "stderr": ""})()

    monkeypatch.setattr("codeplugger.backends.radiofoundry.subprocess.run", flaky)
    monkeypatch.setattr("codeplugger.backends.radiofoundry.time.sleep", lambda _: None)

    out = RadioFoundryCps(root=_checkout(tmp_path)).read(
        _target(), tmp_path / "backup.bin"
    )
    assert out == "read ok\n"
    assert attempts["n"] == 3


def test_read_gives_up_with_the_underlying_reason(tmp_path: Path, monkeypatch) -> None:
    def always_fails(command: list[str], **_: object) -> object:
        return type(
            "Result",
            (),
            {"returncode": 1, "stdout": "", "stderr": "Device not configured"},
        )()

    monkeypatch.setattr(
        "codeplugger.backends.radiofoundry.subprocess.run", always_fails
    )
    monkeypatch.setattr("codeplugger.backends.radiofoundry.time.sleep", lambda _: None)

    with pytest.raises(RadioFoundryError, match="Device not configured"):
        RadioFoundryCps(root=_checkout(tmp_path)).read(
            _target(), tmp_path / "backup.bin", attempts=2, delay=0
        )


# -- verify ---------------------------------------------------------------


def test_verify_rejects_a_mismatch(tmp_path: Path, monkeypatch) -> None:
    """A DM-family write is only real if the read-back says so."""

    monkeypatch.setattr(
        "codeplugger.backends.radiofoundry.subprocess.run",
        _fake_run([], {"verify": "0x1000: file 0xAA radio 0xFF\n3 bytes differ\n"}),
    )
    with pytest.raises(RadioFoundryError, match="does not match"):
        RadioFoundryCps(root=_checkout(tmp_path)).verify(_target(), tmp_path / "i.bin")


# -- write safety ---------------------------------------------------------


def test_write_refuses_without_confirmation(tmp_path: Path) -> None:
    with pytest.raises(RadioFoundryError, match="confirm=True"):
        RadioFoundryCps(root=_checkout(tmp_path)).write(
            Path("codeplug.yaml"),
            target=_target(),
            backup=tmp_path / "b.bin",
            read_back=tmp_path / "r.bin",
        )


def test_write_refuses_to_overwrite_an_earlier_backup(tmp_path: Path) -> None:
    backup = tmp_path / "b.bin"
    backup.write_bytes(b"earlier session")
    with pytest.raises(RadioFoundryError, match="already exists"):
        RadioFoundryCps(root=_checkout(tmp_path)).write(
            Path("codeplug.yaml"),
            target=_target(),
            backup=backup,
            read_back=tmp_path / "r.bin",
            confirm=True,
        )


# -- checkout revision ----------------------------------------------------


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
            *args,
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _commit(root: Path) -> str:
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "tools")
    return _git(root, "rev-parse", "HEAD")


needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")


@needs_git
def test_revision_reads_head_and_notices_an_edited_tool(tmp_path: Path) -> None:
    """A checkout at the right commit with an edited tool is not that commit."""

    root = _checkout(tmp_path)
    head = _commit(root)
    assert checkout_revision(root) == CheckoutRevision(commit=head, dirty=False)

    (root / "tools" / "codeplug_port.py").write_text("# edited\n")
    assert checkout_revision(root) == CheckoutRevision(commit=head, dirty=True)


@needs_git
def test_a_plain_directory_does_not_borrow_an_enclosing_repository(
    tmp_path: Path,
) -> None:
    """git walks upward, so a vendored copy would report somebody else's HEAD."""

    root = _checkout(tmp_path)
    _commit(tmp_path)
    assert checkout_revision(root) == CheckoutRevision(commit=None)


def _at(monkeypatch, revision: CheckoutRevision) -> None:
    monkeypatch.setattr(
        "codeplugger.backends.radiofoundry.checkout_revision", lambda _root: revision
    )


def test_write_stops_at_an_unverified_revision_before_the_radio(
    tmp_path: Path, monkeypatch
) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(
        "codeplugger.backends.radiofoundry.subprocess.run",
        _fake_run(calls, {"info": INFO}),
    )
    _at(monkeypatch, CheckoutRevision(commit="f" * 40))
    store = ArtifactStore(tmp_path, "baofeng_dm1701_radiofoundry", "bench")

    with pytest.raises(RadioFoundryError, match="ffffffff.*--allow-unverified-rfoundry"):
        RadioFoundryCps(root=_checkout(tmp_path), artifact_store=store).write(
            Path("codeplug.yaml"),
            target=_target(),
            backup=tmp_path / "b.bin",
            read_back=tmp_path / "r.bin",
            confirm=True,
        )

    assert calls == []
    record = json.loads(store.log_path.read_text().splitlines()[-1])
    assert (record["operation"], record["status"]) == ("revision", "failure")


def test_edited_tools_at_a_verified_commit_are_still_refused(
    tmp_path: Path, monkeypatch
) -> None:
    _at(monkeypatch, CheckoutRevision(commit=VERIFIED_REVISIONS[0], dirty=True))
    with pytest.raises(RadioFoundryError, match="local changes under tools/"):
        RadioFoundryCps(root=_checkout(tmp_path)).check_revision()


def test_the_operation_log_names_the_revision_a_write_ran_at(
    tmp_path: Path, monkeypatch
) -> None:
    store = ArtifactStore(tmp_path, "baofeng_dm1701_radiofoundry", "bench")
    root = _checkout(tmp_path)

    _at(monkeypatch, CheckoutRevision(commit=VERIFIED_REVISIONS[0]))
    RadioFoundryCps(root=root, artifact_store=store).check_revision()
    _at(monkeypatch, CheckoutRevision(commit="f" * 40))
    RadioFoundryCps(
        root=root, artifact_store=store, allow_unverified_revision=True
    ).check_revision()

    verified, allowed = (
        json.loads(line) for line in store.log_path.read_text().splitlines()
    )
    assert verified["status"] == "success"
    assert VERIFIED_REVISIONS[0][:8] in verified["detail"]
    assert "(verified)" in verified["detail"]
    assert allowed["status"] == "success"
    assert "ffffffff" in allowed["detail"] and "unverified" in allowed["detail"]


# -- radio firmware -------------------------------------------------------


@pytest.mark.parametrize(
    ("reported", "verified"),
    [
        (VERIFIED_REVISIONS[0][:8], True),
        (VERIFIED_REVISIONS[0], True),
        # A build from a modified tree is not the commit it was started from.
        (VERIFIED_REVISIONS[0][:8] + "-dirty", False),
        # Too short to name one commit rather than a family of them.
        (VERIFIED_REVISIONS[0][:4], False),
        ("unknown", False),
        ("", False),
    ],
)
def test_only_a_clean_verified_commit_counts_as_verified_firmware(
    reported: str, verified: bool
) -> None:
    assert firmware_verified(reported) is verified


def test_write_stops_at_unverified_radio_firmware_before_the_backup(
    tmp_path: Path, monkeypatch
) -> None:
    """The backup is a read of regions the firmware defines, so it waits too."""

    calls: list[list[str]] = []
    monkeypatch.setattr(
        "codeplugger.backends.radiofoundry.subprocess.run",
        _fake_run(calls, {"info": INFO + "git=deadbeef\nbuild=20261201120000\n"}),
    )
    _at(monkeypatch, CheckoutRevision(commit=VERIFIED_REVISIONS[0]))
    store = ArtifactStore(tmp_path, "baofeng_dm1701_radiofoundry", "bench")

    with pytest.raises(RadioFoundryError, match="deadbeef.*--allow-unverified-firmware"):
        RadioFoundryCps(root=_checkout(tmp_path), artifact_store=store).write(
            Path("codeplug.yaml"),
            target=_target(),
            backup=tmp_path / "b.bin",
            read_back=tmp_path / "r.bin",
            confirm=True,
        )

    assert calls and all(command[-1] == "info" for command in calls)
    record = json.loads(store.log_path.read_text().splitlines()[-1])
    assert (record["operation"], record["status"]) == ("firmware", "failure")
    assert "deadbeef, built 20261201120000" in record["detail"]


def test_the_operation_log_names_the_firmware_a_write_went_to(tmp_path: Path) -> None:
    store = ArtifactStore(tmp_path, "baofeng_dm1701_radiofoundry", "bench")
    root = _checkout(tmp_path)
    short = VERIFIED_REVISIONS[0][:8]

    RadioFoundryCps(root=root, artifact_store=store).check_firmware(
        {"git": short, "build": "20261130184236"}
    )
    RadioFoundryCps(
        root=root, artifact_store=store, allow_unverified_firmware=True
    ).check_firmware({"git": "deadbeef"})

    verified, allowed = (
        json.loads(line) for line in store.log_path.read_text().splitlines()
    )
    assert verified["status"] == "success"
    assert verified["detail"] == f"{short}, built 20261130184236 (verified)"
    assert allowed["status"] == "success"
    assert "deadbeef" in allowed["detail"] and "unverified" in allowed["detail"]


# -- checkout discovery ---------------------------------------------------


def test_sibling_checkout_is_the_last_resort(tmp_path: Path, monkeypatch) -> None:
    """A checkout beside this one is the common layout and needs no config."""

    root = _checkout(tmp_path)
    monkeypatch.delenv("RFOUNDRY_ROOT", raising=False)
    monkeypatch.setattr("codeplugger.backends.radiofoundry.SIBLING_DEFAULT", root)
    assert radiofoundry_root() == root


def test_root_comes_from_the_environment(tmp_path: Path, monkeypatch) -> None:
    root = _checkout(tmp_path)
    monkeypatch.setenv("RFOUNDRY_ROOT", str(root))
    assert radiofoundry_root() == root


def test_root_explicit_argument_wins(tmp_path: Path, monkeypatch) -> None:
    root = _checkout(tmp_path)
    monkeypatch.setenv("RFOUNDRY_ROOT", str(tmp_path / "nope"))
    assert radiofoundry_root(root) == root


def test_missing_checkout_says_how_to_point_at_one(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("RFOUNDRY_ROOT", raising=False)
    monkeypatch.setattr(
        "codeplugger.backends.radiofoundry.SIBLING_DEFAULT", tmp_path / "no-sibling"
    )
    with pytest.raises(RadioFoundryError, match="RFOUNDRY_ROOT"):
        radiofoundry_root(tmp_path / "absent")


# -- the session shim refuses hardware ------------------------------------


def test_conversion_session_refuses_to_touch_the_radio(tmp_path: Path) -> None:
    """Transport belongs to CPS. dmrconf encodes; it does not get the cable."""

    from codeplugger.backends.radiofoundry import _PortSession

    session = _PortSession(tmp_path, "dmrconf")
    with pytest.raises(RadioFoundryError, match="owns the transport"):
        session.dmr("read", "--bin", "x.bin", radio=True)


# -- the upstream cleanup trap -------------------------------------------


def test_conversion_disables_upstream_group_list_cleanup(tmp_path: Path) -> None:
    """clean_group_lists() corrupts a block-sequence groupLists and must stay off.

    Against qdmr 0.15.1 output it rewrites the key to "groupLists: []" while
    leaving the entries indented beneath it, dropping every list and producing
    YAML qdmr rejects with "end of map not found" -- while reporting "0 -> 0".
    """

    root = _checkout(tmp_path)
    cps = RadioFoundryCps(root=root)
    seen: dict = {}
    export = tmp_path / "codeplug.yaml"
    export.write_text(EXPORT)

    class FakePort:
        @staticmethod
        def convert_for_rfoundry(sess, src, driver, cleanup=True):
            seen["cleanup"] = cleanup
            dfu = tmp_path / "out.dfu"
            dfu.write_bytes(b"\x00")
            encoded = tmp_path / "out.yaml"
            encoded.write_text(ENCODED)
            return str(dfu), str(encoded), {"contacts": (9, 9)}

        @staticmethod
        def parse_dfuse(_data):
            return []

        @staticmethod
        def dfu_image(_targets):
            return bytearray(b"\xff" * 16), []

    # The wrapper is a frozen dataclass, so shadow the method past __setattr__.
    object.__setattr__(cps, "_codeplug_port", lambda: FakePort())
    cps.build_image(export, _target(), tmp_path / "work")

    assert seen["cleanup"] is False


# -- what the encoder drops -----------------------------------------------

# The export as codeplugger writes it: list items start in column zero.
EXPORT = """\
contacts:
- dmr:
    id: cont1
    name: FAMILY
    type: GroupCall
    number: 99
channels:
- fm:
    id: ch1
    name: FAM ALL
- dmr:
    id: ch2
    name: DMR FAM T2
    timeSlot: TS2
    groupList: grp1
    contact: cont1
"""

# What dmrconf decodes from a faithful image, tags and flow style included.
ENCODED = """\
contacts:
  - dmr: {id: cont1, name: FAMILY, type: GroupCall, number: 99, openGD77: {timeSlotOverride: None}}
channels:
  - fm:
      id: ch1
      name: FAM ALL
      squelch: !default ""
  - dmr:
      id: ch2
      name: DMR FAM T2
      timeSlot: TS2
      groupList: grp1
      contact: cont1
"""


def test_the_export_reaches_upstream_in_the_indentation_its_parser_reads() -> None:
    """Upstream takes a list whose items start in column zero for an empty one.

    Its two fix-ups then do nothing and report nothing, which is how an RT3S
    came to hold 9 of 38 TX contacts behind a clean verify.
    """

    styled = qdmr_style(EXPORT)

    assert yaml.safe_load(styled) == yaml.safe_load(EXPORT)
    lines = styled.splitlines()
    assert "  - dmr:" in lines and "      name: DMR FAM T2" in lines
    assert not any(line.startswith("- ") for line in lines)


def test_a_faithful_encoding_has_no_losses() -> None:
    assert conversion_losses(EXPORT, ENCODED) == []


def test_a_dropped_tx_contact_and_a_forced_timeslot_are_both_reported() -> None:
    """Both pass a read-back verify, because the image itself carries them."""

    encoded = ENCODED.replace("      contact: cont1\n", "").replace(
        "timeSlotOverride: None", "timeSlotOverride: TS1"
    )

    losses = conversion_losses(EXPORT, encoded)

    assert len(losses) == 2
    assert "channel 'DMR FAM T2' lost its TX contact (99)" in losses
    assert any("'FAMILY' has timeslot override TS1" in loss for loss in losses)


def test_an_image_that_lost_a_tx_contact_is_refused_before_the_write(
    tmp_path: Path,
) -> None:
    root = _checkout(tmp_path)
    store = ArtifactStore(tmp_path, "retevis_rt3s_radiofoundry", "bench")
    cps = RadioFoundryCps(root=root, artifact_store=store)
    export = tmp_path / "codeplug.yaml"
    export.write_text(EXPORT)
    seen: dict = {}

    class FakePort:
        @staticmethod
        def convert_for_rfoundry(sess, src, driver, cleanup=True):
            seen["source"] = Path(src).read_text()
            encoded = tmp_path / "out.yaml"
            encoded.write_text(ENCODED.replace("      contact: cont1\n", ""))
            return str(tmp_path / "out.dfu"), str(encoded), {"contacts": (0, 0)}

    object.__setattr__(cps, "_codeplug_port", lambda: FakePort())

    with pytest.raises(RadioFoundryError, match="'DMR FAM T2' lost its TX contact"):
        cps.build_image(export, _target(), tmp_path / "work")

    assert "  - dmr:" in seen["source"].splitlines()
    assert not (tmp_path / "work" / "rfoundry-codeplug.img").exists()
    record = json.loads(store.log_path.read_text().splitlines()[-1])
    assert (record["operation"], record["status"]) == ("encode", "failure")


def test_tool_modules_register_under_their_import_name(tmp_path: Path) -> None:
    """codeplug_port imports cps_client lazily, so a path-only load fails later."""

    import sys

    root = _checkout(tmp_path)
    (root / "tools" / "cps_client.py").write_text("MARKER = 'cps'\n")
    sys.modules.pop("cps_client", None)
    try:
        module = RadioFoundryCps(root=root)._load_tool("cps_client")
        assert module.MARKER == "cps"
        assert sys.modules["cps_client"] is module
    finally:
        sys.modules.pop("cps_client", None)


# -- block size ----------------------------------------------------------


def test_block_is_absent_unless_the_capabilities_ask_for_it() -> None:
    """cps_client already defaults to 32 everywhere, so declaring 32 is noise."""

    assert _target().block is None


def test_a_declared_block_reaches_the_command_line(tmp_path: Path, monkeypatch) -> None:
    caps = {
        "id": "slow_cable_radio",
        "radiofoundry_cps": {"dmrconf_radio_key": "openuv380", "block": 16},
    }
    target = RadioFoundryTarget.from_capabilities(caps)
    assert target.block == 16

    calls: list[list[str]] = []
    root = _checkout(tmp_path)
    cps = RadioFoundryCps(root=root, port="/dev/cu.usbmodem1", python="python3")
    monkeypatch.setattr(
        "codeplugger.backends.radiofoundry.subprocess.run",
        _fake_run(calls, {"info": INFO}),
    )
    cps.info(target)

    command = calls[0]
    assert command[command.index("--block") + 1] == "16"
    assert command.index("--block") < command.index("info")


# -- write retry ---------------------------------------------------------


SERIAL_FAULT = (
    "serial.serialutil.SerialException: device reports readiness to read "
    "but returned no data"
)


def test_write_retries_a_serial_fault_upstream_cannot_catch(
    tmp_path: Path, monkeypatch
) -> None:
    """write_sector(retries=2) excepts only CpsError, so this one escapes it."""

    root = _checkout(tmp_path)
    image = tmp_path / "codeplug.img"
    image.write_bytes(b"\x00" * 16)
    cps = RadioFoundryCps(root=root, port="/dev/cu.usbmodem1", python="python3")

    attempts = {"n": 0}

    def flaky(command: list[str], **_: object) -> object:
        attempts["n"] += 1
        if attempts["n"] < 3:
            return type(
                "Result", (), {"returncode": 1, "stdout": "", "stderr": SERIAL_FAULT}
            )()
        return type(
            "Result", (), {"returncode": 0, "stdout": "wrote 9 sectors\n", "stderr": ""}
        )()

    monkeypatch.setattr("codeplugger.backends.radiofoundry.subprocess.run", flaky)
    monkeypatch.setattr("codeplugger.backends.radiofoundry.time.sleep", lambda _: None)

    out = cps._write_image(_target(), image)
    assert "wrote 9 sectors" in out
    assert attempts["n"] == 3


def test_write_does_not_retry_a_refusal_from_the_radio(
    tmp_path: Path, monkeypatch
) -> None:
    """A CpsError means the radio said no; upstream already retried it."""

    root = _checkout(tmp_path)
    image = tmp_path / "codeplug.img"
    image.write_bytes(b"\x00" * 16)
    cps = RadioFoundryCps(root=root, port="/dev/cu.usbmodem1", python="python3")

    attempts = {"n": 0}

    def refused(command: list[str], **_: object) -> object:
        attempts["n"] += 1
        return type(
            "Result",
            (),
            {"returncode": 1, "stdout": "", "stderr": "CpsError: radio refused"},
        )()

    monkeypatch.setattr("codeplugger.backends.radiofoundry.subprocess.run", refused)
    monkeypatch.setattr("codeplugger.backends.radiofoundry.time.sleep", lambda _: None)

    with pytest.raises(RadioFoundryError, match="refused"):
        cps._write_image(_target(), image)
    assert attempts["n"] == 1


def test_write_gives_up_and_says_the_radio_is_intact(
    tmp_path: Path, monkeypatch
) -> None:
    root = _checkout(tmp_path)
    image = tmp_path / "codeplug.img"
    image.write_bytes(b"\x00" * 16)
    cps = RadioFoundryCps(root=root, port="/dev/cu.usbmodem1", python="python3")

    def always_faults(command: list[str], **_: object) -> object:
        return type(
            "Result", (), {"returncode": 1, "stdout": "", "stderr": SERIAL_FAULT}
        )()

    monkeypatch.setattr(
        "codeplugger.backends.radiofoundry.subprocess.run", always_faults
    )
    monkeypatch.setattr("codeplugger.backends.radiofoundry.time.sleep", lambda _: None)

    with pytest.raises(RadioFoundryError, match="backup is on disk"):
        cps._write_image(_target(), image)



# -- semantic verify -----------------------------------------------------


class _FakePort:
    """Just enough of codeplug_port for verify_semantic."""

    @staticmethod
    def parse_dfuse(data: bytes) -> list[str]:
        return ["target"]

    @staticmethod
    def image_to_dfu(targets: list[str], image: bytearray) -> list[str]:
        return targets

    @staticmethod
    def build_dfuse(targets: list[str]) -> bytes:
        return b"DfuSe"

    @staticmethod
    def codeplug_summary(text: str) -> dict:
        counts = {}
        for line in text.splitlines():
            key, _, value = line.partition("=")
            if value:
                counts[key.strip()] = int(value)
        return {"counts": counts}

    @staticmethod
    def compare_counts(want: dict, got: dict) -> list[str]:
        return [
            f"{key}: want {want[key]}, got {got.get(key)}"
            for key in want
            if want[key] != got.get(key)
        ]


def _semantic_fixture(tmp_path: Path, monkeypatch, decoded: str):
    root = _checkout(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    dfu = work / "codeplug.dfu"
    dfu.write_bytes(b"DfuSe")
    expected = work / "codeplug.yaml"
    expected.write_text("channels=279\nzones=30\ncontacts=23\ngroupLists=5\n")
    read_back = tmp_path / "readback.bin"
    read_back.write_bytes(b"\xff" * 32)

    monkeypatch.setattr(
        RadioFoundryCps, "_codeplug_port", lambda self: _FakePort()
    )

    def fake_decode(command: list[str], **_: object) -> object:
        Path(command[-1]).write_text(decoded)
        return type("Result", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(
        "codeplugger.backends.radiofoundry.subprocess.run", fake_decode
    )
    cps = RadioFoundryCps(root=root, port="/dev/cu.usbmodem1", python="python3")
    return cps, dfu, expected, read_back, work


def test_semantic_verify_passes_when_the_decode_is_identical(
    tmp_path: Path, monkeypatch
) -> None:
    """The DM-1701 write that byte-compare called wrong, and was not."""

    cps, dfu, expected, read_back, work = _semantic_fixture(
        tmp_path,
        monkeypatch,
        "channels=279\nzones=30\ncontacts=23\ngroupLists=5\n",
    )
    ok, detail = cps.verify_semantic(
        _target(),
        dfu=dfu,
        expected_yaml=expected,
        read_back=read_back,
        work_dir=work,
    )
    assert ok
    assert "identical" in detail
    assert "channels=279" in detail


def test_semantic_verify_fails_on_a_missing_zone(
    tmp_path: Path, monkeypatch
) -> None:
    cps, dfu, expected, read_back, work = _semantic_fixture(
        tmp_path,
        monkeypatch,
        "channels=279\nzones=29\ncontacts=23\ngroupLists=5\n",
    )
    ok, detail = cps.verify_semantic(
        _target(),
        dfu=dfu,
        expected_yaml=expected,
        read_back=read_back,
        work_dir=work,
    )
    assert not ok
    assert "zones: want 30, got 29" in detail


def test_semantic_verify_accepts_matching_counts_with_different_text(
    tmp_path: Path, monkeypatch
) -> None:
    cps, dfu, expected, read_back, work = _semantic_fixture(
        tmp_path,
        monkeypatch,
        "channels=279\nzones=30\ncontacts=23\ngroupLists=5\n# trailing\n",
    )
    ok, detail = cps.verify_semantic(
        _target(),
        dfu=dfu,
        expected_yaml=expected,
        read_back=read_back,
        work_dir=work,
    )
    assert ok
    assert "not identical" in detail

