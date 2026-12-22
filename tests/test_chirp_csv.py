from __future__ import annotations

import csv
import io

import pytest

from codeplugger.exporters.chirp_csv import chirp_csv_from_resolved
from codeplugger.resolved import (
    ResolvedChannel,
    ResolvedCodeplug,
    ResolvedTones,
    ResolvedZone,
)


def _codeplug(channels: list[ResolvedChannel]) -> ResolvedCodeplug:
    refs = tuple(channel.reference for channel in channels)
    return ResolvedCodeplug(
        radio_id="baofeng_uv5r_mini",
        radio_instance_id="5rm_01",
        radio_instance=None,
        channels=tuple(channels),
        zones=(ResolvedZone(id="z1", name="Reference", channel_references=refs),),
    )


def test_chirp_csv_preserves_channel_order_and_fields() -> None:
    channels = [
        ResolvedChannel(
            reference="asg_1",
            assignment_id="asg_1",
            display_name="SIMPLEX",
            rx_frequency_mhz=146.520,
            tx_frequency_mhz=146.520,
            mode="FM",
            service="amateur",
            tones=ResolvedTones(),
            tx_permitted=True,
            notes="local simplex",
        ),
        ResolvedChannel(
            reference="asg_2",
            assignment_id="asg_2",
            display_name="RPT-",
            rx_frequency_mhz=147.390,
            tx_frequency_mhz=146.790,
            mode="FM",
            service="amateur",
            tones=ResolvedTones(ctcss_tx_hz=100.0),
            tx_permitted=True,
            notes=None,
        ),
    ]
    text = chirp_csv_from_resolved(_codeplug(channels))
    rows = list(csv.DictReader(io.StringIO(text)))

    assert [row["Location"] for row in rows] == ["1", "2"]
    assert [row["Name"] for row in rows] == ["SIMPLEX", "RPT-"]
    assert rows[0]["Frequency"] == "146.520000"
    assert rows[0]["Duplex"] == ""
    assert rows[0]["Offset"] == "0.000000"
    assert rows[0]["Comment"] == "local simplex"
    assert rows[1]["Duplex"] == "-"
    assert rows[1]["Offset"] == "0.600000"
    assert rows[1]["Tone"] == "Tone"
    assert rows[1]["rToneFreq"] == "100.0"


def _receive_only_channel() -> ResolvedChannel:
    return ResolvedChannel(
        reference="wx1",
        assignment_id="wx1",
        display_name="WX1",
        rx_frequency_mhz=162.550,
        tx_frequency_mhz=None,
        mode="FM",
        service="weather",
        tones=ResolvedTones(),
        tx_permitted=False,
        notes="receive only",
    )


def test_chirp_csv_emits_receive_only_channels_as_simplex() -> None:
    """Receive-only channels export as plain simplex, not ``Duplex=off``.

    ``off`` is rejected by CHIRP's CSV parser, and our reference codeplugs
    store receive-only blocks as ``tx == rx`` anyway.
    """

    text = chirp_csv_from_resolved(_codeplug([_receive_only_channel()]))
    row = list(csv.DictReader(io.StringIO(text)))[0]

    assert row["Duplex"] == ""
    assert row["Offset"] == "0.000000"
    assert row["Frequency"] == "162.550000"
    # The receive-only intent has to survive somewhere the parser keeps.
    assert row["Name"] == "WX1"


def test_chirp_csv_never_emits_duplex_values_chirp_cannot_parse() -> None:
    """Guard the parser contract: Duplex is always ``+``, ``-`` or empty.

    Mirrors the accepted set in ``chirp_common.really_from_csv``.
    """

    channels = [
        _receive_only_channel(),
        # A >30 MHz spread previously became "split", which CHIRP rejects.
        ResolvedChannel(
            reference="wide",
            assignment_id="wide",
            display_name="WIDE SPLIT",
            rx_frequency_mhz=145.000,
            tx_frequency_mhz=440.000,
            mode="FM",
            service="amateur",
            tones=ResolvedTones(),
            tx_permitted=True,
            notes=None,
        ),
        ResolvedChannel(
            reference="rpt",
            assignment_id="rpt",
            display_name="RPT+",
            rx_frequency_mhz=462.550,
            tx_frequency_mhz=467.550,
            mode="FM",
            service="gmrs",
            tones=ResolvedTones(),
            tx_permitted=True,
            notes=None,
        ),
    ]

    rows = list(csv.DictReader(io.StringIO(chirp_csv_from_resolved(_codeplug(channels)))))

    assert [row["Duplex"] for row in rows] == ["", "+", "+"]
    for row in rows:
        assert row["Duplex"] in {"+", "-", ""}


