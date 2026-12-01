from __future__ import annotations

from pathlib import Path

import pytest

from codeplugger.artifacts import ArtifactStore
from codeplugger.backends.dmrconf import Dmrconf, DmrconfError, device_name


def _fake_run(calls: list[list[str]], stdout_by_command: dict[str, str]):
    def fake_run(command: list[str], **_: object) -> object:
        calls.append(command)
        stdout = stdout_by_command.get(command[1], "")
        return type(
            "Result", (), {"returncode": 0, "stdout": stdout, "stderr": ""}
        )()

    return fake_run


def test_write_verifies_detects_backs_up_then_writes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(
        "codeplugger.backends.dmrconf.subprocess.run",
        _fake_run(calls, {"detect": "Found: DM-32UV\n", "write": "done\n"}),
    )
    backup = tmp_path / "pre_write.bin"
    read_back = tmp_path / "post_write.bin"

    output = Dmrconf().write(
        Path("codeplug.yaml"),
        radio_key="dm32uv",
        backup=backup,
        read_back=read_back,
        confirm=True,
    )

    assert output == "done\n"
    assert calls == [
        ["dmrconf", "verify", "--yaml", "--radio=dm32uv", "codeplug.yaml"],
        ["dmrconf", "detect"],
        ["dmrconf", "read", "--bin", str(backup)],
        ["dmrconf", "write", "--yaml", "codeplug.yaml"],
        ["dmrconf", "read", "--bin", str(read_back)],
    ]


def test_write_refuses_to_overwrite_an_earlier_session(tmp_path: Path) -> None:
    backup = tmp_path / "pre_write.bin"
    backup.write_bytes(b"earlier session")

    with pytest.raises(DmrconfError, match="already exists"):
        Dmrconf().write(
            Path("codeplug.yaml"),
            radio_key="dm32uv",
            backup=backup,
            read_back=tmp_path / "post_write.bin",
            confirm=True,
        )


