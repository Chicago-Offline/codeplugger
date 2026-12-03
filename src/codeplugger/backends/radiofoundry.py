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

import yaml

from ..artifacts import ArtifactStore


class RadioFoundryError(RuntimeError):
    """Raised when a RadioFoundry CPS operation cannot complete."""


# Firmware reports this when a board installs no radio_type callback, so it
# means "this board did not say" as often as it means MD-UV380. See identify().
_UNDECLARED_RADIO_TYPE = "6"

# The radio reboots and re-enumerates when a CPS or dmrconf session closes; on
# macOS the tty node disappears for roughly five seconds. Measured against a
# DM-1701 (firmware git 62db1bae): the first read after a write failed every
# time, a later one succeeded every time.
# info is the liveness gate, so a single silent reply used to abort the whole
# program run before anything was built or backed up. The link is not reliably
# awake on the first frame: a DM-32 answered on attempt 3 after two empty
# replies, having answered nothing at all until it was power-cycled. Retrying
# the identity read costs seconds and removes a whole class of false failure.
INFO_ATTEMPTS = 4
INFO_DELAY_S = 3.0

READ_ATTEMPTS = 6
READ_DELAY_S = 3.0

# A write can die mid-sector with serial.SerialException ("device reports
# readiness to read but returned no data"). Upstream's write_sector() already
# retries twice and its docstring names the cause -- "a burst of line noise on
# the DM-1801 Pro's cable" -- but it only excepts CpsError, so a SerialException
# escapes the very loop written for it. Retrying the whole write is cheap: the
# planner skips every sector already matching the radio, so a resumed attempt
# only re-sends what is still wrong. Observed on a DM-1701: two failed attempts,
# the third clean.
WRITE_ATTEMPTS = 3
WRITE_DELAY_S = 3.0

#: Environment variable naming the RadioFoundry checkout.
ROOT_ENV = "RFOUNDRY_ROOT"

#: Last-resort guess: a RadioFoundry checkout sitting beside this one.
SIBLING_DEFAULT = Path(__file__).resolve().parents[3].parent / "RadioFoundry"

#: RadioFoundry commits a write has been hardware-verified against. The backend
#: executes `tools/cps_client.py` and imports `tools/codeplug_port.py` out of
#: the checkout, so whatever revision is checked out is the code that talks to
#: the radio. Add a commit here only after a write through it has read back
#: clean on a radio.
VERIFIED_REVISIONS = ("62db1bae38969bf5ac72764376b31416ba55a71e",)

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


@dataclass(frozen=True)
class CheckoutRevision:
    """Which RadioFoundry code a checkout would run.

    `commit` is None when the directory is not a git checkout, which leaves
    nothing to compare. `dirty` covers tracked files under `tools/` only: that
    directory holds everything this backend runs or imports, and a firmware
    developer's uncommitted source changes elsewhere do not reach the radio
    through it.
    """

    commit: str | None
    dirty: bool = False

    @property
    def verified(self) -> bool:
        return self.commit in VERIFIED_REVISIONS and not self.dirty

    def describe(self) -> str:
        if self.commit is None:
            return "not a git checkout"
        return self.commit[:8] + (" with local changes under tools/" if self.dirty else "")


def checkout_revision(root: Path) -> CheckoutRevision:
    """Read the commit a RadioFoundry checkout is at, and whether tools/ is modified."""

    def git(*args: str) -> str | None:
        try:
            result = subprocess.run(
                ["git", "-C", str(root), *args],
                check=False,
                capture_output=True,
                text=True,
            )
        except OSError:
            return None
        return result.stdout if result.returncode == 0 else None

    # --show-toplevel guards against a plain directory nested inside some
    # other repository, whose HEAD would otherwise be reported as this one's.
    top = git("rev-parse", "--show-toplevel")
    if top is None or Path(top.strip()).resolve() != Path(root).resolve():
        return CheckoutRevision(commit=None)
    head = git("rev-parse", "HEAD")
    if head is None or not head.strip():
        return CheckoutRevision(commit=None)
    status = git("status", "--porcelain", "--untracked-files=no", "--", "tools")
    # An unreadable status is treated as dirty: it cannot be shown to be clean.
    return CheckoutRevision(commit=head.strip(), dirty=status is None or bool(status.strip()))


def firmware_verified(reported: str) -> bool:
    """Whether the commit a radio reports is one a write has been verified on.

    The radio sends the short hash its image was stamped with at build time,
    so the comparison is by prefix. A build from a modified tree reports
    `<hash>-dirty` and one built outside git reports `unknown`; neither names
    a commit, so neither can be a verified one.
    """

    short = reported.strip().lower()
    if len(short) < 8 or any(char not in "0123456789abcdef" for char in short):
        return False
    return any(commit.startswith(short) for commit in VERIFIED_REVISIONS)


