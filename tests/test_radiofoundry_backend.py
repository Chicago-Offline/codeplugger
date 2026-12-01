from __future__ import annotations

import json
from pathlib import Path

import pytest

from codeplugger.backends.radiofoundry import (
    RadioFoundryCps,
    RadioFoundryError,
    RadioFoundryTarget,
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


def test_offset_and_board_reach_the_command_line(tmp_path: Path) -> None:
    calls: list[list[str]] = []
    root = _checkout(tmp_path)
    cps = RadioFoundryCps(root=root, port="/dev/cu.usbmodem1", python="python3")
    import codeplugger.backends.radiofoundry as module

    module.subprocess.run = _fake_run(calls, {"info": INFO})  # type: ignore[assignment]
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

    class FakePort:
        @staticmethod
        def convert_for_rfoundry(sess, src, driver, cleanup=True):
            seen["cleanup"] = cleanup
            dfu = tmp_path / "out.dfu"
            dfu.write_bytes(b"\x00")
            return str(dfu), str(tmp_path / "out.yaml"), {"contacts": (9, 9)}

        @staticmethod
        def parse_dfuse(_data):
            return []

        @staticmethod
        def dfu_image(_targets):
            return bytearray(b"\xff" * 16), []

    # The wrapper is a frozen dataclass, so shadow the method past __setattr__.
    object.__setattr__(cps, "_codeplug_port", lambda: FakePort())
    cps.build_image(tmp_path / "codeplug.yaml", _target(), tmp_path / "work")

    assert seen["cleanup"] is False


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
