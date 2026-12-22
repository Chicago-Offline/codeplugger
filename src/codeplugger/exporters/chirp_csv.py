"""Export resolved analog channels as CHIRP-compatible CSV.

These constraints shape this exporter:

``Duplex`` is limited to ``+``, ``-`` or empty. CHIRP's in-memory model also
allows ``split`` and ``off``, but its CSV *parser* does not
(``chirp_common.really_from_csv``, verified against ``kk7ds/chirp`` @
``a229fae``), so emitting either produces a file CHIRP cannot import.

There is no ``Power`` column. ``chirp_common.parse_power`` accepts only watts
(``"5"``, ``"5.0W"``) and rejects both ``""`` and level names like ``"High"``,
failing the whole row. SSRF ``power_w`` describes the *other* station (a
repeater's ERP), not what the handheld should transmit, so there is nothing
honest to put there. Omitting the column makes CHIRP's import pick the
destination radio's highest level, which is what a level name of ``High`` meant
anyway.

Receive-only channels are exported as ordinary simplex channels. That mirrors
existing practice in our own reference codeplugs: in
``muehlstein-codeplugger-profiles`` the CPD/CFD receive-only blocks
(``BF-888_CPDCFD.img`` ch11-16, ``TYT_TH-9800``) are stored with ``tx == rx``
and no transmit inhibit, with the intent carried in the channel name. Callers
that need transmit actually blocked must enforce it outside the CSV.

DIALECTS. The paragraph above describes ``dialect="chirp"``, the default and the
only form CHIRP itself will read. ``dialect="cps"`` targets one specific other
consumer: the Open-UV5R-Mini firmware's own WebSerial CPS, whose ``CSV_HEAD`` is
byte-identical to ``chirp_common.Memory.CSV_FORMAT`` but whose reader understands
one value CHIRP's does not. In ``web/lib/cps.js``::

    const duplex = get(row, 'duplex').toLowerCase();
    if (duplex === 'off') tx = 0;
    else if (duplex === '+') tx = f + offset;
    else if (duplex === '-') tx = f - offset;

``tx = 0`` is that firmware's receive-only flag, the same state its own NOAA
preset (``{id: 'noaa', rxOnly: true}``) produces. So under ``dialect="cps"`` a
receive-only channel is emitted with ``Duplex=off`` and the transmit inhibit
survives the import instead of being silently dropped.

``dialect="cps"`` output is deliberately NOT CHIRP-importable:
``chirp_common.really_from_csv`` raises ``InvalidDataError`` on ``off`` and fails
the whole file. It is a second artifact for a second tool, never a replacement.
Nothing else differs between the two dialects.

``Skip`` comes from a per-assignment ``extensions.chirp.skip`` and defaults to
empty. It is an extension rather than a core profile field because scan
membership is modelled positively elsewhere (``scan_lists``), while CHIRP and
the radios behind it express only per-memory exclusion from the single global
scan. ``chirp_common`` defines exactly three values -- ``""`` (scan normally),
``"S"`` (skip) and ``"P"`` (priority) -- and drivers narrow that further via
``valid_skips``, which this exporter cannot see. Anything outside the three is
rejected here rather than passed through to fail at import.

``AM`` is accepted but only receive-only. Airband receivers are the reason it
exists here (the HA2 and UV-5R Mini both declare AM), and there is no Part 97
authority to transmit on 108-137 MHz from an amateur station, so an ``AM``
channel with ``tx_permitted: true`` is a hard export error -- the same legal
gate ``benlink_plan`` applies. Note that this refusal happens at export time
and is not a transmit inhibit in the file: CHIRP CSV has no such field, so an
AM row still imports as an ordinary simplex memory.
"""

from __future__ import annotations

from csv import DictWriter
from io import StringIO
from pathlib import Path

from ..resolved import ResolvedChannel, ResolvedCodeplug


CHIRP_HEADERS = [
    "Location",
    "Name",
    "Frequency",
    "Duplex",
    "Offset",
    "Tone",
    "rToneFreq",
    "cToneFreq",
    "DtcsCode",
    "DtcsPolarity",
    "RxDtcsCode",
    "CrossMode",
    "Mode",
    "TStep",
    "Skip",
    "Comment",
]

