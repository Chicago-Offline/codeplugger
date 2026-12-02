"""Draft a profile from a radio that is already set up the way someone likes.

The read is not the feature; the matching is. Every memory is compared
against SSRF and lands in one of three buckets:

exact
    Frequency, transmit side, mode, bandwidth and tones all agree with one
    assignment. The draft profile names that assignment, and keeps the radio's
    label as a per-assignment ``display_name`` where it differs.

reconcile
    The radio agrees with a station record on frequency and on its *name*, but
    not on tone or bandwidth. The draft profile names the assignment, and an
    ``overrides`` fragment carries the radio's values as a proposed correction
    to SSRF. The name is required because frequencies are reused: the same
    repeater pair exists in many places with different tones, and a patch
    proposed on frequency alone would rewrite somebody else's system.

draft
    Anything else. A new station record is drafted from what the radio holds,
    with a TODO, and the profile references it with ``tx_permitted: false``.
    Transmit permission comes from reviewed source data, never from a radio
    read, so a person has to remove that line.

Nothing here makes a codeplug a data source. The output is draft *source* in a
directory the operator names: a profile, an SSRF overlay root, and a report
that says what did not survive the read. It is then resolved the way any
profile is, and each built channel is compared with the memory it came from,
so the report states what the draft reproduces rather than assuming it.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
import re
import textwrap
from typing import Any, Sequence

import yaml

from .catalog import Radio, programming_path
from .exporters.chirp_csv import NARROW_BANDWIDTH_KHZ, is_narrow_fm
from .importers import ImportedChannel, ImportedCodeplug
from .importers.chirp_csv import NOT_CSV, codeplug_from_chirp_csv, tones_as_exported
from .profile import (
    DEFAULT_RADIO_ROOT,
    PROJECT_ROOT,
    ProfileValidationError,
    _assignment_channel_counts,
    _mode_family,
    _validate_profile,
    installed_ssrf_root,
)
from .resolved import ResolvedChannel, ResolvedTones, _resolve_assignment, build_codeplug

PROFILE_SCHEMA_URL = (
    "https://raw.githubusercontent.com/Chicago-Offline/codeplugger/main/"
    "schemas/profile-0.1.schema.json"
)

PRIVACY_WARNING = (
    "This was derived from a radio read. It can hold unpublished frequencies "
    "and private channel names (and, on DMR radios, IDs and contacts). Review "
    "it before committing or sharing any of it."
)

_MAX_LEADS = 5

# Station-perspective SSRF field for each operator-perspective tone field.
_STATION_TONE_FIELDS = {
    "ctcss_tx_hz": "ctcss_rx_hz",
    "ctcss_rx_hz": "ctcss_tx_hz",
    "dcs_tx_code": "dcs_rx_code",
    "dcs_rx_code": "dcs_tx_code",
}


@dataclass(frozen=True)
class Candidate:
    """One SSRF assignment that resolves to exactly one channel."""

    assignment_id: str
    channel: ResolvedChannel
    names: frozenset[str]
    chain_id: str | None


@dataclass(frozen=True)
class Match:
    """What one memory became in the draft."""

    channel: ImportedChannel
    kind: str  # "exact", "reconcile" or "draft"
    assignment_id: str
    candidate: Candidate | None = None
    differences: tuple[str, ...] = ()
    tx_withheld: bool = False
    name_agrees: bool = True
    tones_as_written: bool = False
    alternatives: tuple[str, ...] = ()
    leads: tuple[str, ...] = ()
    service: str | None = None


@dataclass(frozen=True)
class Verification:
    """The result of resolving the draft and comparing it with the radio."""

    resolves: bool
    detail: str = ""
    issues: tuple[str, ...] = ()
    mismatches: tuple[str, ...] = ()
    renumbered: tuple[tuple[int, int], ...] = ()


@dataclass(frozen=True)
class ImportResult:
    directory: Path
    profile_path: Path
    report_path: Path
    overlay_root: Path | None
    matches: tuple[Match, ...]
    verification: Verification
    ssrf_roots: tuple[Path, ...] = field(default_factory=tuple)

    def count(self, kind: str) -> int:
        return sum(1 for match in self.matches if match.kind == kind)


# -- comparing -------------------------------------------------------------


def _hz(mhz: float) -> int:
    return round(mhz * 1_000_000)


def _normalize_name(name: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def _tone_values(tones: ResolvedTones) -> dict[str, Any]:
    """Tones in comparable form: CTCSS to a tenth, DCS as three digits."""

    def ctcss(value: Any) -> float | None:
        return None if value is None else round(float(value), 1)

    def dcs(value: Any) -> str | None:
        return None if value is None else str(value).strip().zfill(3)

    return {
        "ctcss_tx_hz": ctcss(tones.ctcss_tx_hz),
        "ctcss_rx_hz": ctcss(tones.ctcss_rx_hz),
        "dcs_tx_code": dcs(tones.dcs_tx_code),
        "dcs_rx_code": dcs(tones.dcs_rx_code),
    }


def _transmit_side(imported: ImportedChannel, channel: ResolvedChannel) -> str | None:
    """How the memory's transmit half relates to a record's, or None if it does not.

    ``withheld`` is a memory stored unable to transmit where the record would
    allow it; that is profile policy (``tx_permitted: false``), not a
    disagreement. A receive-only record agrees with a simplex memory because
    the formats read so far cannot store "receive-only" any other way.
    """

    transmit = imported.tx_frequency_mhz
    if channel.tx_permitted and channel.tx_frequency_mhz is not None:
        if transmit is None:
            return "withheld"
        return "same" if _hz(transmit) == _hz(channel.tx_frequency_mhz) else None
    if transmit is None or _hz(transmit) == _hz(imported.rx_frequency_mhz):
        return "same"
    return None


def _differences(imported: ImportedChannel, channel: ResolvedChannel) -> tuple[str, ...]:
    differing: list[str] = []
    if imported.mode == "FM" and imported.bandwidth_khz is not None:
        narrow = imported.bandwidth_khz <= NARROW_BANDWIDTH_KHZ
        if narrow != is_narrow_fm(channel):
            differing.append("bandwidth")
    if not _tones_agree(imported, channel):
        differing.append("tone")
    return tuple(differing)


def _tones_agree(imported: ImportedChannel, channel: ResolvedChannel) -> bool:
    """True when the memory holds the record's tones, or what a build writes for them.

    Both mean the record is what the memory is. Without the second, a radio
    this project programmed would read back as disagreeing with the data it
    was built from, wherever the export format cannot say what the record does.
    """

    held = _tone_values(imported.tones)
    if held == _tone_values(channel.tones):
        return True
    written = tones_as_exported(channel)
    return written is not None and held == _tone_values(written)


def _describe_tones(tones: ResolvedTones) -> str:
    values = _tone_values(tones)
    parts = []
    for side in ("tx", "rx"):
        if values[f"ctcss_{side}_hz"] is not None:
            parts.append(f"{side} CTCSS {values[f'ctcss_{side}_hz']:.1f}")
        if values[f"dcs_{side}_code"] is not None:
            parts.append(f"{side} DCS {values[f'dcs_{side}_code']}")
    return ", ".join(parts) or "no tone"


def _describe_channel(channel: ImportedChannel) -> str:
    transmit = channel.tx_frequency_mhz
    if transmit is None:
        side = "receive only"
    elif _hz(transmit) == _hz(channel.rx_frequency_mhz):
        side = "simplex"
    else:
        side = f"tx {transmit:.4f}"
    width = f" {channel.bandwidth_khz:g} kHz" if channel.bandwidth_khz else ""
    return (
        f"{channel.rx_frequency_mhz:.4f} MHz, {side}, {channel.mode}{width}, "
        f"{_describe_tones(channel.tones)}"
    )


# -- matching --------------------------------------------------------------


def _candidates(
    documents: Sequence[Any], max_channel_name_chars: int | None
) -> list[Candidate]:
    """Every assignment that is one channel, resolved as a build would.

    An assignment that expands to several channels cannot be one memory, and
    one whose ID appears in two documents is rejected by a build, so neither
    can be what a memory is.
    """

    _counts, ambiguous = _assignment_channel_counts(documents)
    found: list[Candidate] = []
    for document in documents:
        chain_ids = {chain.id for chain in document.reference.rf_chains}
        for assignment in document.reference.assignments:
            if assignment.id in ambiguous:
                continue
            try:
                channels = _resolve_assignment(
                    document,
                    assignment,
                    max_channel_name_chars=max_channel_name_chars,
                )
            except ProfileValidationError:
                continue
            if len(channels) != 1:
                continue
            channel = channels[0]
            names = {
                _normalize_name(name)
                for name in (
                    channel.display_name,
                    assignment.display_name,
                    assignment.channel_name,
                    assignment.short_name,
                )
            }
            found.append(
                Candidate(
                    assignment_id=assignment.id,
                    channel=channel,
                    names=frozenset(name for name in names if name),
                    chain_id=(
                        assignment.rf_chain_id
                        if assignment.rf_chain_id in chain_ids
                        else None
                    ),
                )
            )
    return found


def match_channels(
    channels: Sequence[ImportedChannel],
    candidates: Sequence[Candidate],
    draft_prefix: str,
) -> list[Match]:
    """Sort every memory into exact, reconcile or draft, in memory order."""

    by_frequency: dict[int, list[Candidate]] = {}
    for candidate in candidates:
        by_frequency.setdefault(_hz(candidate.channel.rx_frequency_mhz), []).append(
            candidate
        )

    used: dict[str, int] = {}
    matches: list[Match] = []
    for channel in channels:
        name = _normalize_name(channel.name)
        at_frequency = by_frequency.get(_hz(channel.rx_frequency_mhz), [])
        scored: list[tuple[Candidate, str, tuple[str, ...]]] = []
        elsewhere: list[tuple[Candidate, str]] = []
        for candidate in at_frequency:
            family = _mode_family(candidate.channel.mode or "FM")
            if family != channel.mode:
                elsewhere.append((candidate, f"mode {family}"))
                continue
            side = _transmit_side(channel, candidate.channel)
            if side is None:
                elsewhere.append((candidate, "different transmit side"))
                continue
            scored.append((candidate, side, _differences(channel, candidate.channel)))

        def named(candidate: Candidate) -> bool:
            return bool(name) and name in candidate.names

        exact = sorted(
            (item for item in scored if not item[2]),
            key=lambda item: (
                not named(item[0]),
                item[0].chain_id is not None,
                item[0].assignment_id,
            ),
        )
        free = [item for item in exact if item[0].assignment_id not in used]
        if free:
            candidate, side, _ = free[0]
            used[candidate.assignment_id] = channel.number
            matches.append(
                Match(
                    channel=channel,
                    kind="exact",
                    assignment_id=candidate.assignment_id,
                    candidate=candidate,
                    tx_withheld=side == "withheld",
                    name_agrees=named(candidate),
                    tones_as_written=(
                        _tone_values(channel.tones)
                        != _tone_values(candidate.channel.tones)
                    ),
                    alternatives=tuple(
                        item[0].assignment_id for item in exact if item[0] is not candidate
                    ),
                )
            )
            continue

        near = sorted(
            (
                item
                for item in scored
                if item[2]
                and item[0].chain_id is not None
                and named(item[0])
                and item[0].assignment_id not in used
            ),
            key=lambda item: (len(item[2]), item[0].assignment_id),
        )
        if near:
            candidate, side, differing = near[0]
            used[candidate.assignment_id] = channel.number
            matches.append(
                Match(
                    channel=channel,
                    kind="reconcile",
                    assignment_id=candidate.assignment_id,
                    candidate=candidate,
                    differences=differing,
                    tx_withheld=side == "withheld",
                )
            )
            continue

        leads: list[str] = []
        for candidate, _side, differing in scored:
            if not differing:
                leads.append(
                    f"{candidate.assignment_id} (identical, already taken by "
                    f"memory {used[candidate.assignment_id]})"
                )
            else:
                leads.append(
                    f"{candidate.assignment_id} ({' and '.join(differing)} "
                    f"differ{'s' if len(differing) == 1 else ''})"
                )
        leads.extend(
            f"{candidate.assignment_id} ({reason})" for candidate, reason in elsewhere
        )
        services = {
            candidate.channel.service
            for candidate, _side, _differing in scored
            if candidate.channel.service
        }
        matches.append(
            Match(
                channel=channel,
                kind="draft",
                assignment_id=f"asgn_{draft_prefix}_m{channel.number:03d}",
                leads=tuple(leads),
                service=services.pop() if len(services) == 1 else None,
            )
        )
    return matches


# -- drafting --------------------------------------------------------------


def _profile_entry(match: Match) -> str | dict[str, Any]:
    channel = match.channel
    entry: dict[str, Any] = {"id": match.assignment_id}
    if match.candidate is not None:
        if channel.name and channel.name != match.candidate.channel.display_name:
            entry["display_name"] = channel.name
        if match.tx_withheld:
            entry["tx_permitted"] = False
    elif channel.tx_frequency_mhz is not None:
        # A draft record would otherwise grant transmit on the strength of a
        # radio read alone.
        entry["tx_permitted"] = False
    if channel.extensions:
        entry["extensions"] = deepcopy(channel.extensions)
    return entry if len(entry) > 1 else match.assignment_id


def draft_profile(
    matches: Sequence[Match], radio: Radio, profile_id: str, profile_name: str
) -> dict[str, Any]:
    """One zone, in memory order, with spacers where the radio leaves gaps."""

    assignments: list[Any] = []
    expected = 1
    for match in matches:
        number = match.channel.number
        if number > expected:
            assignments.append({"next_channel": number})
            expected = number
        assignments.append(_profile_entry(match))
        expected += 1
    return {
        "$schema": PROFILE_SCHEMA_URL,
        "version": "0.1",
        "id": profile_id,
        "name": profile_name,
        "radio": radio.id,
        "zones": [{"id": "main", "name": "Main", "assignments": assignments}],
    }


def _station_tones(tones: ResolvedTones) -> dict[str, Any]:
    values = _tone_values(tones)
    return {_STATION_TONE_FIELDS[key]: value for key, value in values.items()}


def _draft_records(
    match: Match, station_id: str, source_name: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    """An rf_chain and assignment stating what one unmatched memory holds."""

    channel = match.channel
    suffix = match.assignment_id.removeprefix("asgn_")
    transmit = channel.tx_frequency_mhz
    duplex = transmit is not None and _hz(transmit) != _hz(channel.rx_frequency_mhz)

    # SSRF describes the far station: it transmits what this radio receives.
    station_tx: dict[str, Any] = {"freq_mhz": channel.rx_frequency_mhz}
    if channel.bandwidth_khz is not None:
        station_tx["bandwidth_khz"] = channel.bandwidth_khz
    chain: dict[str, Any] = {
        "id": f"chain_{suffix}",
        "station_id": station_id,
        "tx": station_tx,
    }
    if duplex:
        chain["rx"] = {"freq_mhz": transmit}
    chain["mode"] = {
        "type": channel.mode,
        **{
            key: value
            for key, value in _station_tones(channel.tones).items()
            if value is not None
        },
    }

    assignment: dict[str, Any] = {"id": match.assignment_id, "rf_chain_id": chain["id"]}
    if channel.name:
        assignment["channel_name"] = channel.name
    assignment["usage"] = (
        "repeater" if duplex else "simplex" if transmit is not None else "receive"
    )
    if match.service:
        assignment["service"] = match.service
    assignment["notes"] = (
        f"TODO: drafted from memory {channel.number} of {source_name}; no SSRF "
        "record matched. Confirm the service, licence and owner before use."
    )
    return chain, assignment


def _reconcile_patch(match: Match) -> dict[str, Any]:
    """The field-level patch that would make the SSRF record say what the radio does."""

    assert match.candidate is not None
    record = match.candidate.channel
    patch: dict[str, Any] = {}
    if "tone" in match.differences:
        want = _station_tones(match.channel.tones)
        have = _station_tones(record.tones)
        patch["mode"] = {key: want[key] for key in want if want[key] != have[key]}
    if "bandwidth" in match.differences:
        patch["tx"] = {"bandwidth_khz": match.channel.bandwidth_khz}
        if (record.mode or "").upper() == "NFM":
            # An NFM chain is narrow whatever its bandwidth says.
            patch.setdefault("mode", {})["type"] = "FM"
    return patch


def _ssrf_lite_version() -> str | None:
    schemas = sorted((installed_ssrf_root() / "_schema").glob("ssrf-lite-*.schema.json"))
    if not schemas:
        return None
    return schemas[-1].name.removeprefix("ssrf-lite-").removesuffix(".schema.json")


def _dump(data: Any) -> str:
    return yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=100)


def _commented_items(items: Sequence[tuple[Sequence[str], dict[str, Any]]]) -> str:
    """A YAML sequence, two spaces in, with comment lines above each entry."""

    blocks: list[str] = []
    for comments, entry in items:
        lines = [f"# {' '.join(str(comment).split())}" for comment in comments]
        lines.append(_dump([entry]).rstrip("\n"))
        blocks.append(textwrap.indent("\n".join(lines), "  "))
    return "\n".join(blocks) + "\n"


def _fragment_header(title: str, source_name: str) -> str:
    lines = [
        f"# {title}",
        f"# Drafted by `codeplugger import` from {source_name}. Not reviewed.",
        *(f"# {line}" for line in textwrap.wrap(PRIVACY_WARNING, 76)),
    ]
    version = _ssrf_lite_version()
    if version:
        lines.append(f'ssrf_lite_version: "{version}"')
    return "\n".join(lines) + "\n"


def reconcile_fragment(matches: Sequence[Match], source_name: str) -> str | None:
    """An ``overrides`` document proposing the radio's values, or None."""

    items: list[tuple[list[str], dict[str, Any]]] = []
    for match in matches:
        if match.kind != "reconcile":
            continue
        assert match.candidate is not None
        record = match.candidate.channel
        comments = [
            f"Memory {match.channel.number} '{match.channel.name}' is "
            f"{match.assignment_id}, but {' and '.join(match.differences)} "
            f"differ{'s' if len(match.differences) == 1 else ''}.",
        ]
        if "tone" in match.differences:
            comments.append(
                f"Radio: {_describe_tones(match.channel.tones)}. "
                f"SSRF: {_describe_tones(record.tones)}."
            )
        if "bandwidth" in match.differences:
            comments.append(
                f"Radio: {match.channel.bandwidth_khz:g} kHz. SSRF: "
                f"{'narrow' if is_narrow_fm(record) else 'wide'}. TODO: an "
                "emission designator on this chain must be changed to agree."
            )
        comments.append(
            "TODO: confirm on the air which is right. Delete this entry if SSRF is."
        )
        items.append(
            (comments, {"id": match.candidate.chain_id, "patch": _reconcile_patch(match)})
        )
    if not items:
        return None
    return (
        _fragment_header("Proposed corrections to existing SSRF records.", source_name)
        + "overrides:\n  rf_chains:\n"
        + textwrap.indent(_commented_items(items), "  ")
    )