def test_chirp_csv_wide_split_offset_is_the_true_difference() -> None:
    """A wide split is emitted as a real offset, so TX is not silently lost."""

    channels = [
        ResolvedChannel(
            reference="wide",
            assignment_id="wide",
            display_name="WIDE SPLIT",
            rx_frequency_mhz=145.000,
            tx_frequency_mhz=440.000,
            mode="FM",
            service="amateur",
            tones=ResolvedTones(),
            tx_permitted=True,
            notes=None,
        )
    ]
    row = list(csv.DictReader(io.StringIO(chirp_csv_from_resolved(_codeplug(channels)))))[0]

    assert row["Duplex"] == "+"
    assert row["Offset"] == "295.000000"


def test_chirp_csv_mode_follows_bandwidth() -> None:
    """12.5 kHz channels must import as NFM, not wide FM."""

    channels = [
        ResolvedChannel(
            reference="narrow",
            assignment_id="narrow",
            display_name="MURS",
            rx_frequency_mhz=154.600,
            tx_frequency_mhz=154.600,
            mode="FM",
            service="murs",
            tones=ResolvedTones(),
            tx_permitted=True,
            notes=None,
            bandwidth_khz=12.5,
        ),
        ResolvedChannel(
            reference="wide",
            assignment_id="wide",
            display_name="GMRS",
            rx_frequency_mhz=462.550,
            tx_frequency_mhz=462.550,
            mode="FM",
            service="gmrs",
            tones=ResolvedTones(),
            tx_permitted=True,
            notes=None,
            bandwidth_khz=25.0,
        ),
        ResolvedChannel(
            reference="unknown",
            assignment_id="unknown",
            display_name="UNKNOWN BW",
            rx_frequency_mhz=146.520,
            tx_frequency_mhz=146.520,
            mode="FM",
            service="amateur",
            tones=ResolvedTones(),
            tx_permitted=True,
            notes=None,
        ),
    ]

    rows = list(csv.DictReader(io.StringIO(chirp_csv_from_resolved(_codeplug(channels)))))

    assert [row["Mode"] for row in rows] == ["NFM", "FM", "FM"]


def test_chirp_csv_accepts_nfm_chains_without_a_published_bandwidth() -> None:
    """SSRF spells narrow FM as its own mode type; CHIRP export must not
    reject it (#36). Part 90 public safety documents routinely give the mode
    as NFM and never publish a bandwidth, so the bandwidth heuristic alone
    would silently widen them to 25 kHz FM."""

    channels = [
        ResolvedChannel(
            reference="paging",
            assignment_id="paging",
            display_name="SXPAGE",
            rx_frequency_mhz=155.0625,
            tx_frequency_mhz=155.0625,
            mode="NFM",
            service="public_safety",
            tones=ResolvedTones(),
            tx_permitted=False,
            notes=None,
        )
    ]

    rows = list(csv.DictReader(io.StringIO(chirp_csv_from_resolved(_codeplug(channels)))))

    assert [row["Mode"] for row in rows] == ["NFM"]


def test_chirp_csv_nfm_stays_narrow_even_with_a_wide_bandwidth() -> None:
    """An explicit NFM mode wins over a contradictory bandwidth field."""

    channels = [
        ResolvedChannel(
            reference="nfm_wide_bw",
            assignment_id="nfm_wide_bw",
            display_name="ODD",
            rx_frequency_mhz=154.280,
            tx_frequency_mhz=154.280,
            mode="NFM",
            service="public_safety",
            tones=ResolvedTones(),
            tx_permitted=False,
            notes=None,
            bandwidth_khz=25.0,
        )
    ]

    rows = list(csv.DictReader(io.StringIO(chirp_csv_from_resolved(_codeplug(channels)))))

    assert [row["Mode"] for row in rows] == ["NFM"]


def test_chirp_csv_omits_power_column() -> None:
    """``chirp_common.parse_power`` takes watts only and fails the whole row
    on ``""`` or a level name, so the column is left out entirely."""

    text = chirp_csv_from_resolved(_codeplug([_receive_only_channel()]))

    assert "Power" not in text.splitlines()[0].split(",")


def test_chirp_csv_skip_defaults_to_empty() -> None:
    text = chirp_csv_from_resolved(_codeplug([_receive_only_channel()]))
    row = list(csv.DictReader(io.StringIO(text)))[0]

    assert row["Skip"] == ""