# CHIRP splits analog FM by bandwidth: NFM is 12.5 kHz, FM is 25 kHz.
NARROW_BANDWIDTH_KHZ = 12.5

# SSRF splits analog FM by bandwidth and spells the narrow variant as its own
# mode type, but NFM is a bandwidth distinction *within* FM rather than a
# separate modulation (#36). profile.py applies the same normalisation via its
# own _MODE_FAMILY before the radio capability check; keep the two in step.
_MODE_FAMILY = {"NFM": "FM"}

# chirp_common.SKIP_VALUES: scan normally, skip, priority.
CHIRP_SKIP_VALUES = ("", "S", "P")


def _skip(channel: ResolvedChannel) -> str:
    extension = channel.extensions.get("chirp")
    if not isinstance(extension, dict):
        return ""

    value = extension.get("skip", "")
    if value is None:
        return ""
    if not isinstance(value, str) or value.upper() not in CHIRP_SKIP_VALUES:
        raise ValueError(
            f"channel '{channel.display_name}' has chirp skip {value!r}; "
            f"CHIRP accepts only {CHIRP_SKIP_VALUES}"
        )
    return value.upper()


def _format_frequency(value_mhz: float) -> str:
    return f"{value_mhz:.6f}"


def _tone_fields(channel: ResolvedChannel) -> dict[str, str]:
    tones = channel.tones
    has_ctcss = tones.ctcss_tx_hz is not None or tones.ctcss_rx_hz is not None
    has_dcs = tones.dcs_tx_code is not None or tones.dcs_rx_code is not None

    fields = {
        "Tone": "",
        "rToneFreq": "88.5",
        "cToneFreq": "88.5",
        "DtcsCode": "023",
        "DtcsPolarity": "NN",
        "RxDtcsCode": "023",
        "CrossMode": "Tone->Tone",
    }

    if not has_ctcss and not has_dcs:
        return fields

    if has_ctcss and has_dcs:
        raise ValueError(
            f"channel '{channel.display_name}' mixes CTCSS and DCS tones, "
            "which this CHIRP export path does not support"
        )

    if has_dcs:
        fields["Tone"] = "DTCS"
        # CHIRP writes DTCS codes zero-padded to three digits ("%03i"), and
        # existing reference exports use that form. Match it so generated CSVs
        # are byte-comparable with CPS/CHIRP output.
        tx_code = tones.dcs_tx_code if tones.dcs_tx_code is not None else tones.dcs_rx_code
        rx_code = tones.dcs_rx_code if tones.dcs_rx_code is not None else tones.dcs_tx_code
        fields["DtcsCode"] = f"{int(tx_code):03d}"
        fields["RxDtcsCode"] = f"{int(rx_code):03d}"
        return fields

    tx_tone = tones.ctcss_tx_hz
    rx_tone = tones.ctcss_rx_hz
    if tx_tone is not None:
        fields["rToneFreq"] = f"{tx_tone:.1f}"
    if rx_tone is not None:
        fields["cToneFreq"] = f"{rx_tone:.1f}"

    if tx_tone is not None and rx_tone is None:
        fields["Tone"] = "Tone"
        return fields

    fields["Tone"] = "TSQL"
    if tx_tone is None and rx_tone is not None:
        fields["rToneFreq"] = fields["cToneFreq"]
    return fields


_DIALECTS = ("chirp", "cps")


def is_receive_only(channel: ResolvedChannel) -> bool:
    """Return whether this channel carries no transmit authority.

    Either half is enough: a profile ``tx_permitted: false`` revoke, or an SSRF
    record that never published a transmit frequency in the first place.
    """

    return not channel.tx_permitted or channel.tx_frequency_mhz is None