def drafts_fragment(
    matches: Sequence[Match], station_id: str, source_name: str
) -> str | None:
    """New station records for the memories nothing in SSRF matched, or None."""

    chains: list[tuple[list[str], dict[str, Any]]] = []
    assignments: list[tuple[list[str], dict[str, Any]]] = []
    for match in matches:
        if match.kind != "draft":
            continue
        chain, assignment = _draft_records(match, station_id, source_name)
        comments = [
            f"Memory {match.channel.number} '{match.channel.name}': "
            f"{_describe_channel(match.channel)}."
        ]
        shown = match.leads[:_MAX_LEADS]
        if shown:
            more = len(match.leads) - len(shown)
            comments.append(
                "Same receive frequency in SSRF: "
                + "; ".join(shown)
                + (f"; and {more} more" if more > 0 else "")
                + "."
            )
        if match.service:
            comments.append(f"Service '{match.service}' is assumed from those records.")
        chains.append((comments, chain))
        assignments.append(([], assignment))
    if not chains:
        return None
    return (
        _fragment_header("Draft SSRF records for memories nothing matched.", source_name)
        + "stations:\n"
        + _commented_items(
            [(["TODO: one placeholder station for every draft; split by owner."],
              {"id": station_id})]
        )
        + "rf_chains:\n"
        + _commented_items(chains)
        + "assignments:\n"
        + _commented_items(assignments)
    )