def test_chirp_csv_skip_comes_from_the_chirp_extension() -> None:
    """``extensions.chirp.skip`` is how a channel leaves the scan."""

    channels = [
        ResolvedChannel(
            reference="wx1",
            assignment_id="wx1",
            display_name="WX 1",
            rx_frequency_mhz=162.550,
            tx_frequency_mhz=None,
            mode="FM",
            service="weather",
            tones=ResolvedTones(),
            tx_permitted=False,
            notes=None,
            extensions={"chirp": {"skip": "S"}},
        ),
        ResolvedChannel(
            reference="call",
            assignment_id="call",
            display_name="2MCALL",
            rx_frequency_mhz=146.520,
            tx_frequency_mhz=146.520,
            mode="FM",
            service="amateur",
            tones=ResolvedTones(),
            tx_permitted=True,
            notes=None,
            extensions={"chirp": {"skip": "p"}},
        ),
    ]

    rows = list(csv.DictReader(io.StringIO(chirp_csv_from_resolved(_codeplug(channels)))))

    assert [row["Skip"] for row in rows] == ["S", "P"]


def test_chirp_csv_rejects_unknown_skip_values() -> None:
    channels = [
        ResolvedChannel(
            reference="wx1",
            assignment_id="wx1",
            display_name="WX 1",
            rx_frequency_mhz=162.550,
            tx_frequency_mhz=None,
            mode="FM",
            service="weather",
            tones=ResolvedTones(),
            tx_permitted=False,
            notes=None,
            extensions={"chirp": {"skip": "skip"}},
        )
    ]

    with pytest.raises(ValueError, match="skip"):
        chirp_csv_from_resolved(_codeplug(channels))


def test_chirp_csv_ignores_extensions_for_other_backends() -> None:
    channels = [
        ResolvedChannel(
            reference="wx1",
            assignment_id="wx1",
            display_name="WX 1",
            rx_frequency_mhz=162.550,
            tx_frequency_mhz=None,
            mode="FM",
            service="weather",
            tones=ResolvedTones(),
            tx_permitted=False,
            notes=None,
            extensions={"qdmr": {"skip": "nonsense"}},
        )
    ]
    row = list(csv.DictReader(io.StringIO(chirp_csv_from_resolved(_codeplug(channels)))))[0]

    assert row["Skip"] == ""


def test_chirp_csv_rejects_non_fm_modes() -> None:
    channels = [
        ResolvedChannel(
            reference="dmr_1",
            assignment_id="dmr_1",
            display_name="DMR TG",
            rx_frequency_mhz=443.100,
            tx_frequency_mhz=448.100,
            mode="DMR",
            service="dmr",
            tones=ResolvedTones(),
            tx_permitted=True,
            notes=None,
        )
    ]

    with pytest.raises(ValueError, match="unsupported"):
        chirp_csv_from_resolved(_codeplug(channels))


def _airband_channel(*, tx_permitted: bool = False) -> ResolvedChannel:
    return ResolvedChannel(
        reference="twr",
        assignment_id="twr",
        display_name="ORD TWR",
        rx_frequency_mhz=120.750,
        tx_frequency_mhz=None,
        mode="AM",
        service="airband",
        tones=ResolvedTones(),
        tx_permitted=tx_permitted,
        notes="tower",
    )


def test_chirp_csv_exports_am_airband_as_receive_only() -> None:
    text = chirp_csv_from_resolved(_codeplug([_airband_channel()]))
    row = list(csv.DictReader(io.StringIO(text)))[0]

    assert row["Mode"] == "AM"
    assert row["Frequency"] == "120.750000"
    assert row["Duplex"] == ""
    assert row["Offset"] == "0.000000"


def test_chirp_csv_refuses_to_transmit_on_am() -> None:
    # A legal constraint, not a hardware one: there is no Part 97 authority to
    # transmit on airband, so this is refused regardless of what the radio can do.
    with pytest.raises(ValueError, match="receive-only"):
        chirp_csv_from_resolved(_codeplug([_airband_channel(tx_permitted=True)]))


def test_chirp_csv_am_has_no_narrow_variant() -> None:
    """Bandwidth picks NFM vs FM, but never narrows AM: chirp_common has no NAM."""

    channels = [
        ResolvedChannel(
            reference="twr",
            assignment_id="twr",
            display_name="ORD TWR",
            rx_frequency_mhz=120.750,
            tx_frequency_mhz=None,
            mode="AM",
            service="airband",
            tones=ResolvedTones(),
            tx_permitted=False,
            bandwidth_khz=12.5,
            notes=None,
        )
    ]

    row = list(csv.DictReader(io.StringIO(chirp_csv_from_resolved(_codeplug(channels)))))[0]
    assert row["Mode"] == "AM"