class _QdmrStyleDumper(yaml.SafeDumper):
    """Writes list items indented under their key, as qdmr writes its files."""

    def increase_indent(self, flow: bool = False, indentless: bool = False) -> None:
        return super().increase_indent(flow, False)


class _DecodedLoader(yaml.SafeLoader):
    """Reads what dmrconf decodes, which tags defaulted values (`!default`)."""


def _untagged(loader: yaml.Loader, _suffix: str, node: yaml.Node) -> Any:
    if isinstance(node, yaml.ScalarNode):
        return loader.construct_scalar(node)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node)
    return loader.construct_mapping(node)


_DecodedLoader.add_multi_constructor("!", _untagged)


def qdmr_style(export_text: str) -> str:
    """Re-indent an export the way qdmr writes YAML, for upstream's parser.

    The same document, list items at two spaces and their fields at six
    instead of at zero and four. `tools/codeplug_port.py` finds channels and
    contacts by that indentation rather than by parsing YAML, and takes a list
    whose items start in column zero for an empty one. Given the export as
    codeplugger writes it, both of its fix-ups therefore did nothing and said
    nothing: no TX contact was put back, and no contact's timeslot override
    was cleared. An RT3S programmed that way had 9 of 38 TX contacts and
    `timeSlotOverride: TS1` on all 23 contacts, behind a clean verify.
    """

    return yaml.dump(
        yaml.safe_load(export_text),
        Dumper=_QdmrStyleDumper,
        sort_keys=False,
        allow_unicode=True,
    )


