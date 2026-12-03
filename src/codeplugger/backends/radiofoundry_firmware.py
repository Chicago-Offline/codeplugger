"""Build and install RadioFoundry firmware at a pinned revision.

:mod:`.radiofoundry` makes the codeplug on a RadioFoundry radio reproducible.
This module does the same for the firmware underneath it, so that a radio is
one RadioFoundry commit plus one codeplug, both rebuilt from version control
rather than inherited from whatever was flashed last.

Three things decide the bytes of a firmware image, and each is pinned:

* The source. A build never runs in the operator's RadioFoundry checkout. It
  runs in a scratch clone of that checkout at one commit, so uncommitted
  changes, a stale `build/` directory and a moved HEAD cannot reach the image.
  Upstream's Makefile then stamps a clean tree with the commit's time, not
  the clock.
* The compiler. Upstream pins a toolchain per platform in
  `platform/<platform>/platform.toml`. The pin is read from the commit being
  built, and the build runs in a container, because a host compiler of
  another version produces a different image from the same source.
* The result. `radios/<id>/firmware.lock.json` records the SHA-256 of the
  image each commit builds to. A build that does not reproduce it fails, and
  an install refuses an image that is not the locked one.

Which commits may be flashed is not decided here. It is
:data:`.radiofoundry.VERIFIED_REVISIONS`, the same list that gates a codeplug
write, so the firmware on the radio and the tools that talk to it are held to
one set of hardware-verified revisions.

Flashing stays with upstream's `rfoundry`, run out of the checkout the way
`cps_client.py` is. It knows each board's bootloader route, keeps or merges
the AMBE codec, and erases only the sectors it needs; none of that is
reimplemented. The codec is never part of a build: it comes from the radio or
from the operator's stock firmware file, so it is outside what this pins.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Any, Mapping, Sequence

import tomlkit

from ..artifacts import ArtifactStore
from .radiofoundry import (
    READ_ATTEMPTS,
    VERIFIED_REVISIONS,
    RadioFoundryCps,
    RadioFoundryError,
    RadioFoundryTarget,
    _interpreter,
)

LOCK_FORMAT = "codeplugger-firmware-lock/1"
LOCK_FILE_NAME = "firmware.lock.json"
MANIFEST_FORMAT = "rfoundry-release/1"

#: Scratch clones and extracted toolchains. Kept out of the profile cache so
#: clearing one does not cost a 200 MB toolchain copy.
DEFAULT_FIRMWARE_CACHE = (
    Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
    / "codeplugger"
    / "firmware"
)

#: Both pinned toolchains are x86_64 Linux binaries, so the container is
#: always that platform; on Apple silicon it runs emulated.
CONTAINER_PLATFORM = "linux/amd64"

#: Upstream's Makefile looks for the Arm toolchain under `$HOME/opt`, and its
#: own container scripts set HOME the same way.
CONTAINER_HOME = "/tmp"

#: The platform whose pinned image is a complete build environment (Ubuntu
#: with make, git and Python). The Arm pin is only a toolchain tree with no
#: shell, copied onto a runner by upstream's CI, so Arm boards build inside
#: this platform's image with that tree mounted in.
RUNTIME_PLATFORM = "hrc7000"

#: Prefix of the version label a build is packaged under, as in
#: `codeplugger-62db1bae`. The label is in the manifest and the file names
#: only, never in the image, so it does not affect the image's hash. It is
#: also the one field of rfoundry's flash report a caller controls: rfoundry
#: sends the manifest's version as `firmware`, which is how an install made
#: through codeplugger is recognisable to the RadioFoundry project. Setting
#: `REPORTING=0` in the environment turns that report off.
VERSION_LABEL = "codeplugger"

_IMAGE_LINE = re.compile(r"^image (\S+): (\d+) bytes, version (\S+)", re.MULTILINE)
_PLATFORM_LINE = re.compile(r"^PLATFORM\s*:?=\s*(\S+)", re.MULTILINE)


def default_revision() -> str:
    """The commit to build when none is named.

    The last entry of the list, on the understanding that revisions are
    appended to it as they are verified.
    """

    return VERIFIED_REVISIONS[-1]


@dataclass(frozen=True)
class FirmwareTarget:
    """The `radiofoundry_firmware` block of a capabilities file."""

    board: str

    @classmethod
    def from_capabilities(cls, capabilities: Mapping[str, Any]) -> "FirmwareTarget":
        try:
            block = capabilities["radiofoundry_firmware"]
        except KeyError as exc:
            raise RadioFoundryError(
                f"'{capabilities.get('id', '?')}' declares no "
                "'radiofoundry_firmware' block, so there is no firmware to "
                "build or install for it"
            ) from exc
        return cls(board=str(block["board"]))


@dataclass(frozen=True)
class Toolchain:
    """What one board's build runs in, as the commit being built pins it."""

    platform: str
    #: The image the build container is started from.
    image: str
    #: A data-only image holding the compiler under `/opt/<tree_name>`, for a
    #: platform whose pin is not a runnable image.
    tree_image: str | None = None
    tree_name: str | None = None


