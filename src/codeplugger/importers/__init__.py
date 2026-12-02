"""Decode a radio's own files into the neutral channel shape.

Each module here is the inverse of an exporter in :mod:`..exporters`: where an
exporter turns resolved channels into the file a radio's toolchain wants, an
importer turns that file back into channels. The result is never a data
source. It feeds :mod:`..importing`, which matches each channel against SSRF
and writes draft *source* for a person to review.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..resolved import ResolvedTones


@dataclass(frozen=True)
class ImportedChannel:
    """One memory as the radio holds it, in exporter-neutral terms.

    Frequencies and tones are the operator's, as in
    :class:`..resolved.ResolvedChannel`: ``tx`` is what this radio sends.
    ``tx_frequency_mhz`` is None when the memory is stored unable to transmit.
    ``lost`` lists what the memory held that this shape cannot carry.
    """

    number: int
    name: str
    rx_frequency_mhz: float
    tx_frequency_mhz: float | None
    mode: str
    bandwidth_khz: float | None = None
    tones: ResolvedTones = field(default_factory=ResolvedTones)
    extensions: dict[str, Any] = field(default_factory=dict)
    lost: tuple[str, ...] = ()


@dataclass(frozen=True)
class ImportedCodeplug:
    """Every memory decoded from one file, plus what the decode left behind."""

    source_format: str
    channels: tuple[ImportedChannel, ...]
    notes: tuple[str, ...] = ()
