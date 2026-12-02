"""Decode CHIRP CSV into neutral channels; the inverse of the CHIRP exporter.

This reads what CHIRP itself writes (File > Export to CSV), not only what
:mod:`..exporters.chirp_csv` produces, so the tone columns follow CHIRP's
meanings (``chirp_common.Memory``, checked against a ``kk7ds/chirp`` checkout):

- ``Tone``: ``rToneFreq`` is sent, nothing is required on receive.
- ``TSQL``: ``cToneFreq`` is both sent and required. ``rToneFreq`` is ignored
  in this mode and usually still holds the 88.5 default.
- ``DTCS``: ``DtcsCode`` is both sent and required. ``RxDtcsCode`` only
  applies in ``Cross`` mode.
- ``Cross``: ``CrossMode`` names the transmit and receive halves separately.

``Duplex`` accepts ``split`` and ``off`` here even though CHIRP's own CSV
parser rejects them, because CHIRP's writer emits whatever the memory holds.

A binary ``.img`` is not readable here. Decoding one needs CHIRP's drivers,
which are GPL-3 and reached only as a separate process.
"""

from __future__ import annotations

from csv import DictReader
from io import StringIO
from typing import Mapping

from ..exporters.chirp_csv import _tone_fields
from ..resolved import ResolvedChannel, ResolvedTones
from . import ImportedChannel, ImportedCodeplug

REQUIRED_COLUMNS = ("Location", "Name", "Frequency")

READ_COLUMNS = frozenset(
    {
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
        "Skip",
    }
)

# CHIRP mode -> (neutral mode family, bandwidth in kHz).
_MODES: dict[str, tuple[str, float | None]] = {
    "FM": ("FM", 25.0),
    "NFM": ("FM", 12.5),
    "AM": ("AM", None),
}

NOT_CSV = (
    "this is not a CHIRP CSV. Open the radio's image in CHIRP and use "
    "File > Export to CSV, then import that file"
)


def _number(row: Mapping[str, str], column: str, default: float, where: str) -> float:
    text = (row.get(column) or "").strip()
    if not text:
        return default
    try:
        return float(text)
    except ValueError as exc:
        raise ValueError(f"{where}: {column} '{text}' is not a number") from exc


def _dcs(row: Mapping[str, str], column: str, where: str) -> str:
    text = (row.get(column) or "").strip() or "023"
    if not text.isdigit():
        raise ValueError(f"{where}: {column} '{text}' is not a DCS code")
    return f"{int(text, 10):03d}"


def _tones(row: Mapping[str, str], where: str, lost: list[str]) -> ResolvedTones:
    tone_mode = (row.get("Tone") or "").strip()
    if not tone_mode:
        return ResolvedTones()

    rtone = _number(row, "rToneFreq", 88.5, where)
    ctone = _number(row, "cToneFreq", 88.5, where)
    dtcs = _dcs(row, "DtcsCode", where)
    rx_dtcs = _dcs(row, "RxDtcsCode", where)

    if tone_mode == "Tone":
        tones = ResolvedTones(ctcss_tx_hz=rtone)
    elif tone_mode == "TSQL":
        tones = ResolvedTones(ctcss_tx_hz=ctone, ctcss_rx_hz=ctone)
    elif tone_mode == "DTCS":
        tones = ResolvedTones(dcs_tx_code=dtcs, dcs_rx_code=dtcs)
    elif tone_mode == "Cross":
        cross = (row.get("CrossMode") or "").strip()
        transmit, arrow, receive = cross.partition("->")
        if not arrow or {transmit, receive} - {"", "Tone", "DTCS"}:
            raise ValueError(f"{where}: unknown CrossMode '{cross}'")
        tones = ResolvedTones(
            ctcss_tx_hz=rtone if transmit == "Tone" else None,
            ctcss_rx_hz=ctone if receive == "Tone" else None,
            dcs_tx_code=dtcs if transmit == "DTCS" else None,
            dcs_rx_code=rx_dtcs if receive == "DTCS" else None,
        )
        if {transmit, receive} == {"Tone", "DTCS"}:
            lost.append(
                f"CrossMode {cross} mixes CTCSS and DCS, which the CHIRP "
                "exporter cannot write back"
            )
    elif tone_mode in ("TSQL-R", "DTCS-R"):
        lost.append(
            f"tone mode {tone_mode} (reverse squelch) has no neutral equivalent; "
            "its tones were dropped"
        )
        return ResolvedTones()
    else:
        raise ValueError(f"{where}: unknown Tone mode '{tone_mode}'")

    polarity = (row.get("DtcsPolarity") or "NN").strip() or "NN"
    if polarity != "NN" and (tones.dcs_tx_code or tones.dcs_rx_code):
        lost.append(f"DCS polarity {polarity} (only normal polarity is carried)")
    return tones


