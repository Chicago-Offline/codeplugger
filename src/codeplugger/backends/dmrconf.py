"""Invoke qdmr's GPL-licensed ``dmrconf`` CLI as a programming backend.

Semantics verified against qdmr @ ``e84d4b3a`` (dmrconf 0.15.1):

- ``detect`` prints ``Found: <radio name>`` for the connected radio
  (``cli/detect.cc``).
- ``write`` runs the radio's limit checks but only *logs* critical issues;
  its ``verified`` flag is never cleared, so it uploads anyway
  (``cli/writecodeplug.cc``). The explicit ``verify`` gate in
  :meth:`Dmrconf.write` is therefore load-bearing, not belt-and-braces.
- ``write`` auto-detects the radio model; this wrapper never passes
  ``--radio`` to a device write, so a mismatched codeplug cannot be forced
  onto a misdetected radio. Instead the detected name must equal the
  expected name for the target radio key.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import subprocess
import time
from typing import Sequence

from ..artifacts import ArtifactStore

# dmrconf radio keys mapped to the device names `detect` reports. These are
# the radio classes' display names (e.g. `_name` in qdmr's lib/openuv380.cc),
# which are NOT always the names `--list-radios` prints: `--list-radios`
# shows RadioInfo names ("OpenMDUV380") while `detect` prints the display
# name ("Open MD-UV380"). Values here were captured from real `detect` runs.
RADIO_NAMES = {
    # Captured 2026-10-08 from a real `dmrconf detect` run against Eric's
    # radio (eam_dm1701_01). Note this is the qdmr display name `_name` from
    # lib/dm1701.cc, NOT the short `--list-radios` label "DM-1701". The
    # Retevis RT84 is the same hardware and qdmr carries it as alias key
    # `rt84`; its detected name is unverified here, so it gets no entry.
    #
    # Detect on this radio talks to the TyT DFU interface (USB 0483:df11,
    # descriptor "Digital Radio in USB mode"), not a serial port. The call
    # prints the Found: line and exit 0, then emits three benign teardown
    # errors from lib/dfu_libusb.cc ("Cannot get status: Pipe error",
    # "Cannot write to device", "Cannot leave DFU mode"). Reproduced twice;
    # the radio stays enumerated and usable afterwards. Do not treat those
    # lines as a detect failure -- `detect()` only parses the Found: prefix.
    "dm1701": "Baofeng DM-1701",
    "dm32uv": "DM-32UV",
    # OpenGD77 firmware on TYT MD-UV380 hardware (Retevis RT3S included).
    "openuv380": "Open MD-UV380",
}

# Radio keys whose headless `verify` is broken and must run under a stand-in
# key with identical limits. `verify --radio=openuv380` segfaults in qdmr
# 0.15.1: cli/verify.cc constructs the radio object without a device, and
# OpenUV380's constructor dereferences it (`device->extendedCallsignDB()`,
# lib/openuv380.cc). Verifying as `opengd77` is exactly equivalent because
# both radios return the one shared OpenGD77Limits singleton from
# OpenGD77Base::limits() (lib/opengd77base.cc). `detect`/`write` are
# unaffected: they talk to a real device. Reproduced 2026-09-23 on a
# minimal codeplug with dmrconf 0.15.1 (Homebrew).
VERIFY_RADIO_KEYS = {
    "openuv380": "opengd77",
}

# Open-firmware radios reboot on dmrconf's closing `C 6 0` and drop off USB for
# a few seconds (RadioFoundry DM-1701, bench 2026-11-30: the read-back failed
# with "Device not configured" and succeeded by hand moments later).
READ_BACK_ATTEMPTS = 6
READ_BACK_DELAY_S = 3.0


class DmrconfError(RuntimeError):
    """Raised when dmrconf cannot complete an operation."""


def _format_args(path: Path) -> list[str]:
    """Force the file format explicitly instead of trusting extensions."""

    if path.suffix in (".yaml", ".yml"):
        return ["--yaml"]
    if path.suffix in (".conf", ".csv"):
        return ["--csv"]
    return ["--bin"]


def device_name(port: str) -> str:
    """Turn an operator-facing port into the handle dmrconf matches on.

    qdmr compares ``--device`` against ``QSerialPortInfo::portName()``, which
    is the node name without ``/dev/`` (``cu.usbmodem21101``, ``ttyACM0``);
    the full path never matches. On macOS the same radio enumerates as both
    ``cu.`` and ``tty.`` nodes and auto-detection refuses to pick, so the
    device has to be named for every open-firmware radio there.
    """

    return port.removeprefix("/dev/")


@dataclass(frozen=True)
class Dmrconf:
    """Safe command wrapper for a dmrconf executable."""

    executable: Path | str = "dmrconf"
    artifact_store: ArtifactStore | None = None
    device: str | None = None

    def _device_args(self) -> list[str]:
        return [f"--device={self.device}"] if self.device else []

    def _run(self, args: Sequence[str], *, artifacts: Sequence[Path] = ()) -> str:
        command = [str(self.executable), *args]
        try:
            result = subprocess.run(
                command,
                check=False,
                capture_output=True,
                text=True,
            )
        except OSError as exc:
            if self.artifact_store is not None:
                self.artifact_store.record(
                    args[0], "failure", command=command, artifacts=artifacts, detail=str(exc)
                )
            raise DmrconfError(f"could not run dmrconf: {exc}") from exc
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip()
            if self.artifact_store is not None:
                self.artifact_store.record(
                    args[0], "failure", command=command, artifacts=artifacts, detail=detail
                )
            raise DmrconfError(
                f"dmrconf {' '.join(args)} failed ({result.returncode})"
                + (f": {detail}" if detail else "")
            )
        if self.artifact_store is not None:
            self.artifact_store.record(
                args[0], "success", command=command, artifacts=artifacts
            )
        return result.stdout

    def detect(self) -> str:
        """Return the detected radio name from a read-only liveness check."""

        output = self._run(["detect", *self._device_args()])
        for line in output.splitlines():
            if line.startswith("Found: "):
                return line.removeprefix("Found: ").strip()
        raise DmrconfError(f"dmrconf detect reported no radio: {output.strip()}")

    def verify(self, codeplug: Path, *, radio_key: str) -> str:
        """Verify a codeplug file against a radio's limits without hardware.

        Keys in :data:`VERIFY_RADIO_KEYS` are verified under their stand-in
        key; see that table for why the substitution is limit-preserving.
        """

        args = [
            "verify",
            *_format_args(codeplug),
            f"--radio={VERIFY_RADIO_KEYS.get(radio_key, radio_key)}",
            str(codeplug),
        ]
        return self._run(args, artifacts=(codeplug,))

    def read(self, output: Path) -> str:
        """Read the connected radio's codeplug into ``output``."""

        args = ["read", *_format_args(output), *self._device_args(), str(output)]
        return self._run(args, artifacts=(output,))

    def write(
        self,
        codeplug: Path,
        *,
        radio_key: str,
        backup: Path,
        read_back: Path,
        expected_name: str | None = None,
        confirm: bool = False,
        verify_first: bool = True,
        init_codeplug: bool = False,
    ) -> str:
        """Write a codeplug, requiring an explicit caller safety token.

        Gates, in order: ``confirm=True``; a headless ``verify`` against
        ``radio_key`` (dmrconf's own write-time check does not abort, see
        module docstring); ``detect`` must report the expected device name;
        and a full ``read`` into ``backup`` before anything is overwritten.
        Neither ``backup`` nor ``read_back`` may already exist, so one
        session cannot destroy the record of an earlier one.

        ``read_back`` is an archived post-write image, not a verification:
        dmrconf takes YAML in and gives a device image back, so there is
        nothing to diff it against the way the CHIRP backend can. It proves
        the radio still reads after the write and gives a recovery and audit
        artifact; it does not prove the write was correct.
        """

        if not confirm:
            raise DmrconfError("refusing to write without confirm=True")
        if expected_name is None:
            expected_name = RADIO_NAMES.get(radio_key)
        if expected_name is None:
            raise DmrconfError(
                f"no known device name for radio key '{radio_key}'; "
                "pass expected_name explicitly"
            )
        for label, path in (("backup", backup), ("read_back", read_back)):
            if path.exists():
                raise DmrconfError(f"{label} path '{path}' already exists")
        if verify_first:
            self.verify(codeplug, radio_key=radio_key)
        detected = self.detect()
        if detected != expected_name:
            raise DmrconfError(
                f"connected radio is '{detected}', expected '{expected_name}'; "
                "refusing to write"
            )
        # After the identity gate, so a long read is never spent on the wrong radio.
        self.read(backup)
        args = ["write", *_format_args(codeplug), *self._device_args()]
        if init_codeplug:
            args.append("--init-codeplug")
        args.append(str(codeplug))
        output = self._run(args, artifacts=(codeplug,))
        for attempt in range(1, READ_BACK_ATTEMPTS + 1):
            try:
                self.read(read_back)
                break
            except DmrconfError:
                if attempt == READ_BACK_ATTEMPTS:
                    raise
                time.sleep(READ_BACK_DELAY_S)
        return output