@dataclass(frozen=True)
class FirmwareImage:
    """One packaged build: the image, its manifest, and what they claim."""

    board: str
    commit: str
    path: Path
    manifest_path: Path
    sha256: str
    size: int
    toolchain: str

    @classmethod
    def load(cls, path: Path, manifest_path: Path | None = None) -> "FirmwareImage":
        """Read an image and its manifest, and check each against the other.

        A manifest that does not describe the bytes beside it is refused
        rather than trusted for the commit it names: the commit is what the
        verified-revision gate and the lock are keyed on.
        """

        manifest_path = manifest_path or path.with_suffix(".json")
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            data = path.read_bytes()
        except (OSError, ValueError) as exc:
            raise RadioFoundryError(f"cannot read firmware image: {exc}") from exc
        if manifest.get("format") != MANIFEST_FORMAT:
            raise RadioFoundryError(
                f"{manifest_path} is not a {MANIFEST_FORMAT} manifest"
            )
        digest = hashlib.sha256(data).hexdigest()
        claimed = manifest.get("image", {})
        if claimed.get("sha256") != digest or claimed.get("size") != len(data):
            raise RadioFoundryError(
                f"{path.name} does not match its manifest: the manifest says "
                f"{claimed.get('size')} bytes, SHA-256 {claimed.get('sha256')}; "
                f"the file is {len(data)} bytes, SHA-256 {digest}"
            )
        commit = str(manifest.get("git_full", ""))
        if not re.fullmatch(r"[0-9a-f]{40}", commit):
            raise RadioFoundryError(f"{manifest_path} names no full commit")
        return cls(
            board=str(manifest.get("board", "")),
            commit=commit,
            path=path,
            manifest_path=manifest_path,
            sha256=digest,
            size=len(data),
            toolchain=str(manifest.get("toolchain", "")),
        )


def built_image(directory: Path) -> FirmwareImage:
    """Load the one packaged image a build left in `directory`."""

    manifests = sorted(directory.glob("rfoundry-*.json")) if directory.is_dir() else []
    if len(manifests) != 1:
        raise RadioFoundryError(
            f"no single built firmware image in {directory}; run "
            "`codeplugger firmware build` first, or name one with --image"
        )
    return FirmwareImage.load(manifests[0].with_suffix(".bin"), manifests[0])


# -- the lock -------------------------------------------------------------


def lock_path(radio_root: Path, radio_id: str) -> Path:
    return radio_root / radio_id / LOCK_FILE_NAME


def load_lock(path: Path) -> dict[str, Any]:
    """Read a radio's firmware lock; an absent file is an empty lock."""

    if not path.is_file():
        return {"format": LOCK_FORMAT, "images": {}}
    lock = json.loads(path.read_text(encoding="utf-8"))
    if lock.get("format") != LOCK_FORMAT:
        raise RadioFoundryError(f"{path} is not a {LOCK_FORMAT} file")
    lock.setdefault("images", {})
    return lock