# -- verifying -------------------------------------------------------------


def verify_draft(
    profile: dict[str, Any],
    matches: Sequence[Match],
    ssrf_roots: Sequence[Path],
    radio_root: Path,
) -> Verification:
    """Resolve the draft as a build would and compare it with the radio."""

    try:
        validated, documents, instance, report = _validate_profile(
            deepcopy(profile), ssrf_roots, source="draft profile", radio_root=radio_root
        )
        codeplug = build_codeplug(
            validated, documents, instance, radio_root=radio_root, report=report
        )
    except (ProfileValidationError, ValueError, TypeError) as exc:
        return Verification(resolves=False, detail=str(exc))

    built = {channel.assignment_id: channel for channel in codeplug.channels}
    mismatches: list[str] = []
    renumbered: list[tuple[int, int]] = []
    for match in matches:
        imported = match.channel
        channel = built.get(match.assignment_id)
        label = f"memory {imported.number} '{imported.name}'"
        if channel is None:
            mismatches.append(f"{label}: not in the built codeplug")
            continue
        wrong: list[str] = []
        if _hz(channel.rx_frequency_mhz) != _hz(imported.rx_frequency_mhz):
            wrong.append("receive frequency")
        if _mode_family(channel.mode or "FM") != imported.mode:
            wrong.append("mode")
        wrong.extend(_differences(imported, channel))
        entry = _profile_entry(match)
        withheld = isinstance(entry, dict) and entry.get("tx_permitted") is False
        if not withheld and _transmit_side(imported, channel) != "same":
            wrong.append("transmit side")
        if imported.name and channel.display_name != imported.name:
            wrong.append(f"name (builds as '{channel.display_name}')")
        if wrong:
            mismatches.append(f"{label}: {', '.join(wrong)}")
        if channel.channel_number is not None and channel.channel_number != imported.number:
            renumbered.append((imported.number, channel.channel_number))
    return Verification(
        resolves=True,
        issues=tuple(issue.format() for issue in report.non_critical()),
        mismatches=tuple(mismatches),
        renumbered=tuple(renumbered),
    )


