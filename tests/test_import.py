from __future__ import annotations

from pathlib import Path
import textwrap

import pytest
import yaml

from codeplugger.catalog import find_radio
from codeplugger.cli import main
from codeplugger.exporters.chirp_csv import chirp_csv_from_resolved
from codeplugger.importers.chirp_csv import codeplug_from_chirp_csv
from codeplugger.importing import import_codeplug
from codeplugger.profile import PROJECT_ROOT, installed_ssrf_root
from codeplugger.resolved import ResolvedTones, resolve_codeplug

# Every fixture here is synthetic. A real read carries private names and
# unpublished frequencies, so none is ever committed.

HEADER = (
    "Location,Name,Frequency,Duplex,Offset,Tone,rToneFreq,cToneFreq,DtcsCode,"
    "DtcsPolarity,RxDtcsCode,CrossMode,Mode,TStep,Skip,Comment"
)

RADIO = "baofeng_uv5r_mini"


def _row(
    location: int,
    name: str,
    frequency: float,
    *,
    duplex: str = "",
    offset: float = 0.0,
    tone: str = "",
    rtone: float = 88.5,
    ctone: float = 88.5,
    dtcs: str = "023",
    rx_dtcs: str = "023",
    cross: str = "Tone->Tone",
    mode: str = "FM",
) -> str:
    return (
        f"{location},{name},{frequency:.6f},{duplex},{offset:.6f},{tone},{rtone},"
        f"{ctone},{dtcs},NN,{rx_dtcs},{cross},{mode},5.00,,"
    )


def _csv(tmp_path: Path, *rows: str) -> Path:
    path = tmp_path / "radio.csv"
    path.write_text("\n".join([HEADER, *rows]) + "\n", encoding="utf-8")
    return path


def _club_root(tmp_path: Path, precedence: int | None = None) -> Path:
    """An overlay holding one repeater: 146.940 -0.6, CTCSS 100.0 to key it."""

    root = tmp_path / "club-ssrf"
    root.mkdir()
    if precedence is not None:
        (root / "_root.yml").write_text(
            yaml.safe_dump({"ssrf_root": {"id": "club", "precedence": precedence}}),
            encoding="utf-8",
        )
    (root / "club.yml").write_text(
        textwrap.dedent(
            """
            stations:
              - id: stn_w9test
                call_sign: "W9TEST"
                service: "amateur"
            rf_chains:
              - id: chain_w9test
                station_id: stn_w9test
                tx: {freq_mhz: 146.94, emission: "16K0F3E"}
                rx: {freq_mhz: 146.34}
                mode: {type: "FM", ctcss_rx_hz: 100.0}
            assignments:
              - id: asgn_w9test
                rf_chain_id: chain_w9test
                channel_name: "W9TEST"
                usage: "repeater"
            """
        ),
        encoding="utf-8",
    )
    return root


def _assignments(result) -> list:
    profile = yaml.safe_load(result.profile_path.read_text(encoding="utf-8"))
    return profile["zones"][0]["assignments"]


# -- decoding ---------------------------------------------------------------


def test_decoder_reads_tones_the_way_chirp_means_them() -> None:
    """TSQL and DTCS use one column for both directions; the other is stale."""

    text = "\n".join(
        [
            HEADER,
            _row(1, "TONE", 146.94, duplex="-", offset=0.6, tone="Tone", rtone=107.2),
            _row(2, "TSQL", 446.0, tone="TSQL", rtone=88.5, ctone=114.8, mode="NFM"),
            _row(3, "DTCS", 462.575, tone="DTCS", dtcs="047", rx_dtcs="023"),
            _row(4, "CROSS", 462.6, tone="Cross", dtcs="051", rx_dtcs="065", cross="DTCS->DTCS"),
            _row(5, "SPLIT", 462.55, duplex="split", offset=467.55),
            _row(6, "RXONLY", 162.55, duplex="off"),
        ]
    )
    one, two, three, four, five, six = codeplug_from_chirp_csv(text).channels

    assert one.tx_frequency_mhz == pytest.approx(146.34)
    assert one.tones == ResolvedTones(ctcss_tx_hz=107.2)
    assert two.tones == ResolvedTones(ctcss_tx_hz=114.8, ctcss_rx_hz=114.8)
    assert (two.mode, two.bandwidth_khz) == ("FM", 12.5)
    assert three.tones == ResolvedTones(dcs_tx_code="047", dcs_rx_code="047")
    assert four.tones == ResolvedTones(dcs_tx_code="051", dcs_rx_code="065")
    assert five.tx_frequency_mhz == pytest.approx(467.55)
    assert six.tx_frequency_mhz is None