def _duplex_and_offset(
    channel: ResolvedChannel, dialect: str = "chirp"
) -> tuple[str, str]:
    """Return ``(Duplex, Offset)`` for one channel in ``dialect``.

    CHIRP's CSV reader (``chirp_common.really_from_csv``) accepts only ``+``,
    ``-`` or an empty ``Duplex``; ``split`` and ``off`` raise
    ``InvalidDataError`` and make the whole row unimportable. Under the default
    ``chirp`` dialect every value returned here is therefore one of those three,
    and receive-only channels are emitted as plain simplex, matching how they are
    actually stored in our reference codeplugs (see module docstring). The
    receive-only intent is then carried by the channel name/comment, not by the
    frequency fields.

    Under ``cps`` a receive-only channel returns ``off`` instead, which the
    Open-UV5R-Mini CPS reads as its ``tx = 0`` inhibit. See module docstring.
    """

    if is_receive_only(channel):
        if dialect == "cps":
            return "off", _format_frequency(0.0)
        return "", _format_frequency(0.0)

    diff = channel.tx_frequency_mhz - channel.rx_frequency_mhz
    abs_diff = abs(diff)
    if abs_diff < 1e-6:
        return "", _format_frequency(0.0)

    duplex = "+" if diff > 0 else "-"
    return duplex, _format_frequency(abs_diff)


def is_narrow_fm(channel: ResolvedChannel) -> bool:
    """True when an FM channel exports as CHIRP's NFM rather than FM.

    Shared with the importer, which has to make the same call in reverse.
    An explicit NFM chain is narrow by definition, even when the source
    document never published a bandwidth to measure.
    """

    return (channel.mode or "FM").upper() == "NFM" or (
        channel.bandwidth_khz is not None
        and channel.bandwidth_khz <= NARROW_BANDWIDTH_KHZ
    )


def chirp_csv_from_resolved(
    codeplug: ResolvedCodeplug, dialect: str = "chirp"
) -> str:
    """Return CHIRP CSV text for resolved analog channels.

    ``dialect`` is ``"chirp"`` (default, CHIRP-importable) or ``"cps"`` (the
    Open-UV5R-Mini WebSerial CPS, which honours ``Duplex=off``). See the module
    docstring; the two differ only in how receive-only channels are written.
    """

    if dialect not in _DIALECTS:
        raise ValueError(
            f"unknown chirp-csv dialect '{dialect}'; "
            f"expected one of {', '.join(sorted(_DIALECTS))}"
        )

    output = StringIO()
    writer = DictWriter(output, fieldnames=CHIRP_HEADERS, lineterminator="\n")
    writer.writeheader()

    for number, channel in codeplug.numbered_channels():
        raw_mode = (channel.mode or "FM").upper()
        mode = _MODE_FAMILY.get(raw_mode, raw_mode)
        if mode not in ("FM", "AM"):
            raise ValueError(
                f"channel '{channel.display_name}' mode '{raw_mode}' is "
                "unsupported for CHIRP CSV export"
            )
        if mode == "AM" and channel.tx_permitted:
            raise ValueError(
                f"channel '{channel.display_name}' is AM with tx_permitted true: "
                "AM channels must be receive-only (no transmit authority on "
                "airband from an amateur station)"
            )

        duplex, offset = _duplex_and_offset(channel, dialect)
        # The NFM/FM split is a bandwidth distinction within FM; AM has no
        # narrow variant in chirp_common.MODES.
        if mode == "AM":
            chirp_mode = "AM"
        else:
            chirp_mode = "NFM" if is_narrow_fm(channel) else "FM"
        row = {
            "Location": str(number),
            "Name": channel.display_name,
            "Frequency": _format_frequency(channel.rx_frequency_mhz),
            "Duplex": duplex,
            "Offset": offset,
            "Mode": chirp_mode,
            "TStep": "5.00",
            "Skip": _skip(channel),
            "Comment": channel.notes or "",
        }
        row.update(_tone_fields(channel))
        writer.writerow(row)

    return output.getvalue()


def write_chirp_csv(
    path: Path, codeplug: ResolvedCodeplug, dialect: str = "chirp"
) -> None:
    """Write CHIRP CSV to ``path`` in ``dialect``."""

    path.write_text(
        chirp_csv_from_resolved(codeplug, dialect), encoding="utf-8"
    )
