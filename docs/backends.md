# Exporters and programming backends

A resolved codeplug leaves codeplugger one of two ways: as a file an external
CPS tool imports, or through a programming backend that drives the radio
itself. The GPL tools (`chirp-writer`, `dmrconf`, `p64tool`) are reached as
separate processes, never imports; `benlink` is Apache-2.0 and is imported;
RadioFoundry's MIT-licensed CPS tools are run out of a checkout of that
project. Every write is gated: an explicit `confirm`, a backup taken before
anything is overwritten, and a read-back afterwards. `codeplugger program`
wires these gates for you; this page documents each path for when you need the
pieces directly.

| Radio family | Exporter | Backend | Write verified on hardware |
|---|---|---|---|
| Analog (CHIRP-supported) | CHIRP CSV | `chirp-writer` | FT-2800M, BF-1909 (driver round trip) |
| Baofeng DM-32 | qdmr YAML | `dmrconf` | yes |
| DM-1701, OpenGD77 | qdmr YAML | `dmrconf` | DM-1701 OEM, RT3S OpenGD77 |
| RadioFoundry (DM-1701, RT3S, DM-32UV) | qdmr YAML | `radiofoundry-cps` | DM-1701, DM-32UV |
| Retevis MateTalk P4 | P4 TOML | `p64tool` | yes |
| Benshi (VR-N76, UV-Pro) | benlink plan | `benlink` | no |

Which backend a radio gets is decided by the blocks in its
`capabilities.json` (`chirp`, `benlink`, `radiofoundry_cps`, `dmrconf`,
`p64tool`), and `codeplugger radios` prints the answer for every radio. A
radio that carries both a `radiofoundry_cps` and a `dmrconf` block resolves to
`radiofoundry-cps`.