def tones_as_exported(channel: ResolvedChannel) -> ResolvedTones | None:
    """The tones a radio holds after this channel is exported and loaded.

    Not always the channel's own. The exporter writes a receive-only tone, and
    a different tone each way, as ``TSQL``, which sends its one tone in both
    directions; a radio this project programmed therefore holds something the
    record does not literally say. Returns None for tones the exporter refuses.
    """

    try:
        fields = _tone_fields(channel)
    except ValueError:
        return None
    return _tones(fields, channel.display_name, [])


def _transmit_frequency(
    row: Mapping[str, str], receive_mhz: float, where: str
) -> float | None:
    duplex = (row.get("Duplex") or "").strip()
    offset = _number(row, "Offset", 0.0, where)
    if duplex == "":
        return receive_mhz
    if duplex == "+":
        return round(receive_mhz + offset, 6)
    if duplex == "-":
        return round(receive_mhz - offset, 6)
    if duplex == "split":
        return offset
    if duplex == "off":
        return None
    raise ValueError(f"{where}: unknown Duplex '{duplex}'")


def codeplug_from_chirp_csv(text: str) -> ImportedCodeplug:
    """Decode CHIRP CSV text. Empty memories are skipped, not reported."""

    reader = DictReader(StringIO(text))
    header = [name.strip() for name in (reader.fieldnames or []) if name]
    if any(column not in header for column in REQUIRED_COLUMNS):
        raise ValueError(NOT_CSV)

    channels: list[ImportedChannel] = []
    seen: set[int] = set()
    for row in reader:
        location = (row.get("Location") or "").strip()
        frequency = (row.get("Frequency") or "").strip()
        if not location or not frequency:
            continue
        if not location.lstrip("-").isdigit():
            raise ValueError(f"Location '{location}' is not a memory number")
        number = int(location)
        where = f"memory {number}"
        receive_mhz = _number(row, "Frequency", 0.0, where)
        if receive_mhz <= 0:
            continue
        if number in seen:
            raise ValueError(f"{where} appears more than once")
        seen.add(number)

        lost: list[str] = []
        raw_mode = (row.get("Mode") or "FM").strip().upper() or "FM"
        if raw_mode == "NAM":
            mode, bandwidth = "AM", None
            lost.append("narrow AM is read as plain AM")
        else:
            mode, bandwidth = _MODES.get(raw_mode, (raw_mode, None))

        extensions: dict[str, dict[str, str]] = {}
        skip = (row.get("Skip") or "").strip().upper()
        if skip in ("S", "P"):
            extensions["chirp"] = {"skip": skip}
        elif skip:
            lost.append(f"Skip value '{skip}' (CHIRP defines only S and P)")

        channels.append(
            ImportedChannel(
                number=number,
                name=(row.get("Name") or "").strip(),
                rx_frequency_mhz=receive_mhz,
                tx_frequency_mhz=_transmit_frequency(row, receive_mhz, where),
                mode=mode,
                bandwidth_khz=bandwidth,
                tones=_tones(row, where, lost),
                extensions=extensions,
                lost=tuple(lost),
            )
        )

    if not channels:
        raise ValueError("the CSV holds no programmed memories")

    notes: list[str] = []
    unread = [column for column in header if column not in READ_COLUMNS]
    if unread:
        notes.append(f"CSV columns not read: {', '.join(unread)}.")
    notes.append(
        "CHIRP CSV has no zones, scan lists or radio settings, so the draft "
        "holds one zone and none of the radio's settings."
    )
    return ImportedCodeplug(
        source_format="chirp-csv",
        channels=tuple(sorted(channels, key=lambda channel: channel.number)),
        notes=tuple(notes),
    )