def lock_status(lock: Mapping[str, Any], image: FirmwareImage) -> str:
    """Compare an image with the lock: 'locked', 'unlocked', or raise.

    'unlocked' means the lock has no entry for the commit, which is what a
    first build of a new revision looks like. A different image for a commit
    the lock already holds is never a first build, so it is an error.
    """

    board = lock.get("board")
    if board is not None and board != image.board:
        raise RadioFoundryError(
            f"the image is for board '{image.board}', but this radio's "
            f"firmware lock is for '{board}'"
        )
    entry = lock.get("images", {}).get(image.commit)
    if entry is None:
        return "unlocked"
    if entry.get("sha256") == image.sha256:
        return "locked"
    raise RadioFoundryError(
        f"{image.board} at {image.commit[:8]} built to SHA-256 {image.sha256} "
        f"with {image.toolchain or 'an unnamed toolchain'}, but the lock "
        f"records {entry.get('sha256')} with "
        f"{entry.get('toolchain') or 'an unnamed toolchain'}; the build is "
        "not the one that was locked"
    )


def update_lock(path: Path, image: FirmwareImage) -> None:
    """Record what a commit builds to. Never replaces a different image."""

    lock = load_lock(path)
    lock_status(lock, image)
    lock["board"] = image.board
    lock["images"][image.commit] = {
        "sha256": image.sha256,
        "size": image.size,
        "toolchain": image.toolchain,
    }
    path.write_text(
        json.dumps(lock, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


# -- the source tree ------------------------------------------------------


def _git(where: Path, *args: str) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(where), *args],
            check=False,
            capture_output=True,
            text=True,
        )
    except OSError as exc:
        raise RadioFoundryError(f"git is required to build firmware: {exc}") from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise RadioFoundryError(f"git {' '.join(args)} failed in {where}: {detail}")
    return result.stdout.strip()


def resolve_commit(root: Path, revision: str) -> str:
    """Turn a revision into the full commit hash the checkout knows it by."""

    try:
        return _git(root, "rev-parse", "--verify", "--quiet", f"{revision}^{{commit}}")
    except RadioFoundryError as exc:
        raise RadioFoundryError(
            f"the RadioFoundry checkout at {root} has no commit '{revision}'; "
            "fetch it there first"
        ) from exc


def prepare_tree(root: Path, commit: str, tree: Path) -> Path:
    """Clone `root` at `commit` into `tree`, submodules included.

    The clone is what makes the build independent of the checkout's state.
    Submodules are cloned from the checkout's own copies instead of the
    network; git still checks out the commit the superproject pins, so a
    checkout whose submodules have moved cannot substitute other sources.
    """

    if tree.exists():
        shutil.rmtree(tree)
    tree.parent.mkdir(parents=True, exist_ok=True)
    _git(root, "clone", "--quiet", "--no-checkout", str(root), str(tree))
    _git(tree, "checkout", "--quiet", "--detach", commit)

    if (tree / ".gitmodules").is_file():
        listing = _git(
            tree,
            "config",
            "--file",
            ".gitmodules",
            "--get-regexp",
            r"^submodule\..*\.path$",
        )
        for line in listing.splitlines():
            key, _, path = line.partition(" ")
            name = key[len("submodule.") : -len(".path")]
            source = root / path
            if not (source / ".git").exists():
                raise RadioFoundryError(
                    f"the RadioFoundry checkout has not fetched its '{path}' "
                    f"submodule; run `git -C {root} submodule update --init`"
                )
            _git(tree, "config", f"submodule.{name}.url", str(source))
        _git(
            tree,
            "-c",
            "protocol.file.allow=always",
            "submodule",
            "--quiet",
            "update",
            "--init",
        )
    return tree


def _toolchain_table(tree: Path, platform: str) -> Mapping[str, Any]:
    path = tree / "platform" / platform / "platform.toml"
    try:
        table = tomlkit.parse(path.read_text(encoding="utf-8")).get("toolchain")
    except (OSError, ValueError) as exc:
        raise RadioFoundryError(f"cannot read {path}: {exc}") from exc
    if not table or not table.get("image"):
        raise RadioFoundryError(f"{path} pins no toolchain image")
    return table


