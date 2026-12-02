# Profiles

A profile selects ordered SSRF assignments by stable ID and groups them into
ordered zones for one target radio. This page covers the file format,
per-assignment settings, RX groups and scan lists, inheritance, how SSRF data
is located and layered, exporter extensions, and the optional instance
registry. Starter profiles live in
[../examples/](../examples/README.md).

## Profile format

Profile version `0.1`:

```yaml
$schema: "https://raw.githubusercontent.com/Chicago-Offline/codeplugger/main/schemas/profile-0.1.schema.json"
version: "0.1"
id: "dm32_reference"
name: "DM-32 reference"
radio: "baofeng_dm32"
radio_instance: "dm32_reference_01"
zones:
  - id: "reference"
    name: "Reference"
    assignments:
      - "asg_fixture_reference_simplex"
      - "asg_wx1"
```

`radio` identifies the radio model and `radio_instance` identifies the specific
physical radio receiving the generated codeplug. The instance ID is arbitrary
but stable, such as `dm32_green_01` or `d01`. Profiles that omit it retain
backward compatibility by using their profile `id` as the instance ID.

Profiles contain selection and ordering policy, not RF facts or per-user DMR
identities. Display-name or RF changes belong in an SSRF overlay, and DMR IDs
belong in the instance registry. Version `0.1` selects assignments by explicit
ID only: there are no selectors, and button mappings and display settings are
not part of the schema. Settings one exporter understands go through
[`extensions`](#exporter-extensions).

An assignment may appear in more than one zone. A repeat is the same channel
shown in another zone: it takes no new channel number and counts once against
the radio's channel limit, but against each zone's per-zone limit. Every
occurrence must ask for the same channel (identical per-assignment settings),
and a repeat inside a single zone is rejected.

## Per-assignment settings

A bare string selects an assignment as SSRF describes it. The object form
selects the same assignment and adjusts how it lands on this radio:

```yaml
zones:
  - id: "ham"
    name: "Ham"
    assignments:
      - "us_ham_vhf_call"
      - id: "asgn_murs_4"
        display_name: "MURS 4 Blue Dot"
      - id: "asg_dmr_smpx_446500"
        contact: "ct_dmr_simplex"
        rx_group: "simplex"
      - id: "asgn_gmrs_01"
        tx_permitted: false
```

| Key | Meaning |
|---|---|
| `id` | The SSRF assignment ID. Required, along with at least one other key. |
| `display_name` | Channel name on this radio only; the SSRF record is unchanged. |
| `contact` | SSRF contact ID used as the DMR TX contact. Its `default_timeslot` places the channel on a slot. |
| `rx_group` | ID of one of the profile's [`rx_groups`](#rx-groups-and-scan-lists). |
| `scan_list` | ID of one of the profile's [`scan_lists`](#rx-groups-and-scan-lists). |
| `timeslot` | DMR timeslot, `1` or `2`. Must be a slot the SSRF chain declares; overrides the contact's default. |
| `dmr_id` | Key of one of the radio instance's [`dmr_ids`](#multiple-dmr-ids), overriding the zone and instance defaults. |
| `tx_permitted` | Only `false` is accepted. Makes the channel [receive-only](#receive-only-channels) on this radio. |
| `extensions` | Exporter-native settings; see [Exporter extensions](#exporter-extensions). |

A zone may also carry `dmr_id`, which sets the default identity for every
assignment in it.

A `{next_channel: N}` entry in an assignment list is a spacer, not a channel:
the next assignment takes channel number `N`. Numbers can only move forward,
and the radio's channel limit applies to the highest number reached rather
than to how many channels are filled. Only formats that store a channel number
can keep the gap. CHIRP CSV does; the qdmr YAML, P4 TOML and benlink plan
exporters reject a profile with spacers rather than silently renumber it.

### Receive-only channels

Transmit permission is derived from SSRF: an assignment is transmittable when
it is a simplex or calling channel, or when the station it reaches listens on
a frequency of its own, as a repeater does. A broadcast such as NOAA weather
is not. A profile can take the permission away for one radio, and cannot grant
it:

```yaml
      - id: "asgn_gmrs_01"
        tx_permitted: false
```

Use it where the assignment is transmittable but this radio or its operator
should only listen, such as GMRS channels on a radio that is not certified for
that service. The channel is then exempt from the radio's transmit band check,
so it validates on a radio that can receive the frequency but declares the
band `rx_only`. `tx_permitted: true` is a validation error rather than a
no-op, so a band-check failure cannot be cleared by asserting a permission.

How firmly the radio enforces it depends on the export. qdmr YAML marks the
channel `rxOnly`, P4 TOML marks it `rx_only`, and the benlink plan sets the
radio's transmit-disable bit. CHIRP CSV has no transmit-inhibit field, so the
channel is written as an ordinary simplex memory and nothing in the radio
stops it keying up; there the setting records intent and satisfies validation,
and that is all.

## RX groups and scan lists

Talkgroups are SSRF facts. Grouping them, and choosing which channels scan
together, is profile policy:

```yaml
rx_groups:
  - id: "simplex"
    name: "Simplex"
    contacts: ["ct_dmr_simplex"]
scan_lists:
  - id: "local"
    name: "Local"
    channels: ["us_ham_vhf_call", "asg_dmr_smpx_446500"]
```

An RX group's `contacts` are SSRF contact IDs and must be group calls. A scan
list's `channels` are assignment IDs that are also selected in a zone. A
channel is given the RX group and the scan list it uses through its
assignment's `rx_group` and `scan_list` keys. Both kinds of list are checked
against the radio's limits, and a radio that declares `max_scan_lists: 0` (the
OpenGD77 and RadioFoundry entries, which scan by zone) rejects a profile that
carries any. Scan lists are membership only; there are no priority channels.

## Inheritance

Profiles may inherit from another profile in the same directory or a relative
path. A parent that names a `radio` constrains the child to that radio; a
parent that names none is an abstract base, reusable on any radio that can
hold it, and the child supplies both `radio` and `radio_instance`. The child's
`id` and optional `radio_instance` are never inherited. Scalar values in the
child replace the parent. Lists of objects with an `id` are merged by ID, with
child fields patching matching objects and new objects appended. Use
`zones_only` or `omit_zones` for a child variant that keeps only part of the
parent's zones:

```yaml
version: "0.1"
id: "dm32_lite"
name: "DM-32 lite"
radio: "baofeng_dm32"
radio_instance: "dm32_white_01"
extends: "dm32_base.yml"
zones_only: ["reference"]
```

`examples/usecases/` uses abstract bases to describe a radio by what it is for
-- a GMRS handheld, a MURS handheld, a PMR446 handheld, a marine VHF set, or
all of them at once -- so the same zone layout can be programmed onto any
radio with the capacity for it.

Inheritance cycles, unknown zones, mismatched radios, and excessively deep
inheritance chains are rejected. Review the fully merged profile with:

```bash
uv run codeplugger-profile path/to/profile.yml --print-merged-profile
```

## SSRF roots

Validate a profile against authoritative data and radio limits. With no
`--ssrf-root`, codeplugger reads the `ssrf-lite` data shipped inside the
installed dependency, so a plain install is enough for profiles that only
select published assignments:

```bash
uv run codeplugger-profile path/to/profile.yml
```

Pass `--ssrf-root` explicitly, in precedence order, to use a local `ssrf-lite`
checkout or to layer overlays on top of it. Explicit roots replace the
installed default rather than extending it:

```bash
uv run codeplugger-profile path/to/profile.yml \
  --ssrf-root ../ssrf-lite/ssrf \
  --ssrf-root ../chioff-ssrf-test/ssrf
```

A root can pin its own place in the merge with a `_root.yml` declaration, in
which case `--ssrf-root` order no longer matters for it (higher precedence
wins; duplicate values are rejected):

```yaml
# ../chioff-ssrf-test/ssrf/_root.yml
ssrf_root:
  id: chioff_test_overlay
  precedence: 100
```

A profile collection passed to `--profile` as a git URL or directory may ship
SSRF data of its own under `ssrf/`; it is used as an overlay automatically.

## Starting from a radio you already have

`codeplugger import` drafts a profile from a radio that is already programmed.
It reads a file saved from the radio, matches every memory against SSRF, and
writes drafts for a person to review. It does not make a codeplug a data
source: the output is profile and overlay *source*, and the flow stays one-way.

```bash
uv run codeplugger import --radio baofeng_uv5r_mini \
  --image my-radio.csv --out ../my-drafts/uv5r \
  --ssrf-root ../ssrf-lite/ssrf --ssrf-root ../our-ssrf/ssrf
```

`--radio` is required and is never guessed from the file. `--image` is a CHIRP
CSV for now (File > Export to CSV in CHIRP); a binary `.img` is refused,
because decoding one needs CHIRP's GPL drivers. Only radios that export as
CHIRP CSV can be imported so far, and there is no `--port` yet. `--ssrf-root`
works as it does everywhere else: pass your overlays so memories can match
them.

Each memory lands in one of three buckets:

| Bucket | When | What is written |
|---|---|---|
| Exact | Frequency, transmit side, mode, bandwidth and tones agree with one assignment. | The assignment ID in the profile, with the radio's label as `display_name` where it differs. |
| Reconcile | A station record agrees on frequency and on its name, but not on tone or bandwidth. | The assignment ID in the profile, plus an `overrides` entry in `ssrf/reconcile.yml` carrying the radio's values as a proposed correction. |
| Draft | Anything else. | A new station record in `ssrf/drafts.yml` with a TODO, referenced by the profile with `tx_permitted: false`. |

The name is required for a reconcile because frequencies are reused: the same
repeater pair exists in many places with different tones, and a correction
proposed on frequency alone would rewrite somebody else's system. A memory
that shares a frequency with a record but not its name becomes a draft, and
the records on that frequency are listed beside it as leads.

Transmit is withheld on every draft that could transmit. A radio read is not
authority to transmit, so the `tx_permitted: false` line stays until someone
has confirmed the service and licence and removes it. A memory the radio
stores unable to transmit, where SSRF would allow it, also gets
`tx_permitted: false`.

A memory counts as exact if it holds the record's tones or what the CHIRP
exporter writes for them. The two differ where a record lists a tone on
receive only, or a different tone each way: the exporter writes both as
`TSQL`, and CHIRP's `TSQL` sends one tone both ways. Without that allowance a
radio this project programmed would read back as disagreeing with its own
source. The report lists the memories it applied to.

The output directory holds:

- `profile.yml`: one zone, in memory order, with `next_channel` spacers where
  the radio leaves gaps.
- `ssrf/`: an SSRF root holding `reconcile.yml` and `drafts.yml`, written only
  when there is something to put in them. If any root you matched against
  declares a precedence in `_root.yml`, this one declares a higher one so its
  corrections still apply.
- `report.md`: every memory and its bucket, what did not survive the read
  (columns the format has but the importer does not read, settings it cannot
  carry, memories that moved to a different number), and whether the draft
  builds.

That last part is checked, not assumed: after writing the drafts the importer
resolves them the way `build` does and compares each built channel with the
memory it came from. The report ends with the `codeplugger build` command for
the draft, including the `--ssrf-root` for the drafted overlay.

Guardrails:

- The output directory must not exist. Nothing is ever overwritten.
- It may not be inside an SSRF root, the installed `ssrf-lite` data, the
  radio definitions, or a codeplugger checkout.
- A real read carries unpublished frequencies and private channel names, and
  on DMR radios it will carry IDs and contacts. The command warns about this
  every time, and the warning is repeated at the top of the profile, both
  overlay files and the report. Review the drafts before committing or
  sharing any of them.

Profiles number channels from 1 and only upward, so a radio with a channel in
memory 0 imports with its numbering shifted; the report says how many
channels moved.

## The resolved codeplug

Inspect the normalized, exporter-neutral codeplug as deterministic YAML or
JSON:

```bash
uv run codeplugger-profile path/to/profile.yml \
  --ssrf-root ../ssrf-lite/ssrf \
  --ssrf-root ../chioff-ssrf-test/ssrf \
  --output-format yaml
```

The normalized model contains ordered channels and zones, radio-facing RX/TX
frequencies, mode, service, analog tones, overlay-resolved notes, and explicit
TX permission, plus the contacts, RX groups and scan lists the profile uses
and the DMR ID each channel transmits under. It intentionally excludes button
settings and anything specific to one file format; exporters translate this
stable model without participating in input resolution.

## Exporter extensions

Settings that only one exporter understands go under the profile's
`extensions.<exporter>` namespace, either at the top level or on an
assignment. Every other exporter ignores them. Codeplugger rejects assignment
extensions that try to replace generated RF fields.

### Excluding channels from scan (CHIRP)

Analog radios have a single global scan and express membership negatively, per
memory, so there is no scan list to join. Set CHIRP's `Skip` value through an
assignment's `extensions.chirp` namespace:

```yaml
zones:
  - id: main
    name: Main
    assignments:
      - {id: asg_wx1, display_name: "WX 1", extensions: {chirp: {skip: "S"}}}
      - {id: us_ham_vhf_call, display_name: "2MCALL", extensions: {chirp: {skip: "P"}}}
```

`skip` accepts only `""` (scan normally), `"S"` (skip) and `"P"` (priority) —
`chirp_common`'s three values. Individual drivers narrow that set further in
`valid_skips`, which the CSV exporter cannot see, so a value a radio does not
support is caught at import rather than at export.

### qdmr settings and DMR APRS (DM-32)

The qdmr YAML exporter accepts qdmr-native settings and DMR APRS records under
`extensions.qdmr`. Assignment-level qdmr extensions add fields to that
generated channel. For example:

```yaml
extensions:
  qdmr:
    settings:
      introLine1: K9ABC
      boot: {display: Text}
      audio: {fmMicGain: 2, voxDelay: 500 ms}
      dmr: {groupCallMatch: false}
      gnss: {systems: [GPS]}
    contacts:
      - dmr:
          id: aprs_contact
          name: DMR APRS
          ring: false
          type: PrivateCall
          number: 310999
    positioning:
      - dmr:
          id: aprs1
          name: DMR APRS
          period: 5 min
          contact: aprs_contact
zones:
  - id: local
    name: Local
    assignments:
      - id: local_dmr
        extensions:
          qdmr: {aprs: aprs1}
```

Values use qdmr's extensible YAML names and syntax. IDs supplied in
`contacts` and `positioning` must be unique within the generated document.
qdmr currently maps DM-32 boot, audio/VOX, tone, timeout, GNSS, DMR, SMS,
password, and DMR APRS settings. It knows the binary locations of the DM-32
screen colors, brightness, and backlight duration but does not expose them
through its YAML configuration model, so codeplugger cannot set them yet.

## Instance registry

Profiles may declare `radio_instance`, and codeplugger can optionally validate
that identifier against a separate instance registry document:

```yaml
version: "0.1"
instances:
  dm32_green_01:
    radio: baofeng_dm32
    label: "Green DM-32"
    firmware: "DM32.01.L01.048"
```

Use `--instance-registry` to enable this join check:

```bash
uv run codeplugger-profile path/to/profile.yml \
  --instance-registry path/to/instances.yml
```

When enabled, codeplugger verifies:

- the profile instance ID exists in the registry
- the registry entry's `radio` matches the profile's `radio`

A profile with no `radio_instance` can be bound to one at build time, which is
how a shared profile or a use case picks up a particular radio's DMR ID and
firmware limits:

```bash
uv run codeplugger build --radio baofeng_dm32 --use-case gmrs \
  --instance-registry path/to/instances.yml --instance dm32_green_01
```

A profile that already names a different `radio_instance` is rejected rather
than rebound.

If no registry is provided, behavior stays backward compatible with existing
profile-only workflows. The registry is also what drives the fleet dry run;
see [operations.md](operations.md).

### Multiple DMR IDs

A radio's DMR ID lives in the registry, never in a profile. An instance with
one identity sets `dmr_id`. An instance with several, such as a licensed
amateur ID and an unregistered ID for a family simplex net, lists them under
`dmr_ids` and names the default:

```yaml
instances:
  dm32_green_01:
    radio: baofeng_dm32
    dmr_ids:
      - {key: ham, id: 1234567, name: "K9ABC"}
      - {key: family, id: 7654321, name: "Family 1"}
    default_dmr_id: ham
```

A zone or an assignment picks one by `key` with `dmr_id`. The order of
precedence is assignment, then zone, then `default_dmr_id`, then the
instance's single `dmr_id`. An unknown key is an error, and a DMR channel that
ends up with no identity at all is a warning. The qdmr and P4 exporters emit
one radio ID per identity actually used, and the qdmr exporter adds every
identity in the registry as a private-call contact, so a transmission under a
secondary ID shows a name on the fleet's other radios.
