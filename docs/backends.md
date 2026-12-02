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
`tools/codeplug_port.py`, which puts back the TX contacts that encoder drops
from DMR channels. The backend imports that module from the checkout rather
than keeping a copy of it. Its optional group-list cleanup is switched off: it
mangles the block-style `groupLists` qdmr 0.15.1 exports and drops every list.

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
4. A full read of the configured regions into the backup, retried across the
   post-session reboot.
5. The export is encoded and flattened into the image the CPS wire wants.
6. The write. A serial fault mid-write is retried up to three times; a resumed
   attempt only re-sends sectors that still differ. A refusal from the radio
   is not retried.
7. A read-back into the read-back path, with the same retry as the backup.
8. `cps_client verify`, a byte-for-byte compare. If it disagrees, the
   read-back is decoded with `dmrconf` and compared against the codeplug that
   was sent, and only a mismatch there fails the write.

The fallback in step 8 exists because a byte compare flags good writes. On a
DM-1701 whose decoded read-back was identical to the YAML sent, the compare
still reported 8,634 differing bytes: 26 in the VFO A scratch area, which the
radio rewrites, and 8,608 of padding between image sections that is never
sent. The decoded compare checks channel, zone, contact and group-list counts
first; matching counts with differing YAML text still pass, and the output and
the operation log say which of the two it was.

**Hardware-verified 2026-12-01** on both radios that have been tried:

- DM-32UV (`eam_dm32_02`, over a USB-serial programming cable): 279 channels,
  30 zones, 23 contacts and 5 group lists written at offset `0x700000`. The
  pre-write backup and the read-back were both 1,179,648 bytes, and the
  decoded read-back was identical to the codeplug sent.
- DM-1701: the same codeplug shape, with the decoded read-back identical to
  the YAML sent line for line. This is the write the byte-compare figures
  above come from.

Both ran RadioFoundry at git `62db1bae`. The RT3S entry has not been written
on this firmware. The DM-32's progress bar is not evidence either way: it sat
at 5% long after a read had finished on disk.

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