# -- matching ---------------------------------------------------------------


def test_importing_a_built_codeplug_gives_back_its_profile(tmp_path: Path) -> None:
    """The importer is the exporter's inverse, labels and order included."""

    source = PROJECT_ROOT / "examples" / "profiles" / RADIO / "example.yml"
    built = resolve_codeplug(source, [installed_ssrf_root()])
    image = tmp_path / "codeplug.csv"
    image.write_text(chirp_csv_from_resolved(built), encoding="utf-8")

    result = import_codeplug(
        image, find_radio(RADIO), tmp_path / "drafts", ssrf_roots=[installed_ssrf_root()]
    )

    wanted = yaml.safe_load(source.read_text(encoding="utf-8"))["zones"][0]["assignments"]
    assert _assignments(result) == wanted
    assert result.overlay_root is None
    assert result.verification.resolves
    assert result.verification.mismatches == ()


# A root that declares its own precedence outranks command-line order, so the
# drafted root has to declare a higher one or its patch finds nothing to patch.
@pytest.mark.parametrize("precedence", [None, 100])
def test_a_correction_is_proposed_only_for_the_record_the_radio_names(
    tmp_path: Path, precedence: int | None
) -> None:
    """Frequencies are reused, so a tone difference alone identifies nothing."""

    image = _csv(
        tmp_path,
        _row(1, "W9TEST", 146.94, duplex="-", offset=0.6, tone="Tone", rtone=107.2),
        _row(2, "OTHER", 146.94, duplex="-", offset=0.6, tone="Tone", rtone=123.0),
    )
    roots = [installed_ssrf_root(), _club_root(tmp_path, precedence)]
    result = import_codeplug(
        image, find_radio(RADIO), tmp_path / "drafts", ssrf_roots=roots, profile_id="bench"
    )

    assert [match.kind for match in result.matches] == ["reconcile", "draft"]
    reconcile = yaml.safe_load(
        (result.overlay_root / "reconcile.yml").read_text(encoding="utf-8")
    )
    # SSRF describes the repeater, which *receives* the tone this radio sends.
    assert reconcile["overrides"] == {
        "rf_chains": [{"id": "chain_w9test", "patch": {"mode": {"ctcss_rx_hz": 107.2}}}]
    }
    assert "asgn_w9test (tone differs)" in (result.overlay_root / "drafts.yml").read_text(
        encoding="utf-8"
    )

    # With the drafted root in use, the draft builds what the radio holds.
    assert result.verification.resolves
    assert result.verification.mismatches == ()
    built = resolve_codeplug(result.profile_path, [*roots, result.overlay_root])
    assert built.channels[0].tones.ctcss_tx_hz == 107.2


def test_a_radio_this_tool_programmed_does_not_read_back_as_a_disagreement(
    tmp_path: Path,
) -> None:
    """The exporter writes a receive-only tone as TSQL, which also sends it."""

    root = tmp_path / "club-ssrf"
    root.mkdir()
    (root / "club.yml").write_text(
        textwrap.dedent(
            """
            stations:
              - id: stn_w9tone
                service: "amateur"
            rf_chains:
              - id: chain_w9tone
                station_id: stn_w9tone
                tx: {freq_mhz: 147.03, emission: "16K0F3E"}
                rx: {freq_mhz: 147.63}
                mode: {type: "FM", ctcss_tx_hz: 131.8}
            assignments:
              - id: asgn_w9tone
                rf_chain_id: chain_w9tone
                channel_name: "W9TONE"
                usage: "repeater"
            """
        ),
        encoding="utf-8",
    )
    source = tmp_path / "source.yml"
    source.write_text(
        yaml.safe_dump(
            {
                "version": "0.1",
                "id": "source",
                "name": "Source",
                "radio": RADIO,
                "zones": [{"id": "main", "name": "Main", "assignments": ["asgn_w9tone"]}],
            }
        ),
        encoding="utf-8",
    )
    roots = [installed_ssrf_root(), root]
    image = tmp_path / "codeplug.csv"
    image.write_text(
        chirp_csv_from_resolved(resolve_codeplug(source, roots)), encoding="utf-8"
    )
    assert ",TSQL," in image.read_text(encoding="utf-8")

    result = import_codeplug(image, find_radio(RADIO), tmp_path / "drafts", ssrf_roots=roots)

    assert [match.kind for match in result.matches] == ["exact"]
    assert result.overlay_root is None
    assert "sends a tone SSRF does not ask for: 1." in result.report_path.read_text(
        encoding="utf-8"
    )