# -- reporting -------------------------------------------------------------


def _cell(text: Any) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def _report(
    *,
    profile: dict[str, Any],
    radio: Radio,
    source_name: str,
    codeplug: ImportedCodeplug,
    matches: Sequence[Match],
    verification: Verification,
    ssrf_roots: Sequence[Path],
    overlay_root: Path | None,
    profile_path: Path,
) -> str:
    exact = [match for match in matches if match.kind == "exact"]
    reconcile = [match for match in matches if match.kind == "reconcile"]
    drafts = [match for match in matches if match.kind == "draft"]
    lines = [
        f"# Import report: {profile['name']}",
        "",
        f"> {PRIVACY_WARNING}",
        "",
        f"- Source: `{source_name}` ({codeplug.source_format})",
        f"- Radio: {radio.name} (`{radio.id}`)",
        f"- SSRF roots: {', '.join(f'`{root}`' for root in ssrf_roots)}",
        f"- Memories read: {len(matches)}",
        "",
        "Everything here is a draft for review. Nothing was written outside "
        "this directory.",
        "",
        "| Bucket | Memories | Meaning |",
        "|---|---|---|",
        f"| Exact | {len(exact)} | An SSRF assignment says what the radio holds. |",
        f"| Reconcile | {len(reconcile)} | Same record by name and frequency; "
        "tone or bandwidth differs. |",
        f"| Draft | {len(drafts)} | Nothing matched; a new record was drafted. |",
        "",
    ]

    if exact:
        lines += [
            "## Exact matches",
            "",
            "| Memory | Radio label | Assignment | Notes |",
            "|---|---|---|---|",
        ]
        for match in exact:
            notes: list[str] = []
            entry = _profile_entry(match)
            if isinstance(entry, dict) and "display_name" in entry:
                notes.append("radio label kept as `display_name`")
            if match.tx_withheld:
                notes.append("stored receive-only on the radio: `tx_permitted: false`")
            assert match.candidate is not None
            if match.candidate.chain_id is not None and not match.name_agrees:
                notes.append(
                    "a station record matched on frequency, tones and bandwidth "
                    "only; confirm it is this station"
                )
            if match.alternatives:
                shown = match.alternatives[:_MAX_LEADS]
                more = len(match.alternatives) - len(shown)
                notes.append(
                    "identical in SSRF: "
                    + ", ".join(f"`{item}`" for item in shown)
                    + (f" and {more} more" if more > 0 else "")
                )
            lines.append(
                f"| {match.channel.number} | {_cell(match.channel.name)} | "
                f"`{match.assignment_id}` | {_cell('; '.join(notes))} |"
            )
        lines.append("")

    if reconcile:
        lines += [
            "## Reconcile",
            "",
            "The radio and SSRF disagree about a record they both name. "
            "`ssrf/reconcile.yml` proposes the radio's values; it is in effect "
            "while this directory's `ssrf` root is in use. Confirm on the air "
            "which is right, then either send the entry upstream or delete it.",
            "",
        ]
        for match in reconcile:
            assert match.candidate is not None
            record = match.candidate.channel
            lines.append(
                f"- Memory {match.channel.number} `{match.channel.name}` is "
                f"`{match.assignment_id}`:"
            )
            if "tone" in match.differences:
                lines.append(
                    f"  - tone: radio has {_describe_tones(match.channel.tones)}; "
                    f"SSRF has {_describe_tones(record.tones)}"
                )
            if "bandwidth" in match.differences:
                lines.append(
                    f"  - bandwidth: radio has {match.channel.bandwidth_khz:g} kHz; "
                    f"SSRF is {'narrow' if is_narrow_fm(record) else 'wide'}"
                )
        lines.append("")

    if drafts:
        lines += [
            "## Drafts",
            "",
            "Nothing in SSRF matched these, so `ssrf/drafts.yml` states what the "
            "radio holds. Each carries a TODO. The profile lists every one that "
            "can transmit with `tx_permitted: false`: a radio read is not "
            "authority to transmit, so remove that line only after confirming "
            "the service and licence.",
            "",
            "| Memory | Radio label | Holds | Draft assignment | Same frequency in SSRF |",
            "|---|---|---|---|---|",
        ]
        for match in drafts:
            shown = match.leads[:_MAX_LEADS]
            more = len(match.leads) - len(shown)
            leads = "; ".join(shown) + (f"; and {more} more" if more > 0 else "")
            lines.append(
                f"| {match.channel.number} | {_cell(match.channel.name)} | "
                f"{_cell(_describe_channel(match.channel))} | "
                f"`{match.assignment_id}` | {_cell(leads or 'none')} |"
            )
        lines.append("")

    lines += ["## What did not survive the read", ""]
    lines += [f"- {note}" for note in codeplug.notes]
    for match in matches:
        for lost in match.channel.lost:
            lines.append(f"- Memory {match.channel.number} `{match.channel.name}`: {lost}.")
    receive_only = [
        match
        for match in matches
        if match.candidate is not None
        and not match.candidate.channel.tx_permitted
        and match.channel.tx_frequency_mhz is not None
    ]
    if receive_only:
        lines.append(
            "- Memories that match receive-only records but are stored as "
            "ordinary simplex memories, so nothing in the radio stops them "
            "transmitting; the draft treats them as receive-only, as SSRF does: "
            + ", ".join(str(match.channel.number) for match in receive_only)
            + "."
        )
    as_written = [match for match in matches if match.tones_as_written]
    if as_written:
        lines.append(
            "- Memories whose tones are not the ones SSRF lists but are what the "
            "CHIRP exporter writes for that record (its TSQL and DTCS send one "
            "tone both ways). They count as exact, and the radio sends a tone "
            "SSRF does not ask for: "
            + ", ".join(str(match.channel.number) for match in as_written)
            + "."
        )
    lines.append("")

    lines += ["## Does the draft build?", ""]
    roots = [*ssrf_roots, *([overlay_root] if overlay_root else [])]
    command = " ".join(
        ["codeplugger build", f"--profile {profile_path}"]
        + [f"--ssrf-root {root}" for root in roots]
    )
    if not verification.resolves:
        lines += [
            "**Not yet.** Resolving it the way a build does failed:",
            "",
            f"    {verification.detail}",
            "",
        ]
    else:
        reproduced = len(matches) - len(verification.mismatches)
        lines.append(
            f"Yes. It resolves, and {reproduced} of {len(matches)} built channels "
            "agree with the memory they came from on frequency, mode, bandwidth, "
            "tones and label (transmit is compared except where the draft "
            "withholds it)."
        )
        lines += [f"- Differs: {item}" for item in verification.mismatches]
        if verification.renumbered:
            first_from, first_to = verification.renumbered[0]
            lines.append(
                f"- {len(verification.renumbered)} channels land on a different "
                f"memory number than on the radio (the first: memory {first_from} "
                f"becomes {first_to}). Profiles number from 1 and only upward."
            )
        lines += [f"- Validation: {issue}" for issue in verification.issues]
        lines.append("")
    lines += ["To build it:", "", f"    {command}", ""]
    return "\n".join(lines)