Per-radio status, with the evidence behind each badge, is on the
[project site](https://codeplugger.chicagooffline.com/) and in
[plan.md](plan.md).

## CHIRP CSV and `chirp-writer`

For analog radios codeplugger emits CHIRP-compatible CSV. That CSV can either
be imported in the CHIRP GUI and uploaded from there, or handed to the gated
`chirp-writer` backend, which programs the radio without a GUI step.

Generate CHIRP CSV from a validated profile:

```bash
uv run codeplugger-profile path/to/profile.yml \
  --ssrf-root ../ssrf-lite/ssrf \
  --ssrf-root ../chioff-ssrf-test/ssrf \
  --output-format chirp-csv > output.csv
```

Then import `output.csv` in CHIRP and upload from CHIRP to the radio.

Notes:

- CHIRP CSV export supports analog channels only: FM, NFM, and receive-only
  AM. NFM is treated as a bandwidth of FM, so an NFM channel always exports
  narrow, even when its SSRF record publishes a wide bandwidth.
- An AM channel that is transmit-permitted fails export, as does any other
  mode (DMR, for example), each with an explicit error.
- Channel order in the CSV matches resolved profile order.
- Scan exclusion is set per assignment through `extensions.chirp`; see
  [profiles.md](profiles.md#excluding-channels-from-scan-chirp).

### Headless writes

CHIRP is GPL-3 and codeplugger is Apache-2.0, so CHIRP is reached the same way
`dmrconf` and `p64tool` are: as a separate process, never an import. The
[`chirp-writer`](https://github.com/Chicago-Offline/chirp-writer) helper does
the CHIRP-linked work and must be installed separately, in an environment where
`chirp` is importable. CHIRP's own `chirpc` cannot substitute for it: `chirpc`
never applies the driver's baud rate when opening the port, and it has no
CSV-import path at all.

Which driver addresses a radio lives in that radio's `capabilities.json`:

```json
"chirp": {
  "driver": "Yaesu_VX-177",
  "model": "Yaesu VX-177",
  "clone_mode": "manual"
}
```

`model` is the identity the connected radio must report, which is often not the
name on the case: an FT-277R reports as a Yaesu VX-177. `clone_mode` is
`manual` when an operator must put the radio into clone mode for every
transfer, and `on_demand` when the radio answers whenever the cable is
connected.

```python
from pathlib import Path
import json

from codeplugger.artifacts import ArtifactStore
from codeplugger.backends.chirp import ChirpTarget, ChirpWriter

capabilities = json.loads(Path("radios/retevis_c64/capabilities.json").read_text())
target = ChirpTarget.from_capabilities(capabilities)
store = ArtifactStore(Path("path/to/profiles"), "retevis_c64", "jhm_c64_01")

ChirpWriter(artifact_store=store).write(
    Path("output.csv"),
    "/dev/cu.usbserial-110",
    target=target,
    backup=Path("before.img"),
    read_back=Path("after.img"),
    confirm=True,
)
```

The gates, in order: `confirm=True`; a `read_back` path unless `verify=False`
is passed explicitly; and, inside the helper, a mandatory pre-write backup
whose reported model must match `target.model`. Because the backup download
happens before the upload, a wrong radio is rejected before anything is
written. Afterwards the helper re-reads the radio and diffs it per channel
against what was sent; any mismatch raises rather than returning quietly.
Unlisted memories are erased, since the generated codeplug is the whole truth
for that radio.

A radio whose capabilities carry no `chirp` block is refused rather than
addressed with a guessed driver.

## qdmr YAML and `dmrconf`

The qdmr YAML exporter produces a codeplug for qdmr's `dmrconf` command-line
tool. Radio-wide settings and DMR APRS go through `extensions.qdmr` in the
profile; see [profiles.md](profiles.md#qdmr-settings-and-dmr-aprs-dm-32).

When an instance registry is supplied, every registered radio's DMR ID is
added as a private-call contact so other radios in the fleet show a name
instead of a number. That covers each entry in a radio's `dmr_ids` list as
well as its primary `dmr_id`: a secondary identity is named from its `name`,
falling back to its `key`.

The `dmrconf` backend wraps the external binary. Its write gates, in order:
`confirm=True`; a headless `dmrconf verify` against the radio key, because
dmrconf's own write-time check does not abort; `detect` must report the
expected device name; and a full `read` into the backup path before anything
is overwritten. Neither the backup nor the read-back path may already exist,
so one session cannot destroy the record of an earlier one.

`--port` is passed to dmrconf as `--device`, stripped of `/dev/` because qdmr
matches on the bare port name. It is required on macOS for open-firmware
radios: the one USB CDC port shows up as both `cu.*` and `tty.*`, and dmrconf
refuses to pick between them. `verify` never takes the device; it is offline.
`--init-codeplug` is forwarded for the first write after flashing open
firmware, whose empty image dmrconf cannot decode.

The read-back is an archived post-write image, not a verification: dmrconf
takes YAML in and gives a device image back, so there is nothing to diff it
against the way the CHIRP backend can. It proves the radio still reads after
the write and gives a recovery and audit artifact; it does not prove the write
was correct. Open-firmware radios reboot on dmrconf's closing control command
and vanish from USB for a few seconds, so the read-back is retried before it
is reported as a failure.

## qdmr YAML and `radiofoundry-cps`

[RadioFoundry](https://radiofoundry.org/) is MIT-licensed multi-mode firmware
for the Baofeng DM-1701, the Retevis RT3S and the Baofeng DM-32UV. It stores
its codeplug in the OpenGD77 image layout, so a RadioFoundry radio is a
separate radio id (`*_radiofoundry`) with OpenGD77 limits, not a flag on the
OEM entry, and it takes the same qdmr YAML export as the other DMR radios.
What differs is the transport. `codeplugger program` writes these radios with
the `radiofoundry-cps` backend, which drives RadioFoundry's own
`tools/cps_client.py` instead of letting `dmrconf` talk to the radio:

- The DM-32UV is only reachable this way. It has no USB of its own, and
  RadioFoundry keeps the image 7 MB into the data flash (wire offset
  `0x700000`), where qdmr's driver cannot address it. Before this backend the
  entry was export-only.
- dmrconf's transport is unreliable against this firmware. The radio reboots
  and drops off USB for several seconds when a session closes, so a cold read
  fails with `Device not configured`.
- `cps_client verify` compares the radio against an image. dmrconf has no
  equivalent, and its read-back is only an archive.

`dmrconf` is still required, for encoding only. Rendering YAML into an image
stays with qdmr's encoder, reached through RadioFoundry's
`tools/codeplug_port.py`. That module undoes two things the encoder does: it
writes a channel's TX contact or its group list but never both, so the
contact is put back, and it gives every contact a TS1 override that the
firmware prefers to the channel's own timeslot, so the override is cleared.
The backend imports that module from the checkout rather than keeping a copy
of it. Its optional group-list cleanup is switched off: it mangles the
block-style `groupLists` qdmr 0.15.1 exports and drops every list.

Upstream finds channels and contacts by their indentation, as qdmr writes
them, and reads a list whose items start in column zero as empty. Codeplugger
writes its export that way, so the backend hands upstream a re-indented copy
(`export-qdmr-style.yaml` in the work directory), and then compares the
encoded result with the export itself (gate 6).

What it needs:

- A RadioFoundry checkout containing `tools/cps_client.py`, found through
  `--rfoundry-root`, then `$RFOUNDRY_ROOT`, then a `RadioFoundry` directory
  next to the codeplugger checkout. The checkout's `.venv/bin/python` is used
  when it exists, since that is where its dependencies are installed.
- That checkout at a revision a write has been verified against, currently
  only `62db1bae`, with no tracked file under `tools/` modified. The backend
  runs and imports upstream's tools from the checkout, so a `git pull` there
  changes what is sent to the radio. A write from any other revision, an
  edited `tools/`, or a directory that is not a git checkout is refused
  before the radio is contacted, unless `--allow-unverified-rfoundry` is
  passed. Reads are not gated. The list is `VERIFIED_REVISIONS` in
  `backends/radiofoundry.py`; add a commit only after a write through it has
  read back clean.
- The radio running firmware at one of the same verified revisions. The
  codeplug layout, the regions a write may touch and the wire offset are the
  firmware's to define, so the list that pins the tools pins the firmware
  too. The radio reports the commit it was built from in `cps_client info`;
  a write to any other commit, to a build from a modified tree (`-dirty`), or
  to a radio that reports none is refused before the backup is read, unless
  `--allow-unverified-firmware` is passed.
  [`codeplugger firmware`](#radiofoundry-firmware-firmware-build-and-firmware-install)
  builds and installs a verified revision.
- `dmrconf` on the path, or named with `--dmrconf`.
- `--port` for a radio on a programming cable, which means every DM-32UV.
  Without it `cps_client` only finds a single USB `1FC9:0094` device, which is
  how the DM-1701 and RT3S enumerate.

`--init-codeplug` belongs to the `dmrconf` backend and has no effect here.

```bash
uv run codeplugger program --radio baofeng_dm32_radiofoundry \
  --profile path/to/profile.yml \
  --rfoundry-root ../RadioFoundry \
  --port /dev/cu.usbserial-2120 --confirm
```

The radio's `capabilities.json` says how to address it:

```json
"radiofoundry_cps": {
  "dmrconf_radio_key": "openuv380",
  "regions": "codeplug",
  "offset": "0x700000"
}
```

| Field | Meaning |
|---|---|
| `dmrconf_radio_key` | qdmr radio key for the encode and decode legs only, never for transport. Required. |
| `regions` | Flash regions `cps_client` moves. The default, `codeplug`, covers channels, zones, contacts and group lists and leaves calibration and the radio's own settings alone. |
| `offset` | Base address of the image on the wire, as a hex string, when the firmware does not map it at zero. The DM-32UV needs `0x700000`. |
| `board` | Board id passed to `cps_client --board`. Omit it to let the client derive one from the radio type. |
| `model` | Substring the radio must report in `cps_client info` before a write. Set it only from a string read off real hardware; only the DM-1701 has one. |
| `block` | Bytes per CPS data request, 1 to 32. Omit it unless a cable cannot hold the default 32-byte block. |

The write gates, in order:

1. `confirm=True`, and a backup path that does not already exist.
2. The RadioFoundry checkout must be at a verified revision with `tools/`
   unmodified, or the run must opt in. Either way the revision is written to
   the operation log as a `revision` entry, so the log names the code that
   produced a write.
3. `cps_client info` must answer, and the reported model must contain `model`
   when the entry declares one. The identity read is retried, because the
   link is not always awake on the first frame. A radio reporting radio type 6
   skips the model check, because 6 is what the firmware sends for any board
   that declares no type of its own (the DM-32UV is one), so it identifies
   nothing.
4. The firmware commit the radio reported in that same `info` must be a
   verified revision, or the run must opt in. The commit and the build stamp
   go to the operation log as a `firmware` entry either way, so the log names
   the firmware a write went to as well as the tools that sent it.
5. A full read of the configured regions into the backup, retried across the
   post-session reboot.
6. The export is encoded and flattened into the image the CPS wire wants,
   and the image is decoded and compared with the export. An image in which
   a channel has lost or changed its TX contact, or a contact has a timeslot
   override the export did not ask for, is refused before anything is
   written. The read-back checks below compare the radio with the image, so
   this is the only gate that compares it with what was asked for.
7. The write. A serial fault mid-write is retried up to three times; a resumed
   attempt only re-sends sectors that still differ. A refusal from the radio
   is not retried.
8. A read-back into the read-back path, with the same retry as the backup.
9. `cps_client verify`, a byte-for-byte compare. If it disagrees, the
   read-back is decoded with `dmrconf` and compared against the codeplug that
   was sent, and only a mismatch there fails the write.

The fallback in step 9 exists because a byte compare flags good writes. On a
DM-1701 whose decoded read-back was identical to the YAML decoded from the
image, the compare
still reported 8,634 differing bytes: 26 in the VFO A scratch area, which the
radio rewrites, and 8,608 of padding between image sections that is never
sent. The decoded compare checks channel, zone, contact and group-list counts
first; matching counts with differing YAML text still pass, and the output and
the operation log say which of the two it was.

**Hardware-verified 2026-12-01** on the first two radios that were tried:

- DM-32UV (`eam_dm32_02`, over a USB-serial programming cable): 279 channels,
  30 zones, 23 contacts and 5 group lists written at offset `0x700000`. The
  pre-write backup and the read-back were both 1,179,648 bytes, and the
  decoded read-back was identical to the encoded image.
- DM-1701: the same codeplug shape, with the decoded read-back identical to
  the encoded image line for line. This is the write the byte-compare figures
  above come from.

Both ran RadioFoundry at git `62db1bae`. The DM-32's progress bar is not
evidence either way: it sat at 5% long after a read had finished on disk.

**Those writes went through the old path, and one has been checked.** They
predate gate 6 and the re-indented export, and "identical" above means
identical to the encoded image, not to the export. An RT3S programmed the
same way on 2026-12-02 read back clean while holding 9 of the profile's 38 TX
contacts and a TS1 override on all 23 contacts; RadioFoundry's spec says a
channel without a contact talks to TG 9. A DM-32UV carrying the 279-channel
bench codeplug was then read before being re-programmed: none of its 31 DMR
channels with a group list had a TX contact, and all 23 contacts carried the
TS1 override. The DM-1701 went through the same path and has not been read
back; it should be re-programmed.

**Hardware-verified 2026-12-02 with the fix**, on two radios carrying the
same codeplug (232 channels, 8 zones, 23 contacts, 5 group lists), each
passing the firmware gate (4) on `git=62db1bae`, `build=20261130182236`:

- RT3S (`eam_rt3s_01`, USB): upstream cleared the 23 overrides and put 29
  contacts back, the write changed 52 bytes, and the byte-for-byte verify
  passed. This was the first `program --confirm` through the firmware gate,
  after `firmware install` had put that commit on the radio; before the
  install the same radio reported `acd7cd69` and the check refused it.
- DM-32UV (`eam_dm32_03`, programming cable, offset `0x700000`): the write
  took 35 seconds and the whole run under two minutes. The byte compare
  differed in 4,541 bytes, 29 in the VFO scratch area and 4,512 of padding
  at `0x020000`, all equal to the pre-write backup, and the decoded compare
  was identical.

For both, the read-back decoded and compared with the export shows no
differences: 38 of 38 TX contacts and no timeslot overrides. The two exports
are the same document, so the two radios hold the same codeplug.

When the port cannot be opened at all (`Resource busy`), another program has
it. On the bench Mac that was `gpsd`, started by a LaunchDaemon configured
for the device name the radio happened to get; it runs as another user, so
`lsof` does not show it without `sudo`. The RT3S then answered nothing over
CPS or the debug link until it was reset and recabled.

When a cabled radio answers nothing, `tools/dm32_cps_probe.py PORT` separates
the two directions of the link. It sends commands that change the radio's
display, so the screen shows whether host-to-radio works without needing a
reply. Run it with the RadioFoundry checkout's interpreter, which has
`pyserial`.

P25, NXDN and Tier III channels are not representable through this path;
RadioFoundry carries them in a YAML block qdmr ignores. `dmrconf verify
--radio=opengd77` checks the exported YAML offline, and RadioFoundry's manual
routes still accept the same file: `tools/dm32_migrate.py restore --yaml FILE`
over the programming cable, or the browser Codeplug Editor.

### Through `dmrconf` instead

The DM-1701 and RT3S entries also keep a `dmrconf` block (key `openuv380`),
because they enumerate as USB `1FC9:0094` and answer qdmr's open-firmware CPS
protocol, with `detect` reporting `Open MD-UV380` as OpenGD77 does. That path
is what first wrote a RadioFoundry radio, on 2026-11-30: a 278-channel,
30-zone write to a DM-1701 through `codeplugger program --port
/dev/cu.usbmodem21101 --confirm`, read back and decoded to the same channels,
zones and TG lists as an offline encode of the sent YAML. The one decoded
difference was contact `timeSlotOverride` reading `None` where qdmr encodes
`TS1`; RadioFoundry's qdmr-yaml spec says that is how it reads a contact
without an `openGD77` block. `codeplugger program` no longer takes this path
for these radios, but the `dmrconf` backend can still be driven directly.

## RadioFoundry firmware: `firmware build` and `firmware install`

A codeplug is written into a layout the firmware defines, so a radio is only
reproducible when its firmware is pinned as well. `codeplugger firmware`
builds a RadioFoundry radio's firmware from one commit and flashes it, and
`program` refuses a radio whose firmware is not a verified revision (gate 4
above). Which commits count is `VERIFIED_REVISIONS`, the list that already
pins the checkout, so one list covers both ends of the cable.

A radio opts in by naming its RadioFoundry board in `capabilities.json`:

```json
"radiofoundry_firmware": {
  "board": "dm32"
}
```

`board` is the directory under `boards/` in a RadioFoundry checkout, built
with the board's default options: `dm32`, `dm1701`, and `mduv380` for the
RT3S. It is separate from `radiofoundry_cps.board` on purpose, because that
field changes which regions a codeplug write protects.

### Building

```bash
uv run codeplugger firmware build --radio baofeng_dm32_radiofoundry
```

No radio is involved. The build needs a container engine (`--docker`,
default `docker`) and a RadioFoundry checkout with its submodules fetched,
and does this:

1. Clones the checkout at one commit into
   `~/.cache/codeplugger/firmware/build/<commit>`, with the submodules cloned
   from the checkout's own copies at the commits the superproject pins. The
   default commit is the newest verified revision; `--commit` names another.
   Nothing is compiled in the checkout itself, so uncommitted changes, a
   moved HEAD and an old `build/` directory cannot reach the image. The clone
   is replaced on every build.
2. Reads the toolchain that commit pins in
   `platform/<platform>/platform.toml` and runs `make BOARD=<board>` in a
   `linux/amd64` container. The DM-32UV builds in the pinned C-SKY image,
   which is a complete build environment. For the DM-1701 and RT3S upstream
   pins the Arm toolchain by digest as an image holding only the compiler
   tree, which its CI copies onto an Ubuntu runner; the build copies that
   tree into the cache once and mounts it into the same C-SKY image, the one
   runnable build environment upstream pins.
3. Refuses an image that is not stamped with the clean commit. Upstream's
   Makefile stamps a clean tree with the commit's time and a modified one
   with the clock, so a `-dirty` stamp means the bytes depend on when it was
   built.
4. Packages the image with upstream's `tools/release.py` into
   `.artifacts/<radio>/firmware/<commit>/`: the image, its manifest,
   `SHA256SUMS` and `build.log`. The manifest carries the full commit, the
   image's SHA-256 and the compiler's version line.
5. Compares the image's SHA-256 with `radios/<radio>/firmware.lock.json`.

| The lock for this commit | Result |
|---|---|
| Holds the same SHA-256 | The build reproduced. Exit 0. |
| Has no entry | Exit 0 with a note; `--update-lock` records the image. |
| Holds a different SHA-256 | Error, exit 1. `--update-lock` never replaces an entry. |

The packaged version label is `codeplugger-<commit>`, as in
`rfoundry-dm32-codeplugger-62db1bae.bin`. The label is in the manifest and
the file names only, never in the image, so it does not change the hash.

What is and is not pinned:

- Pinned: the source commit and its submodules, the compiler, and the
  resulting image. The Arm toolchain is pinned by digest. The C-SKY image is
  pinned upstream by tag only, so the image ID that actually ran is written
  to the operation log, and a changed compiler shows up as a lock mismatch.
- Not pinned: the AMBE codec, which is never part of a build and comes from
  the radio or from a stock firmware file at install time, and the radio's
  calibration.
- `--build-image` builds in another image. The result then only matches the
  lock if the compiler produces the same bytes.

**Reproduced 2026-12-02** on an Apple silicon Mac (Docker 29.9.3, amd64
emulated), at `62db1bae`:

| Radio | Board | Compiler | Bytes | SHA-256 |
|---|---|---|---|---|
| DM-32UV | `dm32` | csky-elf-gcc 14.2.0 | 777,592 | `1b69a27841f6c1d3e926b4b859e024bb7c0fe813b0046def4c012c541fe7cc95` |
| DM-1701 | `dm1701` | Arm GNU Toolchain 13.3.Rel1 | 704,852 | `37e475ebe70bdfaced85039b00a01ae2ecf6be0a39e8326e76aec32083414658` |
| RT3S | `mduv380` | Arm GNU Toolchain 13.3.Rel1 | 706,132 | `30a1d79f48f8daace3734e63e10c8acb7065af7f314c9321a09ad93307e38bb1` |

The DM-32UV and DM-1701 images came out identical from clones at three
different paths, and the RT3S image from two builds at one path.
RadioFoundry has published no release to compare against, so these hashes
show the build is repeatable here, not that it equals an upstream artifact.
Only the RT3S image has been flashed to a radio (below).

Under emulation a parallel Arm build stops at the link: GCC 13's LTO step
takes inherited file descriptors for make's jobserver and aborts in
`return_token`. The build therefore runs `make -j` first and, if that fails,
`make` serially, which only redoes what is missing. The image is the same
either way; a real compile error fails both runs.

### Installing

```bash
# Show rfoundry's plan; nothing is written
uv run codeplugger firmware install --radio baofeng_dm32_radiofoundry \
  --port /dev/cu.usbserial-2120

# Flash, then confirm what the radio reports
uv run codeplugger firmware install --radio baofeng_dm32_radiofoundry \
  --port /dev/cu.usbserial-2120 --confirm
```

Flashing is done by upstream's `rfoundry`, run from `tools/rfoundry` in the
checkout. It knows each board's bootloader route, keeps the radio's codec or
writes it from `--stock`, and erases only the sectors it needs. The
interpreter that runs it (the checkout's `.venv/bin/python` when there is
one) needs rfoundry's own dependencies: `pyusb`, `libusb-package`,
`pyserial` and `certifi`. Where neither environment has them, `uv run --with
pyserial --with pyusb --with libusb-package --with certifi codeplugger
firmware install ...` supplies them for one run. Without `--image`, the
build of the newest verified revision under `--artifact-root` is used.

The gates, in order:

1. The image's manifest must describe the image beside it, and its board
   must be the radio's.
2. The image must be the locked build of a verified revision: its commit is
   in `VERIFIED_REVISIONS` and its SHA-256 is the one `firmware.lock.json`
   holds for that commit. `--allow-unverified-firmware` opts in.
3. The checkout must be at a verified revision with `tools/` unmodified, as
   for a codeplug write, because `rfoundry` is run from it.
   `--allow-unverified-rfoundry` opts in.
4. `rfoundry flash --dry-run` prints the plan: which sectors are erased and
   written, and what happens to the codec. Without `--confirm` it stops here.
5. `rfoundry flash` runs attached to the terminal. It asks for the
   bootloader keys to be held at the radio and for a last confirmation, so
   this step cannot run unattended.
6. `cps_client info` must then report the commit that was sent. rfoundry
   exiting cleanly is not treated as the radio running the new firmware.

Each step is written to `.artifacts/<radio>/firmware/operations.jsonl`.

`rfoundry` reports every flash to the RadioFoundry project: the radio model,
the firmware's version label, variant and feature list, and whether it
succeeded. That is left on, and the `codeplugger-<commit>` label is what
marks an install as made through codeplugger, since the report has no field
for the calling tool. Setting `REPORTING=0` in the environment turns the
report off.

**Hardware-verified 2026-12-02 on the RT3S**, once. The radio was running
`acd7cd69`, so the install was a downgrade to `62db1bae`. rfoundry found it
over the debug link, kept its codec (`mduv380-1926-s11`), erased sectors 3
to 9 and wrote 690 blocks through the bootloader, and left codec sectors 10
and 11 and the bootloader alone. The radio restarted reporting `62db1bae`
with DMR voice ready, codeplugger's read-back (gate 6) confirmed the commit,
and a separate identity read afterwards gave `git=62db1bae`,
`build=20261130182236`, which passes the firmware gate. That build stamp is
the commit's time, not the time of the build two days later, which is the
property the reproducible build depends on.

What that run does not cover:

- It was the second attempt. On the first the radio was not ready when
  rfoundry went to flash, and the run stopped within a second of the plan
  with nothing written; the operator started over.
- The DM-32UV, which flashes over the programming cable by a different
  route, and the DM-1701 have not been flashed through this command. The
  DM-1701 image has only been through rfoundry's simulated flash.

A codeplug was then written to that RT3S with `program --confirm`, which is
the write recorded under `radiofoundry-cps` above.

A plan-only run saves a copy of the radio's codec on the computer, in
rfoundry's settings folder, the first time it sees the radio.

## P4 TOML and `p64tool`

The P4 exporter requires a TOML file produced by `p64tool decode` as its
baseline. It updates resolved channel and zone records in place and preserves
radio-wide settings, existing contacts, RX groups, and fields codeplugger does
not yet model. It can also explicitly set analog bandwidth, clear unused
channel/zone slots, and add contacts from a fleet registry:

```python
from codeplugger.exporters.p64_toml import p64_toml_from_resolved

output = p64_toml_from_resolved(
  resolved,
  baseline_toml,
  fleet_instances=registry["instances"],
  clear_unused_channels=True,
  analog_bandwidth_khz=25.0,
  digital_contact_index=1,
  digital_rx_group_index=1,
)
```

When `fleet_instances` is supplied, the target radio's `dmr_id` becomes
`general.radio_dmr_id` and each registry radio is appended as a private
contact. Contact and RX-group indices must refer to records already present in
the baseline; the exporter does not invent talkgroup semantics.

The external `p64tool` backend wrapper provides read-only `info`, `read`, and
`roundtrip` operations plus an explicit `confirm=True` write operation. The
write takes a mandatory raw backup first, refusing a path that already exists,
and always uses p64tool's known-firmware gate and read-back verification by
default.

## benlink plan and the `benlink` backend

Benshi radios (BTECH UV-Pro, Vero VR-N76) are programmed over Bluetooth
through [benlink](https://github.com/khusmann/benlink), installed with the
`benlink` extra. The exporter produces a region plan: these radios scope
channels to regions rather than a global pool, so an assignment repeated
across zones gets a slot in each region.

The backend's write gates, in order: `confirm=True`; a radio whose
capabilities are not marked `hardware_verified` additionally requires
`allow_unverified=True`; and the connected radio's self-reported region and
channel counts are checked against the plan before anything is written. No
codeplugger-generated plan has yet been written to a physical Benshi radio,
which is why no entry in that family carries `hardware_verified` and the site
flags their downloads.