def test_a_radio_read_never_grants_transmit(tmp_path: Path) -> None:
    """Unmatched memories are drafted receive-only; a human lifts that."""

    image = _csv(
        tmp_path,
        _row(1, "GMRS 01", 462.5625, mode="NFM"),
        _row(2, "GMRS 02", 462.5875, duplex="off", mode="NFM"),
        _row(5, "CAMP", 462.5625, mode="NFM"),
        _row(6, "UNKNOWN", 449.0125, duplex="-", offset=5.0, tone="TSQL", ctone=69.3),
    )
    roots = [installed_ssrf_root()]
    result = import_codeplug(
        image, find_radio(RADIO), tmp_path / "drafts", ssrf_roots=roots, profile_id="bench"
    )

    assert _assignments(result) == [
        "asgn_gmrs_01",
        # Stored unable to transmit where SSRF allows it: profile policy.
        {"id": "asgn_gmrs_02", "tx_permitted": False},
        {"next_channel": 5},
        # A second label for a channel already used cannot be the same entry.
        {"id": "asgn_bench_m005", "tx_permitted": False},
        {"id": "asgn_bench_m006", "tx_permitted": False},
    ]
    built = resolve_codeplug(result.profile_path, [*roots, result.overlay_root])
    by_number = dict(built.numbered_channels())
    assert sorted(by_number) == [1, 2, 5, 6]
    assert by_number[1].tx_permitted
    assert not any(by_number[number].tx_permitted for number in (2, 5, 6))
    assert by_number[5].display_name == "CAMP"
    assert by_number[6].rx_frequency_mhz == 449.0125
    assert "TODO" in by_number[6].notes


# -- guardrails -------------------------------------------------------------


def test_import_never_overwrites_or_writes_into_source_data(tmp_path: Path) -> None:
    image = _csv(tmp_path, _row(1, "GMRS 01", 462.5625, mode="NFM"))
    radio = find_radio(RADIO)
    root = _club_root(tmp_path)
    roots = [installed_ssrf_root(), root]

    existing = tmp_path / "existing"
    existing.mkdir()
    with pytest.raises(ValueError, match="already exists"):
        import_codeplug(image, radio, existing, ssrf_roots=roots)
    assert list(existing.iterdir()) == []

    with pytest.raises(ValueError, match="inside an SSRF root"):
        import_codeplug(image, radio, root / "drafts", ssrf_roots=roots)
    with pytest.raises(ValueError, match="codeplugger checkout"):
        import_codeplug(image, radio, PROJECT_ROOT / "import-test-drafts", ssrf_roots=roots)
    assert sorted(path.name for path in root.iterdir()) == ["club.yml"]
    assert not (PROJECT_ROOT / "import-test-drafts").exists()


def test_a_file_that_is_not_chirp_csv_leaves_nothing_behind(tmp_path: Path) -> None:
    image = tmp_path / "radio.img"
    image.write_bytes(b"\x00\xff\x10\x80" * 64)
    out = tmp_path / "drafts"

    with pytest.raises(ValueError, match="Export to CSV"):
        import_codeplug(image, find_radio(RADIO), out, ssrf_roots=[installed_ssrf_root()])
    assert not out.exists()

    with pytest.raises(ValueError, match="CHIRP CSV only"):
        import_codeplug(
            image, find_radio("baofeng_dm32"), out, ssrf_roots=[installed_ssrf_root()]
        )


def test_the_command_warns_that_a_read_is_private(tmp_path: Path, capsys) -> None:
    image = _csv(tmp_path, _row(1, "GMRS 01", 462.5625, mode="NFM"))
    out = tmp_path / "drafts"

    assert main(["import", "--radio", RADIO, "--image", str(image), "--out", str(out)]) == 0
    captured = capsys.readouterr()
    assert "exact:     1" in captured.out
    assert "unpublished frequencies" in captured.err
    assert "unpublished frequencies" in (out / "report.md").read_text(encoding="utf-8")

    # A second run names the same directory, which now exists.
    assert main(["import", "--radio", RADIO, "--image", str(image), "--out", str(out)]) == 1
    assert "already exists" in capsys.readouterr().err