# -- the whole job ---------------------------------------------------------


def _check_output(out: Path, ssrf_roots: Sequence[Path], radio_root: Path) -> None:
    """Refuse a destination that exists or that sits inside source data."""

    if out.exists():
        raise ValueError(
            f"'{out}' already exists; import never overwrites. Name a new directory"
        )
    resolved = out.resolve()
    protected = [
        *(("an SSRF root", Path(root)) for root in ssrf_roots),
        ("the installed ssrf-lite data", installed_ssrf_root()),
        ("the radio definitions", Path(radio_root)),
        ("the codeplugger checkout", PROJECT_ROOT),
    ]
    for label, path in protected:
        path = path.resolve()
        if resolved == path or path in resolved.parents:
            raise ValueError(
                f"'{out}' is inside {label} ({path}); import writes drafts for "
                "review and never into source data. Name a directory elsewhere"
            )


def _root_declaration(ssrf_roots: Sequence[Path], root_id: str) -> str | None:
    """A ``_root.yml`` placing the drafted root last, when one is needed.

    Roots merge in command-line order unless one declares a precedence, and a
    declared value outranks position. The drafted root patches records in the
    roots it was matched against, so it has to load after all of them; with
    no declaration of its own it would load before any root that has one.
    """

    declared: list[int] = []
    for root in ssrf_roots:
        path = Path(root) / "_root.yml"
        if not path.is_file():
            continue
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        value = (data.get("ssrf_root") or {}).get("precedence") if isinstance(data, dict) else None
        if isinstance(value, int) and not isinstance(value, bool):
            declared.append(value)
    if not declared:
        return None
    precedence = max(*declared, len(ssrf_roots)) + 1
    return _dump({"ssrf_root": {"id": root_id, "precedence": precedence}})