def test_device_names_the_port_on_every_radio_command_but_verify(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # macOS enumerates one radio as cu.* and tty.*, and qdmr refuses to pick.
    calls: list[list[str]] = []
    monkeypatch.setattr(
        "codeplugger.backends.dmrconf.subprocess.run",
        _fake_run(calls, {"detect": "Found: DM-32UV\n"}),
    )
    backup = tmp_path / "pre_write.bin"
    read_back = tmp_path / "post_write.bin"

    Dmrconf(device="cu.usbmodem21101").write(
        Path("codeplug.yaml"),
        radio_key="dm32uv",
        backup=backup,
        read_back=read_back,
        confirm=True,
    )

    assert calls == [
        ["dmrconf", "verify", "--yaml", "--radio=dm32uv", "codeplug.yaml"],
        ["dmrconf", "detect", "--device=cu.usbmodem21101"],
        ["dmrconf", "read", "--bin", "--device=cu.usbmodem21101", str(backup)],
        ["dmrconf", "write", "--yaml", "--device=cu.usbmodem21101", "codeplug.yaml"],
        ["dmrconf", "read", "--bin", "--device=cu.usbmodem21101", str(read_back)],
    ]


def test_device_name_strips_the_dev_prefix_qdmr_never_matches() -> None:
    assert device_name("/dev/cu.usbmodem21101") == "cu.usbmodem21101"
    assert device_name("ttyACM0") == "ttyACM0"


def test_read_back_retries_while_the_radio_reboots(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Open firmware reboots on the closing control command and drops off USB."""

    calls: list[list[str]] = []
    reads_after_write = {"n": 0}

    def fake_run(command: list[str], **_: object) -> object:
        calls.append(command)
        if command[1] == "detect":
            return type("R", (), {"returncode": 0, "stdout": "Found: DM-32UV\n", "stderr": ""})()
        if command[1] == "read" and any(c[1] == "write" for c in calls):
            reads_after_write["n"] += 1
            if reads_after_write["n"] < 3:
                return type(
                    "R", (), {"returncode": 255, "stdout": "", "stderr": "Device not configured"}
                )()
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr("codeplugger.backends.dmrconf.subprocess.run", fake_run)
    monkeypatch.setattr("codeplugger.backends.dmrconf.time.sleep", lambda _: None)

    Dmrconf().write(
        Path("codeplug.yaml"),
        radio_key="dm32uv",
        backup=tmp_path / "pre_write.bin",
        read_back=tmp_path / "post_write.bin",
        confirm=True,
    )

    assert [c[1] for c in calls] == [
        "verify", "detect", "read", "write", "read", "read", "read"
    ]


def test_write_backs_up_only_after_the_identity_gate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A full device read is slow; never spend one on the wrong radio."""

    calls: list[list[str]] = []
    monkeypatch.setattr(
        "codeplugger.backends.dmrconf.subprocess.run",
        _fake_run(calls, {"detect": "Found: OpenGD77\n"}),
    )

    with pytest.raises(DmrconfError, match="refusing to write"):
        Dmrconf().write(
            Path("codeplug.yaml"),
            radio_key="dm32uv",
            backup=tmp_path / "pre_write.bin",
            read_back=tmp_path / "post_write.bin",
            confirm=True,
        )

    assert [command[1] for command in calls] == ["verify", "detect"]


def test_write_refuses_without_confirm(tmp_path: Path) -> None:
    with pytest.raises(DmrconfError, match="confirm=True"):
        Dmrconf().write(
            Path("codeplug.yaml"),
            radio_key="dm32uv",
            backup=tmp_path / "pre_write.bin",
            read_back=tmp_path / "post_write.bin",
        )


def test_write_refuses_mismatched_radio(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(
        "codeplugger.backends.dmrconf.subprocess.run",
        _fake_run(calls, {"detect": "Found: OpenGD77\n"}),
    )

    with pytest.raises(DmrconfError, match="refusing to write"):
        Dmrconf().write(
            Path("codeplug.yaml"),
            radio_key="dm32uv",
            backup=tmp_path / "pre_write.bin",
            read_back=tmp_path / "post_write.bin",
            confirm=True,
        )

    assert ["dmrconf", "write", "--yaml", "codeplug.yaml"] not in calls


def test_write_refuses_unknown_radio_key(tmp_path: Path) -> None:
    with pytest.raises(DmrconfError, match="no known device name"):
        Dmrconf().write(
            Path("codeplug.yaml"),
            radio_key="unknownradio",
            backup=tmp_path / "pre_write.bin",
            read_back=tmp_path / "post_write.bin",
            confirm=True,
        )


def test_write_openuv380_verifies_under_opengd77_standin(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # qdmr 0.15.1 segfaults on `verify --radio=openuv380` (no-device radio
    # construction dereferences the device handle), so verification runs
    # under the limit-identical opengd77 key while detect/write still gate
    # on the real device name.
    calls: list[list[str]] = []
    monkeypatch.setattr(
        "codeplugger.backends.dmrconf.subprocess.run",
        _fake_run(calls, {"detect": "Found: Open MD-UV380\n", "write": "done\n"}),
    )

    output = Dmrconf().write(
        Path("codeplug.yaml"),
        radio_key="openuv380",
        backup=tmp_path / "pre_write.bin",
        read_back=tmp_path / "post_write.bin",
        confirm=True,
    )

    assert output == "done\n"
    assert [command[1] for command in calls] == [
        "verify",
        "detect",
        "read",
        "write",
        "read",
    ]
    assert calls[0] == [
        "dmrconf",
        "verify",
        "--yaml",
        "--radio=opengd77",
        "codeplug.yaml",
    ]


def test_verify_failure_blocks_write(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[list[str]] = []

    def fake_run(command: list[str], **_: object) -> object:
        calls.append(command)
        if command[1] == "verify":
            return type(
                "Result",
                (),
                {"returncode": 255, "stdout": "", "stderr": "ERROR: too many\n"},
            )()
        return type(
            "Result", (), {"returncode": 0, "stdout": "", "stderr": ""}
        )()

    monkeypatch.setattr(
        "codeplugger.backends.dmrconf.subprocess.run", fake_run
    )

    with pytest.raises(DmrconfError, match="too many"):
        Dmrconf().write(
            Path("codeplug.yaml"),
            radio_key="dm32uv",
            backup=tmp_path / "pre_write.bin",
            read_back=tmp_path / "post_write.bin",
            confirm=True,
        )

    assert len(calls) == 1


def test_detect_requires_found_line(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "codeplugger.backends.dmrconf.subprocess.run",
        _fake_run([], {"detect": "no radios here\n"}),
    )

    with pytest.raises(DmrconfError, match="no radio"):
        Dmrconf().detect()


def test_operations_are_audited(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        "codeplugger.backends.dmrconf.subprocess.run",
        _fake_run([], {"detect": "Found: DM-32UV\n"}),
    )
    store = ArtifactStore(tmp_path / "profiles", "baofeng_dm32", "dm32_01")

    Dmrconf(artifact_store=store).write(
        tmp_path / "codeplug.yaml",
        radio_key="dm32uv",
        backup=tmp_path / "pre_write.bin",
        read_back=tmp_path / "post_write.bin",
        confirm=True,
    )

    log = store.log_path.read_text(encoding="utf-8")
    assert '"operation": "verify"' in log
    assert '"operation": "detect"' in log
    assert '"operation": "read"' in log
    assert '"operation": "write"' in log
    assert '"status": "success"' in log
