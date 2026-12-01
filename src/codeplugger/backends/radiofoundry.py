"""Program RadioFoundry-firmware radios through RadioFoundry's own CPS tools.

RadioFoundry is a replacement firmware for several MD-UV380-class radios (the
Baofeng DM-1701, the Baofeng DM-32UV, the Retevis RT3S). It speaks a CPS
protocol of its own, specified in the RadioFoundry checkout as
`cps-protocol.md` and implemented there by `tools/cps_client.py`.

Why this backend exists when :mod:`.dmrconf` already writes these radios:

* The DM-32UV on RadioFoundry is only reachable this way. Its flash is mapped
  at a `0x700000` offset on the wire, which dmrconf does not know about.
* dmrconf's transport is unreliable against RadioFoundry. The radio reboots
  and drops USB for several seconds when a session closes, so a cold read
  fails with `Device not configured` and only succeeds on a later try. The
  retry loop below is load-bearing, not a nicety.
* `cps_client verify` compares the radio against an image byte for byte.
  dmrconf has no equivalent, and a DM-family write is only real if a read-back
  says so.

What this backend deliberately does *not* do is render YAML into an image.
That stays with dmrconf, because qdmr's encoder is the only thing that
understands the export format, and because RadioFoundry's own
`tools/codeplug_port.py` already wraps that encoder with the fixups it needs:
the encoder silently drops the TX contact on every DMR channel, and writes a
timeslot override the firmware then honours. Reimplementing either here would
leave two copies of a format upstream keeps changing, so the upstream module is
imported and called instead.
"""

from __future__ import annotations

from dataclasses import dataclass
import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any, Mapping, Sequence

from ..artifacts import ArtifactStore


class RadioFoundryError(RuntimeError):
    """Raised when a RadioFoundry CPS operation cannot complete."""


# The radio reboots and re-enumerates when a CPS or dmrconf session closes; on
# macOS the tty node disappears for roughly five seconds. Measured against a
# DM-1701 (firmware git 62db1bae): the first read after a write failed every
# time, a later one succeeded every time.
READ_ATTEMPTS = 6
READ_DELAY_S = 3.0

#: Environment variable naming the RadioFoundry checkout.
ROOT_ENV = "RFOUNDRY_ROOT"

#: Last-resort guess: a RadioFoundry checkout sitting beside this one.
SIBLING_DEFAULT = Path(__file__).resolve().parents[3].parent / "RadioFoundry"

#: Flash regions to move. `codeplug` is the pair of ranges holding channels,
#: zones, contacts and group lists, and leaves calibration and the radio's own
#: settings alone -- the conservative choice for a codeplug write.
DEFAULT_REGIONS = "codeplug"


def radiofoundry_root(explicit: Path | str | None = None) -> Path:
    """Locate the RadioFoundry checkout, or say how to point at one.

    There is no sensible default: RadioFoundry is a firmware project checked
    out wherever its operator keeps source, so the path has to be supplied.
    Resolution order is the explicit argument, then `$RFOUNDRY_ROOT`, then a
    sibling of this checkout -- the same "sibling directories" convention
    :mod:`..catalog` uses for profile sources.
    """

    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit).expanduser())
    from_env = os.environ.get(ROOT_ENV)
    if from_env:
        candidates.append(Path(from_env).expanduser())
    candidates.append(SIBLING_DEFAULT)

    for candidate in candidates:
        if (candidate / "tools" / "cps_client.py").is_file():
            return candidate

    tried = ", ".join(str(candidate) for candidate in candidates)
    raise RadioFoundryError(
        "could not find a RadioFoundry checkout containing tools/cps_client.py; "
        f"set {ROOT_ENV} or pass --rfoundry-root (tried: {tried})"
    )


def _interpreter(root: Path) -> str:
    """Prefer the checkout's virtualenv, which is where its deps are installed."""

    venv = root / ".venv" / "bin" / "python"
    return str(venv) if venv.is_file() else sys.executable


@dataclass(frozen=True)
class RadioFoundryTarget:
    """The `radiofoundry_cps` block of a capabilities file.

    `dmrconf_radio_key` is the qdmr driver used for the YAML-to-image leg
    only. It is not what talks to the radio, so a driver whose *transport* is
    broken for this firmware is still fine here.
    """

    dmrconf_radio_key: str
    regions: str = DEFAULT_REGIONS
    offset: int = 0
    board: str | None = None
    model: str | None = None

    @classmethod
    def from_capabilities(
        cls, capabilities: Mapping[str, Any]
    ) -> "RadioFoundryTarget":
        try:
            block = capabilities["radiofoundry_cps"]
        except KeyError as exc:
            raise RadioFoundryError(
                f"'{capabilities.get('id', '?')}' declares no 'radiofoundry_cps' block"
            ) from exc
        offset = block.get("offset", 0)
        if isinstance(offset, str):
            offset = int(offset, 0)
        return cls(
            dmrconf_radio_key=str(block["dmrconf_radio_key"]),
            regions=str(block.get("regions", DEFAULT_REGIONS)),
            offset=int(offset),
            board=(str(block["board"]) if block.get("board") else None),
            model=(str(block["model"]) if block.get("model") else None),
        )