def _read_text(image: Path) -> str:
    try:
        return image.read_bytes().decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{image}: {NOT_CSV}") from exc


def import_codeplug(
    image: Path,
    radio: Radio,
    out: Path,
    *,
    ssrf_roots: Sequence[Path],
    radio_root: Path = DEFAULT_RADIO_ROOT,
    profile_id: str | None = None,
    profile_name: str | None = None,
) -> ImportResult:
    """Read one radio file and write a draft profile, overlay and report.

    ``radio`` is supplied by the operator and never inferred from the file.
    Nothing is written until matching has succeeded, and nothing is ever
    written outside ``out``.
    """

    export_format = programming_path(radio.capabilities).export_format
    if export_format != "chirp-csv":
        raise ValueError(
            f"import reads CHIRP CSV only so far, and {radio.name} is programmed "
            f"from {export_format}"
        )
    _check_output(out, ssrf_roots, radio_root)

    profile_id = profile_id or f"import_{radio.id}"
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", profile_id):
        raise ValueError(
            f"profile id '{profile_id}' must be lowercase letters, digits, '_' or '-'"
        )
    profile_name = profile_name or f"Imported {radio.name}"
    draft_prefix = profile_id.replace("-", "_")

    try:
        codeplug = codeplug_from_chirp_csv(_read_text(image))
    except ValueError as exc:
        raise ValueError(f"{image}: {exc}") from exc

    from ssrf import resolve_ssrf_roots

    documents = resolve_ssrf_roots([Path(root) for root in ssrf_roots])
    limits = radio.capabilities.get("limits", {})
    candidates = _candidates(documents, limits.get("max_channel_name_chars"))
    matches = match_channels(codeplug.channels, candidates, draft_prefix)

    taken = {candidate.assignment_id for candidate in candidates}
    clash = sorted(
        match.assignment_id
        for match in matches
        if match.kind == "draft" and match.assignment_id in taken
    )
    if clash:
        raise ValueError(
            f"draft assignment '{clash[0]}' already exists in SSRF; pass a "
            "different --id"
        )

    profile = draft_profile(matches, radio, profile_id, profile_name)
    station_id = f"stn_{draft_prefix}"
    reconcile = reconcile_fragment(matches, image.name)
    drafts = drafts_fragment(matches, station_id, image.name)

    out.mkdir(parents=True)
    profile_path = out / "profile.yml"
    profile_path.write_text(
        "# Draft profile written by `codeplugger import`. Not reviewed.\n"
        + "".join(f"# {line}\n" for line in textwrap.wrap(PRIVACY_WARNING, 76))
        + _dump(profile),
        encoding="utf-8",
    )
    overlay_root: Path | None = None
    if reconcile or drafts:
        overlay_root = out / "ssrf"
        overlay_root.mkdir()
        if drafts:
            (overlay_root / "drafts.yml").write_text(drafts, encoding="utf-8")
        if reconcile:
            (overlay_root / "reconcile.yml").write_text(reconcile, encoding="utf-8")
        declaration = _root_declaration(ssrf_roots, f"import_{draft_prefix}")
        if declaration:
            (overlay_root / "_root.yml").write_text(declaration, encoding="utf-8")

    roots = [Path(root) for root in ssrf_roots]
    verification = verify_draft(
        profile, matches, [*roots, *([overlay_root] if overlay_root else [])], radio_root
    )
    report_path = out / "report.md"
    report_path.write_text(
        _report(
            profile=profile,
            radio=radio,
            source_name=image.name,
            codeplug=codeplug,
            matches=matches,
            verification=verification,
            ssrf_roots=roots,
            overlay_root=overlay_root,
            profile_path=profile_path,
        ),
        encoding="utf-8",
    )
    return ImportResult(
        directory=out,
        profile_path=profile_path,
        report_path=report_path,
        overlay_root=overlay_root,
        matches=tuple(matches),
        verification=verification,
        ssrf_roots=tuple(roots),
    )