def toolchain_for(tree: Path, board: str) -> Toolchain:
    """Read the toolchain a board builds with from the tree being built."""

    board_mk = tree / "boards" / board / "board.mk"
    if not board_mk.is_file():
        raise RadioFoundryError(
            f"RadioFoundry has no board '{board}' at this commit "
            f"(no boards/{board}/board.mk)"
        )
    match = _PLATFORM_LINE.search(board_mk.read_text(encoding="utf-8"))
    if match is None:
        raise RadioFoundryError(f"{board_mk} names no PLATFORM")
    platform = match.group(1)
    pin = _toolchain_table(tree, platform)

    if platform == RUNTIME_PLATFORM:
        return Toolchain(platform=platform, image=str(pin["image"]))
    if str(pin.get("id")) == "arm":
        runtime = _toolchain_table(tree, RUNTIME_PLATFORM)
        return Toolchain(
            platform=platform,
            image=str(runtime["image"]),
            tree_image=str(pin["image"]),
            tree_name=f"arm-gnu-toolchain-{pin['version']}-x86_64-arm-none-eabi",
        )
    raise RadioFoundryError(
        f"no container build is known for platform '{platform}' "
        f"(toolchain '{pin.get('id')}')"
    )


# -- building -------------------------------------------------------------


@dataclass
class FirmwareBuilder:
    """Build one board's image at one commit, in the pinned container."""

    root: Path
    artifact_store: ArtifactStore | None = None
    cache_root: Path = DEFAULT_FIRMWARE_CACHE
    docker: str = "docker"
    jobs: int = field(default_factory=lambda: os.cpu_count() or 4)
    #: Start the build container from this image instead of the pinned one.
    build_image: str | None = None

    def _docker(self, *args: str) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                [self.docker, *args], check=False, capture_output=True, text=True
            )
        except OSError as exc:
            raise RadioFoundryError(
                f"could not run '{self.docker}': {exc}; a firmware build runs "
                "in a container so the compiler is the pinned one"
            ) from exc

    def _checked(self, *args: str) -> str:
        result = self._docker(*args)
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip()
            raise RadioFoundryError(
                f"{self.docker} {' '.join(args[:2])} failed: {detail}"
            )
        return result.stdout.strip()

    def _record(
        self,
        outcome: str,
        command: Sequence[str],
        artifacts: Sequence[Path],
        detail: str,
    ) -> None:
        if self.artifact_store is not None:
            self.artifact_store.record(
                "firmware-build",
                outcome,
                command=list(command),
                artifacts=list(artifacts),
                detail=detail,
            )

    def ensure_image(self, image: str) -> str:
        """Pull an image if it is not here, and return the id that will run."""

        if self._docker("image", "inspect", image).returncode != 0:
            self._checked("pull", "--quiet", "--platform", CONTAINER_PLATFORM, image)
        return self._checked("image", "inspect", "--format", "{{.Id}}", image)

    def ensure_toolchain_tree(self, toolchain: Toolchain) -> Path | None:
        """Copy a data-only toolchain image's tree into the cache, once."""

        if toolchain.tree_image is None or toolchain.tree_name is None:
            return None
        # Keyed on the image reference as well as the name: a re-pinned digest
        # for the same compiler version must not reuse the earlier copy.
        key = hashlib.sha256(toolchain.tree_image.encode()).hexdigest()[:12]
        home = self.cache_root / "toolchains" / f"{toolchain.tree_name}-{key}"
        tree = home / toolchain.tree_name
        if (tree / "bin").is_dir():
            return tree
        self.ensure_image(toolchain.tree_image)
        if home.exists():
            shutil.rmtree(home)
        home.mkdir(parents=True)
        # The image has no shell and is never started; the command only has
        # to exist for `create` to accept it.
        container = self._checked(
            "create", "--platform", CONTAINER_PLATFORM, toolchain.tree_image, "/none"
        )
        try:
            self._checked(
                "cp", "--quiet", f"{container}:/opt/{toolchain.tree_name}", str(home)
            )
        finally:
            self._docker("rm", container)
        return tree

    def _container(
        self, toolchain: Toolchain, tree: Path, toolchain_tree: Path | None
    ) -> list[str]:
        command = [self.docker, "run", "--rm", "--platform", CONTAINER_PLATFORM]
        if hasattr(os, "getuid"):
            command += ["--user", f"{os.getuid()}:{os.getgid()}"]
        command += ["-v", f"{tree}:{tree}", "-w", str(tree)]
        if toolchain_tree is not None:
            command += [
                "-v",
                f"{toolchain_tree}:{CONTAINER_HOME}/opt/{toolchain.tree_name}:ro",
            ]
        # safe.directory: git inside the container may run as another user
        # than the tree's owner, and the Makefile reads the version from git.
        command += [
            "-e",
            f"HOME={CONTAINER_HOME}",
            "-e",
            "GIT_CONFIG_COUNT=1",
            "-e",
            "GIT_CONFIG_KEY_0=safe.directory",
            "-e",
            "GIT_CONFIG_VALUE_0=*",
            self.build_image or toolchain.image,
        ]
        return command

    def build(self, board: str, revision: str, out_dir: Path) -> FirmwareImage:
        """Clone, compile, package and check one image. Returns what was built."""

        commit = resolve_commit(self.root, revision)
        short = commit[:8]
        scratch = self.cache_root / "build" / short
        print(f"cloning RadioFoundry at {short} into {scratch}", file=sys.stderr)
        tree = prepare_tree(self.root, commit, scratch)

        toolchain = toolchain_for(tree, board)
        image_id = self.ensure_image(self.build_image or toolchain.image)
        toolchain_tree = self.ensure_toolchain_tree(toolchain)
        container = self._container(toolchain, tree, toolchain_tree)
        make = [*container, "make", f"BOARD={board}"]
        log: list[str] = []

        def run(command: Sequence[str]) -> subprocess.CompletedProcess[str]:
            result = subprocess.run(
                list(command),
                check=False,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            log.append(f"$ {' '.join(command)}\n{result.stdout}")
            return result

        def fail(command: Sequence[str], what: str, output: str) -> RadioFoundryError:
            out_dir.mkdir(parents=True, exist_ok=True)
            log_path = out_dir / "build.log"
            log_path.write_text("\n".join(log), encoding="utf-8")
            tail = "\n".join(output.strip().splitlines()[-8:])
            self._record("failure", command, (log_path,), f"{board} {short}: {what}")
            return RadioFoundryError(f"{what} (full log: {log_path})\n{tail}")

        print(
            f"building {board} in {self.build_image or toolchain.image}",
            file=sys.stderr,
        )
        command = [*make, f"-j{self.jobs}"]
        result = run(command)
        if result.returncode != 0:
            # A parallel build can die at the link under emulation: the LTO
            # step mistakes inherited descriptors for make's jobserver and
            # GCC aborts in return_token. Run serially, make has no jobserver
            # to confuse it, and only what is still missing is rebuilt. A
            # real compile error fails this second run too.
            command = make
            result = run(command)
        if result.returncode != 0:
            raise fail(command, f"make BOARD={board} failed", result.stdout)

        built = _IMAGE_LINE.search(result.stdout)
        stamp = built.group(3) if built else ""
        # The Makefile stamps at least eight hex digits, more if git needs
        # them to be unambiguous, and appends -dirty for a modified tree.
        if len(stamp) < 8 or not commit.startswith(stamp):
            raise fail(
                command,
                f"the image is stamped '{stamp or 'no version'}', not the "
                f"clean commit '{short}', so it is not a reproducible build of it",
                result.stdout,
            )

        dist = tree / "build" / "dist"
        package = [
            *container,
            "python3",
            "tools/release.py",
            "--board",
            board,
            "--version",
            f"{VERSION_LABEL}-{short}",
            "--out",
            str(dist),
        ]
        packaged = run(package)
        if packaged.returncode != 0:
            raise fail(package, "packaging with tools/release.py failed", packaged.stdout)

        out_dir.mkdir(parents=True, exist_ok=True)
        # An earlier build of this commit must not sit beside the new one.
        for stale in out_dir.glob("rfoundry-*"):
            stale.unlink()
        for produced in sorted(dist.iterdir()):
            shutil.copy2(produced, out_dir / produced.name)
        log_path = out_dir / "build.log"
        log_path.write_text("\n".join(log), encoding="utf-8")

        image = built_image(out_dir)
        if image.commit != commit or image.board != board:
            raise fail(
                package,
                f"the manifest describes {image.board} at {image.commit[:8]}, "
                f"not {board} at {short}",
                packaged.stdout,
            )
        self._record(
            "success",
            command,
            (image.path, image.manifest_path, log_path),
            f"{board} {short}: {image.size} bytes, SHA-256 {image.sha256}, "
            f"{image.toolchain}, container {image_id}"
            + (f", toolchain from {toolchain.tree_image}" if toolchain.tree_image else ""),
        )
        return image


# -- installing -----------------------------------------------------------


def firmware_image_verified(
    image: FirmwareImage, lock: Mapping[str, Any]
) -> tuple[bool, str]:
    """Whether an image may be flashed without an opt-in, and why not.

    Two conditions, both needed: the commit is one a write has been verified
    against, and the bytes are the ones the lock records for that commit. A
    verified commit built by an unpinned compiler is a different image.
    """

    if image.commit not in VERIFIED_REVISIONS:
        known = ", ".join(commit[:8] for commit in VERIFIED_REVISIONS)
        return False, f"commit {image.commit[:8]} is not a verified revision ({known})"
    try:
        status = lock_status(lock, image)
    except RadioFoundryError as exc:
        return False, str(exc)
    if status != "locked":
        return False, f"the firmware lock has no image for commit {image.commit[:8]}"
    return True, f"commit {image.commit[:8]}, SHA-256 {image.sha256} (locked)"


@dataclass
class FirmwareInstaller:
    """Flash a built image through upstream's `rfoundry`, then confirm it."""

    root: Path
    artifact_store: ArtifactStore | None = None
    port: str | None = None
    python: Path | str | None = None
    #: Flash with `rfoundry` from a checkout that is not at a verified revision.
    allow_unverified_revision: bool = False
    #: Flash an image that is not the locked build of a verified commit.
    allow_unverified_firmware: bool = False

    def _record(
        self,
        operation: str,
        outcome: str,
        command: Sequence[str],
        artifacts: Sequence[Path],
        detail: str,
    ) -> None:
        if self.artifact_store is not None:
            self.artifact_store.record(
                operation,
                outcome,
                command=list(command),
                artifacts=list(artifacts),
                detail=detail,
            )

    def _cps(self) -> RadioFoundryCps:
        return RadioFoundryCps(
            root=self.root,
            artifact_store=self.artifact_store,
            port=self.port,
            python=self.python,
            allow_unverified_revision=self.allow_unverified_revision,
        )

    def _flash_command(
        self,
        image: FirmwareImage,
        *,
        stock: Path | None,
        codec: str | None,
        dry_run: bool,
    ) -> list[str]:
        command = [
            str(self.python or _interpreter(self.root)),
            "-m",
            "rfoundry",
            "flash",
            str(image.path.resolve()),
            "--manifest",
            str(image.manifest_path.resolve()),
            "--board",
            image.board,
        ]
        if self.port:
            command += ["--port", self.port]
        if stock is not None:
            command += ["--stock", str(stock.resolve())]
        if codec:
            command += ["--codec", codec]
        if dry_run:
            command.append("--dry-run")
        return command

    def _rfoundry(self, command: Sequence[str]) -> int:
        """Run rfoundry attached to the terminal: it prompts, and it must.

        Entering the bootloader is done by hand at the radio, so rfoundry asks
        the operator to do it and waits. Capturing its output would hide the
        prompt that the whole step depends on.
        """

        module_home = self.root / "tools" / "rfoundry"
        if not (module_home / "rfoundry" / "__main__.py").is_file():
            raise RadioFoundryError(
                f"the RadioFoundry checkout at {self.root} has no tools/rfoundry"
            )
        try:
            # rfoundry writes straight to the terminal; anything printed
            # before it must already be there, or the plan reads out of order.
            sys.stdout.flush()
            return subprocess.run(list(command), check=False, cwd=module_home).returncode
        except OSError as exc:
            raise RadioFoundryError(f"could not run rfoundry: {exc}") from exc

    def install(
        self,
        image: FirmwareImage,
        *,
        target: RadioFoundryTarget,
        firmware: FirmwareTarget,
        lock: Mapping[str, Any],
        stock: Path | None = None,
        codec: str | None = None,
        confirm: bool = False,
    ) -> bool:
        """Gate, show the plan, flash, then read the radio's commit back.

        Returns False when only the plan was shown. The order matters the same
        way it does for a codeplug write: nothing reaches the radio from an
        unverified image or checkout, the plan is printed before anything is
        erased, and success is the radio reporting the commit that was sent,
        not rfoundry exiting cleanly.
        """

        if image.board != firmware.board:
            raise RadioFoundryError(
                f"the image is for board '{image.board}', but this radio "
                f"takes '{firmware.board}'; refusing to flash it"
            )
        verified, detail = firmware_image_verified(image, lock)
        artifacts = (image.path, image.manifest_path)
        if not verified and not self.allow_unverified_firmware:
            self._record("firmware-image", "failure", (), artifacts, detail)
            raise RadioFoundryError(
                f"refusing to flash {image.path.name}: {detail}; build it with "
                "`codeplugger firmware build`, or pass --allow-unverified-firmware"
            )
        if not verified:
            print(f"warning: flashing unverified firmware ({detail})", file=sys.stderr)
        self._record(
            "firmware-image",
            "success",
            (),
            artifacts,
            detail if verified else f"{detail} (unverified, allowed)",
        )
        self._cps().check_revision()

        plan = self._flash_command(image, stock=stock, codec=codec, dry_run=True)
        if self._rfoundry(plan) != 0:
            self._record("firmware-plan", "failure", plan, artifacts, "rfoundry refused the plan")
            raise RadioFoundryError("rfoundry could not plan this install; nothing was written")
        self._record("firmware-plan", "success", plan, artifacts, "dry run")
        if not confirm:
            return False

        flash = self._flash_command(image, stock=stock, codec=codec, dry_run=False)
        if self._rfoundry(flash) != 0:
            self._record("firmware-install", "failure", flash, artifacts, "rfoundry flash failed")
            raise RadioFoundryError(
                "rfoundry flash did not complete; run it again to finish an "
                "install that stopped part-way"
            )

        # rfoundry has already waited for the restart, but the CPS link is not
        # always awake when the debug link is, so this read gets the same
        # patience as a read-back after a codeplug write.
        try:
            reported = (
                self._cps().info(target, attempts=READ_ATTEMPTS).get("git", "").strip()
            )
        except RadioFoundryError as exc:
            self._record(
                "firmware-install",
                "failure",
                flash,
                artifacts,
                f"sent {image.commit[:8]}, radio did not answer afterwards",
            )
            raise RadioFoundryError(
                f"rfoundry finished flashing {image.commit[:8]}, but the radio "
                "did not answer the identity read afterwards, so the install "
                "is not confirmed. Power-cycle the radio and run this command "
                "again without --confirm: rfoundry's first lines show the "
                f"commit the radio is running. ({str(exc).strip().splitlines()[-1]})"
            ) from exc
        if not reported or not image.commit.startswith(reported.lower()):
            self._record(
                "firmware-install",
                "failure",
                flash,
                artifacts,
                f"sent {image.commit[:8]}, radio reports '{reported}'",
            )
            raise RadioFoundryError(
                f"flashed {image.commit[:8]}, but the radio reports firmware "
                f"'{reported or 'nothing'}'; the install is not confirmed"
            )
        self._record(
            "firmware-install",
            "success",
            flash,
            artifacts,
            f"radio reports {reported}, SHA-256 {image.sha256}",
        )
        return True