class _PortSession:
    """The three-method session object `tools/codeplug_port.py` expects.

    Upstream's own sessions are migration drivers that own a terminal and a
    radio. The conversion path only ever uses `say`/`path`/`dmr` with
    `radio=False`, so this supplies exactly that and refuses anything that
    would reach for hardware -- the transport belongs to CPS here, not dmrconf.
    """

    def __init__(self, work_dir: Path, dmrconf: Path | str) -> None:
        self.work_dir = work_dir
        self.dmrconf = str(dmrconf)
        self.log: list[str] = []

    def say(self, msg: str = "") -> None:
        text = str(msg).strip()
        if text:
            self.log.append(text)
            print(text, file=sys.stderr)

    def path(self, name: str) -> str:
        return str(self.work_dir / name)

    def dmr(
        self,
        *args: Any,
        radio: bool = False,
        check: bool = True,
        capture: bool = False,
    ) -> str:
        if radio:
            raise RadioFoundryError(
                "the conversion step asked dmrconf to talk to the radio; "
                "this backend owns the transport"
            )
        command = [self.dmrconf, *(str(arg) for arg in args)]
        result = subprocess.run(command, check=False, capture_output=True, text=True)
        if check and result.returncode != 0:
            detail = (result.stderr or result.stdout).strip()
            raise RadioFoundryError(
                f"dmrconf {' '.join(str(a) for a in args)} failed "
                f"({result.returncode})" + (f": {detail}" if detail else "")
            )
        return result.stdout