def test_chirp_csv_zero_pads_dtcs_codes() -> None:
    """DTCS codes are three-digit, matching CHIRP's own "%03i" output.

    Code 23 must serialize as "023"; bare "23" is inconsistent with every
    reference export even though CHIRP's parser would accept it.
    """

    channels = [
        ResolvedChannel(
            reference="dcs",
            assignment_id="dcs",
            display_name="FAM ALL",
            rx_frequency_mhz=462.575,
            tx_frequency_mhz=462.575,
            mode="FM",
            service="gmrs",
            tones=ResolvedTones(dcs_tx_code=23, dcs_rx_code=23),
            tx_permitted=True,
            notes="All",
        )
    ]
    row = list(csv.DictReader(io.StringIO(chirp_csv_from_resolved(_codeplug(channels)))))[0]

    assert row["Tone"] == "DTCS"
    assert row["DtcsCode"] == "023"
    assert row["RxDtcsCode"] == "023"


def test_chirp_csv_cps_dialect_keeps_receive_only_channels_inhibited() -> None:
    """``cps`` writes the one Duplex value CHIRP cannot read, on purpose.

    The Open-UV5R-Mini CPS turns ``Duplex=off`` into its ``tx = 0`` inhibit, so
    a NOAA row imported there stays receive-only instead of quietly becoming a
    transmit-capable simplex channel on 162 MHz.
    """

    text = chirp_csv_from_resolved(_codeplug([_receive_only_channel()]), "cps")
    row = list(csv.DictReader(io.StringIO(text)))[0]

    assert row["Duplex"] == "off"
    assert row["Offset"] == "0.000000"
    assert row["Frequency"] == "162.550000"


def test_chirp_csv_cps_duplex_matches_what_the_cps_compares_against() -> None:
    """cps.js lowercases Duplex then compares to the literal ``'off'``.

    Any other spelling falls through to ``tx = f`` and the inhibit is lost
    silently, so pin the exact byte sequence.
    """

    text = chirp_csv_from_resolved(_codeplug([_receive_only_channel()]), "cps")
    row = list(csv.DictReader(io.StringIO(text)))[0]

    assert row["Duplex"] == row["Duplex"].lower() == "off"


def test_chirp_csv_dialect_defaults_to_chirp() -> None:
    """The default must stay CHIRP-importable; ``cps`` is strictly opt-in."""

    default = chirp_csv_from_resolved(_codeplug([_receive_only_channel()]))
    explicit = chirp_csv_from_resolved(_codeplug([_receive_only_channel()]), "chirp")

    assert default == explicit
    assert list(csv.DictReader(io.StringIO(default)))[0]["Duplex"] == ""


def test_chirp_csv_cps_dialect_changes_nothing_for_transmit_channels() -> None:
    """Only receive-only rows differ between the dialects.

    A dialect that drifted anywhere else would make the two artifacts describe
    two different radios.
    """

    channels = [
        ResolvedChannel(
            reference="rpt",
            assignment_id="rpt",
            display_name="RPT+",
            rx_frequency_mhz=462.550,
            tx_frequency_mhz=467.550,
            mode="FM",
            service="gmrs",
            tones=ResolvedTones(ctcss_tx_hz=100.0),
            tx_permitted=True,
            notes=None,
        ),
        ResolvedChannel(
            reference="simplex",
            assignment_id="simplex",
            display_name="SIMPLEX",
            rx_frequency_mhz=146.520,
            tx_frequency_mhz=146.520,
            mode="FM",
            service="amateur",
            tones=ResolvedTones(),
            tx_permitted=True,
            notes=None,
        ),
    ]

    assert chirp_csv_from_resolved(_codeplug(channels), "cps") == (
        chirp_csv_from_resolved(_codeplug(channels), "chirp")
    )


def test_chirp_csv_rejects_an_unknown_dialect() -> None:
    """A typo must fail loudly, not fall back to the CHIRP default.

    Falling back would hand the caller a file whose receive-only rows transmit.
    """

    with pytest.raises(ValueError, match="unknown chirp-csv dialect"):
        chirp_csv_from_resolved(_codeplug([_receive_only_channel()]), "csp")