def conversion_losses(export_text: str, encoded_text: str) -> list[str]:
    """What the encoded image says differently from the export, per channel.

    `encoded_text` is the YAML dmrconf decodes from the image about to be
    written. The verify steps compare the radio with that image, so anything
    the encoder dropped on the way there passes them; this is the comparison
    with what was actually asked for. Two things qdmr's open-firmware encoder
    is known to do are checked: it writes a channel's TX contact or its group
    list but not both, and it gives every contact a TS1 override, which the
    firmware then prefers to the channel's own timeslot.
    """

    export = yaml.safe_load(export_text) or {}
    encoded = yaml.load(encoded_text, Loader=_DecodedLoader) or {}

    def bodies(document: Mapping[str, Any], section: str) -> list[tuple[str, dict]]:
        return [
            (kind, body)
            for item in document.get(section) or ()
            for kind, body in item.items()
        ]

    def override(body: Mapping[str, Any]) -> str | None:
        value = (body.get("openGD77") or {}).get("timeSlotOverride")
        return None if value in (None, "None") else str(value)

    losses: list[str] = []
    numbers: dict[str, dict[Any, Any]] = {"export": {}, "encoded": {}}
    wanted, got = bodies(export, "contacts"), bodies(encoded, "contacts")
    if len(wanted) != len(got):
        losses.append(f"{len(wanted)} contacts exported, {len(got)} encoded")
    for (_, sent), (_, made) in zip(wanted, got):
        numbers["export"][sent.get("id")] = sent.get("number")
        numbers["encoded"][made.get("id")] = made.get("number")
        if sent.get("number") != made.get("number"):
            losses.append(
                f"contact '{sent.get('name')}' is {made.get('number')}, "
                f"not {sent.get('number')}"
            )
        elif override(sent) != override(made):
            losses.append(
                f"contact '{sent.get('name')}' has timeslot override "
                f"{override(made)}, the export asked for {override(sent)}"
            )

    wanted, got = bodies(export, "channels"), bodies(encoded, "channels")
    if len(wanted) != len(got):
        losses.append(f"{len(wanted)} channels exported, {len(got)} encoded")
    for (kind, sent), (_, made) in zip(wanted, got):
        if kind != "dmr" or not sent.get("contact"):
            continue
        name = sent.get("name")
        want = numbers["export"].get(sent["contact"])
        if not made.get("contact"):
            losses.append(f"channel '{name}' lost its TX contact ({want})")
        elif numbers["encoded"].get(made["contact"]) != want:
            losses.append(
                f"channel '{name}' has TX contact "
                f"{numbers['encoded'].get(made['contact'])}, not {want}"
            )
    return losses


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
    #: Bytes per CPS data request. Left unset, cps_client's own default of 32
    #: applies -- the same block size qdmr uses, and already the default on
    #: every upstream path, so declaring 32 here would buy nothing. This exists
    #: to go *lower* than 32 on a cable that cannot hold a full block.
    block: int | None = None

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
        chunk = block.get("block")
        return cls(
            dmrconf_radio_key=str(block["dmrconf_radio_key"]),
            regions=str(block.get("regions", DEFAULT_REGIONS)),
            offset=int(offset),
            board=(str(block["board"]) if block.get("board") else None),
            model=(str(block["model"]) if block.get("model") else None),
            block=(int(chunk) if chunk else None),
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
    #: Write from a checkout that is not at a hardware-verified revision.
    allow_unverified_revision: bool = False
    #: Write to a radio whose firmware is not a hardware-verified revision.
    allow_unverified_firmware: bool = False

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
        if target.block:
            args += ["--block", str(target.block)]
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

    def check_revision(self) -> CheckoutRevision:
        """Refuse to write from RadioFoundry code no write has been verified on.

        Upstream's tools are run and imported from the checkout rather than
        copied, so a `git pull` there changes what is sent to the radio with
        nothing here having been reviewed or re-tested. The revision is
        recorded in the operation log either way, so a write's evidence names
        the code that produced it.
        """

        revision = checkout_revision(self.root)
        command = ["git", "-C", str(self.root), "rev-parse", "HEAD"]
        known = ", ".join(commit[:8] for commit in VERIFIED_REVISIONS)
        if revision.verified:
            self._record("revision", "success", command, (), f"{revision.describe()} (verified)")
            return revision
        detail = f"{revision.describe()}; verified: {known}"
        if not self.allow_unverified_revision:
            self._record("revision", "failure", command, (), detail)
            raise RadioFoundryError(
                f"the RadioFoundry checkout at {self.root} is {revision.describe()}, "
                f"and writes have only been verified at {known}; check out a "
                "verified revision or pass --allow-unverified-rfoundry"
            )
        self._record("revision", "success", command, (), f"{detail} (unverified, allowed)")
        print(
            f"warning: writing from an unverified RadioFoundry checkout "
            f"({revision.describe()}; verified: {known})",
            file=sys.stderr,
        )
        return revision

    def info(
        self,
        target: RadioFoundryTarget,
        *,
        attempts: int = INFO_ATTEMPTS,
        delay: float = INFO_DELAY_S,
    ) -> dict[str, str]:
        """Read the radio's identity. The liveness gate before anything else.

        Retried, because a silent first frame does not mean a silent radio.
        """

        last: RadioFoundryError | None = None
        out = ""
        for attempt in range(1, max(1, attempts) + 1):
            try:
                out = self._run(target, ["info"], operation="info")
                break
            except RadioFoundryError as exc:
                last = exc
                if attempt == max(1, attempts):
                    raise
                time.sleep(delay)
        else:  # pragma: no cover - the loop either breaks or raises
            raise last if last else RadioFoundryError("info failed")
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

        The check has to know when the radio did not actually answer. Firmware
        fills the field from the board table and falls back when a board
        installs no callback, in `core/cps/cps_openfw.c`::

            put32le(&p[4], board.cps != NULL && board.cps->radio_type != NULL
                           ? board.cps->radio_type() : 6);

        So type 6 means either "this is an MD-UV380" or "this board did not
        say", and the two are indistinguishable on the wire. The DM-32 is a
        board that does not say: RadioFoundry's own DM-32 tooling asserts
        `cps.info()["radio_type"] == 6` for it. Treating 6 as an identity
        would refuse every correct DM-32 write, so an undeclared type is
        reported and allowed through. A type the radio did declare still has
        to match.
        """

        fields = self.info(target)
        found = fields.get("model", "")
        if not target.model:
            return fields
        if fields.get("radio_type", "").strip() == _UNDECLARED_RADIO_TYPE:
            return fields
        if target.model.lower() not in found.lower():
            raise RadioFoundryError(
                f"radio reports model '{found}', but this radio entry expects "
                f"'{target.model}'; refusing to continue"
            )
        return fields

    def check_firmware(self, fields: Mapping[str, str]) -> str:
        """Refuse to write to firmware no write has been verified against.

        `check_revision` pins the code on this side of the cable; this pins
        the code on the other. The codeplug layout, the regions a write may
        touch and the wire offset are all the firmware's to define, so a
        codeplug verified against one revision says nothing about another.
        `fields` is what `info` returned. The commit and build stamp the radio
        reported go to the operation log either way, so a write's evidence
        names the firmware it was written to.
        """

        reported = fields.get("git", "").strip()
        built = fields.get("build", "").strip()
        described = (reported or "no commit") + (f", built {built}" if built else "")
        known = ", ".join(commit[:8] for commit in VERIFIED_REVISIONS)
        if firmware_verified(reported):
            self._record("firmware", "success", (), (), f"{described} (verified)")
            return reported
        detail = f"{described}; verified: {known}"
        if not self.allow_unverified_firmware:
            self._record("firmware", "failure", (), (), detail)
            raise RadioFoundryError(
                f"the radio reports firmware {described}, and writes have only "
                f"been verified against {known}; install a verified revision "
                "with `codeplugger firmware install` or pass "
                "--allow-unverified-firmware"
            )
        self._record("firmware", "success", (), (), f"{detail} (unverified, allowed)")
        print(
            f"warning: writing to unverified radio firmware ({described}; "
            f"verified: {known})",
            file=sys.stderr,
        )
        return reported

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
        """Compare the radio against the image byte for byte.

        The strict check, and the first one tried. It is not on its own a fair
        test of whether a write took -- see :meth:`verify_semantic` for why --
        so a failure here is a reason to look closer, not to declare the radio
        wrong.
        """

        out = self._run(
            target, ["verify", str(image)], operation="verify", artifacts=(image,)
        )
        if "match" not in out:
            raise RadioFoundryError(f"the radio does not match the image: {out.strip()}")
        return out

    def verify_semantic(
        self,
        target: RadioFoundryTarget,
        *,
        dfu: Path,
        expected_yaml: Path,
        read_back: Path,
        work_dir: Path,
    ) -> tuple[bool, str]:
        """Decode the read-back and compare it to the codeplug that was sent.

        A raw byte compare is the wrong standard for "did the write take".
        Measured on a DM-1701 (firmware git 62db1bae): a write whose decoded
        YAML was byte-for-byte identical to the intended codeplug -- 7662
        lines, zero diff, 279 channels / 30 zones / 23 contacts / 5 group
        lists -- still reported 8,634 differing bytes. 26 of those sit in
        VFO_A, which the radio owns and rewrites. The other 8,608 are two
        contiguous runs (0x00E000-0x00EFFF and 0x020000-0x02119F) of padding
        that dfu_image() invents between DfuSe target elements, inside the
        coarser merged ranges dfu_regions() reports. Both runs read back
        exactly equal to the pre-write backup, so nothing was corrupted or
        half-committed; those bytes were never sent and carry no codeplug
        meaning, which is precisely why the decode is identical.

        So: decode what the radio actually holds and compare that. Returns a
        verdict and a line fit to print rather than raising, because the
        caller has already fallen back here from a stricter check.
        """

        port = self._codeplug_port()
        work_dir.mkdir(parents=True, exist_ok=True)
        targets = port.parse_dfuse(dfu.read_bytes())
        back_dfu = work_dir / "readback.dfu"
        back_dfu.write_bytes(
            port.build_dfuse(
                port.image_to_dfu(targets, bytearray(read_back.read_bytes()))
            )
        )
        back_yaml = work_dir / "readback.yaml"
        session = _PortSession(work_dir, self.dmrconf)
        session.dmr(
            "decode",
            "--radio",
            target.dmrconf_radio_key,
            str(back_dfu),
            str(back_yaml),
        )

        want_text = expected_yaml.read_text(encoding="utf-8")
        got_text = back_yaml.read_text(encoding="utf-8")
        want = port.codeplug_summary(want_text)
        got = port.codeplug_summary(got_text)
        counts = ", ".join(f"{k}={v}" for k, v in sorted(got["counts"].items()))
        diffs = port.compare_counts(want["counts"], got["counts"])
        command = [str(self.dmrconf), "decode", "--radio", target.dmrconf_radio_key]
        if diffs:
            detail = "; ".join(str(d) for d in diffs)
            self._record(
                "verify-semantic", "failure", command, [back_yaml, expected_yaml], detail
            )
            return False, f"decoded read-back differs: {detail}"
        if got_text != want_text:
            self._record(
                "verify-semantic",
                "success",
                command,
                [back_yaml, expected_yaml],
                f"{counts} (counts match, text differs)",
            )
            return True, (
                f"decoded read-back matches on every count ({counts}), "
                "though the YAML text is not identical"
            )
        self._record(
            "verify-semantic", "success", command, [back_yaml, expected_yaml], counts
        )
        return True, f"decoded read-back is identical to the codeplug sent ({counts})"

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
        copied. What comes back is then compared with the export, and an image
        that says something else is refused rather than returned.
        """

        work_dir.mkdir(parents=True, exist_ok=True)
        port = self._codeplug_port()
        session = _PortSession(work_dir, self.dmrconf)
        export_text = export_path.read_text(encoding="utf-8")
        source = work_dir / "export-qdmr-style.yaml"
        source.write_text(qdmr_style(export_text), encoding="utf-8")
        # cleanup=False on purpose. Upstream's clean_group_lists() prunes RX
        # group lists it considers redundant, but its text rewrite only
        # understands a flow-style "groupLists: []". Against the block
        # sequence qdmr 0.15.1 exports it rewrites the key to "groupLists: []"
        # and leaves the entries indented underneath, which both drops every
        # list and leaves YAML qdmr then refuses with "end of map not found".
        # Its own report says "0 -> 0" while doing it, so the damage is quiet.
        # The lists are wanted here regardless: the verified DM-1701 write
        # carried all five.
        dfu_path, yaml_path, report = port.convert_for_rfoundry(
            session, str(source), target.dmrconf_radio_key, cleanup=False
        )
        command = [str(self.dmrconf), "encode", "--radio", target.dmrconf_radio_key]
        losses = conversion_losses(
            export_text, Path(yaml_path).read_text(encoding="utf-8")
        )
        if losses:
            shown = "; ".join(losses[:6])
            if len(losses) > 6:
                shown += f"; and {len(losses) - 6} more"
            self._record(
                "encode", "failure", command, [export_path, Path(yaml_path)], shown
            )
            raise RadioFoundryError(
                f"the encoded codeplug differs from the export in {len(losses)} "
                f"place(s), so it will not be used: {shown}"
            )
        targets = port.parse_dfuse(Path(dfu_path).read_bytes())
        image, _regions = port.dfu_image(targets)
        out = work_dir / "rfoundry-codeplug.img"
        out.write_bytes(bytes(image))
        # Kept for verify_semantic: the DfuSe targets say how to fold a flat
        # read-back back into a decodable file, and the YAML is what the
        # read-back has to agree with.
        report["dfu"] = str(dfu_path)
        report["yaml"] = str(yaml_path)
        self._record(
            "encode",
            "success",
            command,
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

        The order is the point. Nothing reaches the radio from a checkout at
        an unverified revision, nothing is read or written on a radio running
        unverified firmware, nothing is written before a backup exists on
        disk, and the call does not return success until the radio has been
        read again and matched against what was sent.
        """

        if not confirm:
            raise RadioFoundryError("refusing to write without confirm=True")
        if backup.exists():
            raise RadioFoundryError(f"backup path '{backup}' already exists")

        self.check_revision()
        self.check_firmware(self.identify(target))
        self.read(target, backup)

        work = work_dir or backup.parent / "rfoundry-work"
        image, report = self.build_image(export_path, target, work)
        out = self._write_image(target, image, artifacts=(export_path, image, backup))
        self.read(target, read_back)

        try:
            self.verify(target, image)
            return out
        except RadioFoundryError as strict:
            dfu = report.get("dfu")
            expected_yaml = report.get("yaml")
            if not dfu or not expected_yaml:
                raise
            ok, detail = self.verify_semantic(
                target,
                dfu=Path(dfu),
                expected_yaml=Path(expected_yaml),
                read_back=read_back,
                work_dir=work,
            )
            if not ok:
                raise RadioFoundryError(f"{strict}; {detail}") from strict
            print(f"byte compare disagreed ({strict}); {detail}", file=sys.stderr)
            return out + f"\n{detail}\n"

    def _write_image(
        self,
        target: RadioFoundryTarget,
        image: Path,
        *,
        artifacts: Sequence[Path] = (),
        attempts: int = WRITE_ATTEMPTS,
        delay: float = WRITE_DELAY_S,
    ) -> str:
        """Write, retrying the serial fault upstream cannot catch itself.

        Only a SerialException is retried. A CpsError means the radio said no
        and saying it again will not help, and upstream retries those anyway.
        """

        last: RadioFoundryError | None = None
        for attempt in range(1, max(1, attempts) + 1):
            try:
                return self._run(
                    target,
                    ["write", str(image)],
                    operation="write",
                    artifacts=artifacts,
                )
            except RadioFoundryError as exc:
                if "SerialException" not in str(exc):
                    raise
                last = exc
                if attempt < attempts:
                    print(
                        f"write attempt {attempt}/{attempts} hit a serial fault, "
                        f"resuming in {delay:.0f}s (matching sectors are skipped): {exc}",
                        file=sys.stderr,
                    )
                    time.sleep(delay)
        raise RadioFoundryError(
            f"the write kept failing on serial faults after {attempts} attempts; "
            f"the radio is intact and the backup is on disk: {last}"
        )