@dataclass(frozen=True)
class RadioFoundryCps:
    """Safe command wrapper around a RadioFoundry checkout's CPS tools."""

    root: Path
    artifact_store: ArtifactStore | None = None
    dmrconf: Path | str = "dmrconf"
    port: str | None = None
    python: Path | str | None = None

    # -- plumbing ---------------------------------------------------------

    @property
    def _client(self) -> Path:
        return self.root / "tools" / "cps_client.py"

    def _base(self, target: RadioFoundryTarget) -> list[str]:
        """Global flags, which cps_client requires *before* the subcommand."""

        python = str(self.python) if self.python else _interpreter(self.root)
        args = [python, str(self._client), "--regions", target.regions]
        if self.port:
            args += ["--port", self.port]
        if target.offset:
            args += ["--offset", hex(target.offset)]
        if target.board:
            args += ["--board", target.board]
        return args

    def _run(
        self,
        target: RadioFoundryTarget,
        args: Sequence[str],
        *,
        operation: str,
        artifacts: Sequence[Path] = (),
    ) -> str:
        command = [*self._base(target), *args]
        try:
            result = subprocess.run(
                command, check=False, capture_output=True, text=True
            )
        except OSError as exc:
            self._record(operation, "failure", command, artifacts, str(exc))
            raise RadioFoundryError(f"could not run cps_client: {exc}") from exc
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip()
            self._record(operation, "failure", command, artifacts, detail)
            raise RadioFoundryError(
                f"cps_client {operation} failed ({result.returncode})"
                + (f": {detail}" if detail else "")
            )
        self._record(operation, "success", command, artifacts)
        return result.stdout

    def _record(
        self,
        operation: str,
        outcome: str,
        command: Sequence[str],
        artifacts: Sequence[Path],
        detail: str | None = None,
    ) -> None:
        if self.artifact_store is None:
            return
        self.artifact_store.record(
            operation,
            outcome,
            command=list(command),
            artifacts=list(artifacts),
            detail=detail,
        )

    # -- operations -------------------------------------------------------

    def info(self, target: RadioFoundryTarget) -> dict[str, str]:
        """Read the radio's identity. The liveness gate before anything else."""

        out = self._run(target, ["info"], operation="info")
        fields: dict[str, str] = {}
        for line in out.splitlines():
            if "=" in line:
                key, _, value = line.partition("=")
                fields[key.strip()] = value.strip()
        if not fields:
            raise RadioFoundryError(f"could not parse cps_client info output: {out!r}")
        return fields

    def identify(self, target: RadioFoundryTarget) -> dict[str, str]:
        """info plus the capabilities file's model assertion, when it has one.

        Writing an MD-UV380-family image to the wrong board in the family is
        exactly the mistake that soft-bricks one, so the declared model is
        checked before a write rather than trusted.
        """

        fields = self.info(target)
        found = fields.get("model", "")
        if target.model and target.model.lower() not in found.lower():
            raise RadioFoundryError(
                f"radio reports model '{found}', but this radio entry expects "
                f"'{target.model}'; refusing to continue"
            )
        return fields

    def read(
        self,
        target: RadioFoundryTarget,
        output: Path,
        *,
        attempts: int = READ_ATTEMPTS,
        delay: float = READ_DELAY_S,
    ) -> str:
        """Read the configured regions, retrying across the post-session reboot.

        Both the pre-write backup and the post-write read-back come through
        here, so neither can be the one that skips the retry.
        """

        last: RadioFoundryError | None = None
        for attempt in range(1, max(1, attempts) + 1):
            try:
                return self._run(
                    target,
                    ["read", str(output)],
                    operation="read",
                    artifacts=(output,),
                )
            except RadioFoundryError as exc:
                last = exc
                if attempt < attempts:
                    print(
                        f"read attempt {attempt}/{attempts} failed, "
                        f"retrying in {delay:.0f}s: {exc}",
                        file=sys.stderr,
                    )
                    time.sleep(delay)
        raise RadioFoundryError(
            f"could not read the radio after {attempts} attempts: {last}"
        )

    def verify(self, target: RadioFoundryTarget, image: Path) -> str:
        """Compare the radio against the image byte for byte."""

        out = self._run(
            target, ["verify", str(image)], operation="verify", artifacts=(image,)
        )
        if "match" not in out:
            raise RadioFoundryError(f"the radio does not match the image: {out.strip()}")
        return out

    # -- conversion -------------------------------------------------------

    def _load_tool(self, name: str):
        """Load one of upstream's tool modules under its own import name.

        It has to be registered in :data:`sys.modules` under the plain name
        rather than merely executed, because `codeplug_port` imports
        `cps_client` lazily inside the function that needs it. Loading by
        path alone leaves that deferred import to fail later, at conversion
        time, with a bare ModuleNotFoundError.
        """

        if name in sys.modules:
            return sys.modules[name]
        path = self.root / "tools" / f"{name}.py"
        if not path.is_file():
            raise RadioFoundryError(f"no {name}.py in {self.root / 'tools'}")
        spec = importlib.util.spec_from_file_location(name, path)
        if spec is None or spec.loader is None:
            raise RadioFoundryError(f"could not load {path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        try:
            spec.loader.exec_module(module)
        except Exception:
            sys.modules.pop(name, None)
            raise
        return module

    def _codeplug_port(self):
        """Import upstream's conversion module straight out of the checkout."""

        self._load_tool("cps_client")
        return self._load_tool("codeplug_port")

    def build_image(
        self, export_path: Path, target: RadioFoundryTarget, work_dir: Path
    ) -> tuple[Path, dict[str, Any]]:
        """Turn exported qdmr YAML into the flat image the CPS wire wants.

        dmrconf encodes to DfuSe; cps_client addresses flash directly, so the
        DfuSe targets are flattened into an image whose file offset is the
        wire address. Upstream does both halves, including putting back the TX
        contacts its encoder drops, so both halves are called rather than
        copied.
        """

        work_dir.mkdir(parents=True, exist_ok=True)
        port = self._codeplug_port()
        session = _PortSession(work_dir, self.dmrconf)
        # cleanup=False on purpose. Upstream's clean_group_lists() prunes RX
        # group lists it considers redundant, but its text rewrite only
        # understands a flow-style "groupLists: []". Against the block
        # sequence qdmr 0.15.1 exports it rewrites the key to "groupLists: []"
        # and leaves the entries indented underneath, which both drops every
        # list and leaves YAML qdmr then refuses with "end of map not found".
        # Its own report says "0 -> 0" while doing it, so the damage is quiet.
        # The lists are wanted here regardless: the verified DM-1701 write
        # carried all five.
        dfu_path, _yaml_path, report = port.convert_for_rfoundry(
            session, str(export_path), target.dmrconf_radio_key, cleanup=False
        )
        targets = port.parse_dfuse(Path(dfu_path).read_bytes())
        image, _regions = port.dfu_image(targets)
        out = work_dir / "rfoundry-codeplug.img"
        out.write_bytes(bytes(image))
        self._record(
            "encode",
            "success",
            [str(self.dmrconf), "encode", "--radio", target.dmrconf_radio_key],
            [export_path, out],
            detail=(
                f"contacts={report.get('contacts')} "
                f"restored={len(report.get('restored', []))}"
            ),
        )
        return out, report

    # -- the whole job ----------------------------------------------------

    def write(
        self,
        export_path: Path,
        *,
        target: RadioFoundryTarget,
        backup: Path,
        read_back: Path,
        work_dir: Path | None = None,
        confirm: bool = False,
    ) -> str:
        """Identify, back up, write, then prove the write by reading it back.

        The order is the point. Nothing is written before a backup exists on
        disk, and the call does not return success until the radio has been
        read again and matched against what was sent.
        """

        if not confirm:
            raise RadioFoundryError("refusing to write without confirm=True")
        if backup.exists():
            raise RadioFoundryError(f"backup path '{backup}' already exists")

        self.identify(target)
        self.read(target, backup)

        image, _report = self.build_image(
            export_path, target, work_dir or backup.parent / "rfoundry-work"
        )
        out = self._run(
            target,
            ["write", str(image)],
            operation="write",
            artifacts=(export_path, image, backup),
        )
        self.read(target, read_back)
        self.verify(target, image)
        return out
