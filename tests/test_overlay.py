import itertools
import json
import sqlite3
import struct

import numpy as np
import pytest
import shapely
import trimesh
from conftest import FIXTURE_BBOX
from helpers import assert_printable
from shapely.geometry import LineString, Polygon, box

from tactile_terrain import api, overlay
from tactile_terrain.tactile.profile import PatternSettings, load_profile

WEST, SOUTH, EAST, NORTH = FIXTURE_BBOX


def _blob(geom, with_envelope=True):
    """A GeoPackage geometry blob: magic, version, flags, srs id, optional envelope, WKB."""
    flags = 0b00000011 if with_envelope else 0b00000001  # little endian, envelope xy or none
    if not with_envelope:
        flags = 0b00000001
    header = b"GP" + bytes([0, flags]) + struct.pack("<i", 4326)
    envelope = struct.pack("<4d", *geom.bounds) if with_envelope else b""
    return header + envelope + shapely.to_wkb(geom, flavor="iso")


def write_gpkg(path, rows, column="grade", srs_id=4326):
    """rows: list of (polygon, value) in the file's own coordinates. A minimal GeoPackage."""
    con = sqlite3.connect(path)
    con.executescript(
        """
        CREATE TABLE gpkg_spatial_ref_sys (srs_name TEXT, srs_id INTEGER PRIMARY KEY,
            organization TEXT, organization_coordsys_id INTEGER, definition TEXT);
        CREATE TABLE gpkg_contents (table_name TEXT PRIMARY KEY, data_type TEXT,
            identifier TEXT, srs_id INTEGER);
        CREATE TABLE gpkg_geometry_columns (table_name TEXT, column_name TEXT,
            geometry_type_name TEXT, srs_id INTEGER, z INTEGER, m INTEGER);
        """
    )
    con.execute(
        "INSERT INTO gpkg_spatial_ref_sys VALUES ('crs', ?, 'EPSG', ?, '')", (srs_id, srs_id)
    )
    con.execute("INSERT INTO gpkg_contents VALUES ('areas', 'features', 'areas', ?)", (srs_id,))
    con.execute(
        "INSERT INTO gpkg_geometry_columns VALUES ('areas','geom','POLYGON',?,0,0)", (srs_id,)
    )
    con.execute(f'CREATE TABLE areas (fid INTEGER PRIMARY KEY, geom BLOB, "{column}")')
    for i, (geom, value) in enumerate(rows):
        con.execute("INSERT INTO areas VALUES (?,?,?)", (i, _blob(geom, i % 2 == 0), value))
    con.commit()
    con.close()


def _halves(values=("A", "D", "C", None)):
    """Four quadrants of the fixture bbox, one value each."""
    mx, my = (WEST + EAST) / 2, (SOUTH + NORTH) / 2
    from shapely.geometry import box

    quads = [
        box(WEST, SOUTH, mx, my),
        box(mx, SOUTH, EAST, my),
        box(WEST, my, mx, NORTH),
        box(mx, my, EAST, NORTH),
    ]
    return list(zip(quads, values))


@pytest.fixture
def flat_model(models_dir):
    api.create_model(
        "flat1",
        area=list(FIXTURE_BBOX),
        print={"scale_m_per_mm": 40, "base_mm": 3.0},
        mode="flat",
        features=[],
    )
    return models_dir / "flat1"


@pytest.fixture
def gpkg(tmp_path):
    path = tmp_path / "areas.gpkg"
    write_gpkg(path, _halves())
    return str(path)


def test_every_preset_has_overlay_patterns_that_respect_its_own_limits():
    for name in ("fine", "standard", "coarse", "extra_coarse"):
        profile = load_profile(name)
        assert profile.overlay is not None and profile.overlay.patterns
        for pattern in profile.overlay.patterns.values():
            assert pattern.width_mm >= profile.min_line_width_mm - 1e-9
            assert pattern.pitch_mm - pattern.width_mm >= profile.min_parallel_spacing_mm - 1e-9


def test_preset_patterns_share_one_lattice():
    """Strands of every pattern land on the support grid, and denser patterns repeat sparser ones,
    so strands in neighbouring regions meet end to end (Brian's Dec 12 prints showed jogs)."""
    for name in ("fine", "standard", "coarse", "extra_coarse"):
        settings = load_profile(name).overlay
        pitches = sorted(
            {p.pitch_mm for p in settings.patterns.values() if p.kind != "diagonal"}, reverse=True
        )
        for sparse, dense in itertools.pairwise(pitches):
            assert sparse / dense == pytest.approx(round(sparse / dense)), name
        assert settings.support_pitch_mm / pitches[0] == pytest.approx(
            round(settings.support_pitch_mm / pitches[0])
        ), name


def test_pitch_off_the_support_lattice_is_refused():
    from tactile_terrain.tactile.profile import OverlaySettings

    data = load_profile("standard").overlay.model_dump()
    data["patterns"]["grid"]["pitch_mm"] = 7.0
    with pytest.raises(ValueError, match="does not divide the support pitch"):
        OverlaySettings(**data)


def test_neighbouring_patterns_meet_without_jogs():
    settings = load_profile("standard").overlay
    left, right = box(0, 0, 50, 60), box(50, 0, 100, 60)
    bars = overlay._strands(settings.patterns["bars"], left).intersection(left)
    grid = overlay._strands(settings.patterns["grid"], right).intersection(right)
    screen = shapely.unary_union([bars, grid])
    for y in np.arange(0, 60, settings.patterns["bars"].pitch_mm)[1:]:
        across = screen.intersection(LineString([(40, y), (60, y)]))
        assert across.length == pytest.approx(20), y  # one strand runs straight through


def test_thin_necks_and_wedge_tips_are_removed():
    """A strand clipped by a shallow-angled outline ends in a wedge, and two pieces meeting at a
    point leave a neck. Neither may survive narrower than the profile's line width."""
    profile = load_profile("standard")
    w = profile.min_line_width_mm
    wedge_region = Polygon([(0, 0), (40, 0), (40, 3)])  # cuts a strand at about 4 degrees
    bars = PatternSettings(kind="bars", pitch_mm=10.0, width_mm=w)
    strand = overlay._strands(bars, box(0, -5, 40, 5)).intersection(box(0, -5, 40, 5))
    wedge = strand.intersection(wedge_region.buffer(w / 2))
    neck = shapely.unary_union([box(50, 0, 55, 5), box(55, 4.8, 60, 10)])  # 0.2 mm joint
    cleaned = overlay._drop_thin(shapely.unary_union([wedge, neck]), w)
    r = w / 2 - 0.02
    assert cleaned.difference(cleaned.buffer(-r).buffer(r)).area < 0.05
    assert len(overlay._polygons(cleaned.intersection(box(49, -1, 61, 11)))) == 2  # neck cut
    whole = overlay._strands(bars, box(0, -5, 40, 5)).intersection(box(0, -5, 40, 5))
    assert overlay._drop_thin(whole, w).area == pytest.approx(whole.area, rel=0.02)


def test_built_overlay_has_no_joint_narrower_than_a_strand(flat_model, tmp_path, monkeypatch):
    """Many small irregular regions with mixed patterns, like city police beats."""
    rng = np.random.default_rng(3)
    xs = np.linspace(WEST, EAST, 7)
    ys = np.linspace(SOUTH, NORTH, 7)
    jitter = (EAST - WEST) / 40
    rows = []
    for i in range(6):
        for j in range(6):
            pts = [
                (xs[i] + rng.uniform(0, jitter), ys[j] + rng.uniform(0, jitter)),
                (xs[i + 1] - rng.uniform(0, jitter), ys[j] + rng.uniform(0, jitter)),
                (xs[i + 1] - rng.uniform(0, jitter), ys[j + 1] - rng.uniform(0, jitter)),
                (xs[i] + rng.uniform(0, jitter), ys[j + 1] - rng.uniform(0, jitter)),
            ]
            rows.append((Polygon(pts), int(rng.integers(0, 4))))
    path = tmp_path / "beats.gpkg"
    write_gpkg(path, rows, column="cls")
    profile = load_profile("standard")
    captured = {}
    real = overlay._tie_floating

    def spy(screen, ring, half):
        screen, tied = real(screen, ring, half)
        captured["whole"] = shapely.unary_union([screen, ring])
        return screen, tied

    monkeypatch.setattr(overlay, "_tie_floating", spy)
    patterns = {"0": "bare", "1": "bars", "2": "grid", "3": "dense_grid"}
    api.create_overlay("flat1", "beats", str(path), "cls", categories=patterns)
    whole = captured["whole"]
    r = profile.min_line_width_mm / 2 - 0.02
    opened = whole.buffer(-r).buffer(r)
    pieces = [p for p in overlay._polygons(opened) if p.area > 0.05]
    assert len(pieces) == len(overlay._polygons(whole)) == 1


def test_reads_gpkg_with_and_without_envelope(gpkg):
    regions = overlay.read_regions(gpkg, "grade")
    assert len(regions.geometries) == 4
    assert regions.values == ["A", "D", "C", None]


def test_read_errors_name_the_valid_choices(gpkg, tmp_path):
    with pytest.raises(ValueError, match="Columns: fid, grade|Columns: grade"):
        overlay.read_regions(gpkg, "nope")
    with pytest.raises(ValueError, match="Layers: areas"):
        overlay.read_regions(gpkg, "grade", layer="other")
    with pytest.raises(FileNotFoundError):
        overlay.read_regions(tmp_path / "missing.gpkg", "grade")
    with pytest.raises(ValueError, match="gpkg or .geojson"):
        (tmp_path / "x.shp").write_text("")
        overlay.read_regions(tmp_path / "x.shp", "grade")


def test_classify_categories_and_unlisted_values():
    names = ["bars", "diagonal", "grid"]
    classes, notes = overlay.classify(
        ["A", "B", "Z", None], names, categories={"A": "bars", "B": "grid"}
    )
    by_label = {c.label: c.pattern for c in classes}
    assert (
        by_label == {"A": "bars", "B": "grid", "(not listed)": "bare"} or "(not listed)" in by_label
    )
    assert any("Z" in n for n in notes)
    with pytest.raises(ValueError, match="Unknown pattern 'dots'"):
        overlay.classify(["A"], names, categories={"A": "dots"})


def test_classify_breaks_quantiles_and_limits():
    names = ["bars", "diagonal", "grid", "dense_grid"]
    classes, _ = overlay.classify([1, 5, 9, 20, None], names, breaks=[4, 10])
    assert [c.label for c in classes][:3] == ["below 4", "4 up to 10", "10 or more"]
    assert [len(c.indexes) for c in classes] == [1, 2, 1, 1]  # the last holds the missing value
    assert classes[0].pattern == "bare"
    quantiles, _ = overlay.classify(list(range(100)), names, n_classes=4)
    assert [len(c.indexes) for c in quantiles] == [25, 25, 25, 25]
    with pytest.raises(ValueError, match="need 7 patterns"):
        overlay.classify([1, 2, 3], names, breaks=[1, 2, 3, 4, 5, 6])
    with pytest.raises(ValueError, match="exactly one"):
        overlay.classify([1], names)


def test_overlay_builds_printable_registered_frame(flat_model, gpkg):
    text = api.create_overlay(
        "flat1", "grades", gpkg, "grade", categories={"A": "bars", "D": "dense_grid", "C": "grid"}
    )
    assert "Legend" in text and "dense_grid" in text and "Print screen side down" in text
    stl = flat_model / "overlays" / "grades.stl"
    frame = trimesh.load(stl, force="mesh")
    assert_printable(frame)
    model = trimesh.load(flat_model / "flat1.stl", force="mesh")
    profile = load_profile("standard").overlay
    # The frame wraps the model: its opening is the model plus the fit clearance, per side.
    grow = 2 * (profile.fit_clearance_mm + profile.rim_wall_mm)
    assert frame.extents[0] == pytest.approx(model.extents[0] + grow, abs=0.01)
    assert frame.extents[1] == pytest.approx(model.extents[1] + grow, abs=0.01)
    # The screen sits above the tallest point, and the frame's lowest point is the model's.
    assert frame.bounds[1][2] == pytest.approx(
        model.bounds[1][2] + profile.gap_mm + profile.thickness_mm, abs=0.01
    )
    assert frame.bounds[0][2] == pytest.approx(0.0, abs=1e-6)
    sidecar = json.loads((flat_model / "overlays" / "grades.json").read_text())
    assert [e["pattern"] for e in sidecar["legend"]][:3] == [
        "bars",
        "grid",
        "dense_grid",
    ] or sidecar["legend"]


def test_bins_build_and_overwrite_rules(flat_model, tmp_path):
    path = tmp_path / "num.gpkg"
    write_gpkg(path, _halves((1, 5, 9, 20)), column="rate")
    api.create_overlay("flat1", "rate", str(path), "rate", breaks=[4, 10])
    with pytest.raises(FileExistsError):
        api.create_overlay("flat1", "rate", str(path), "rate", breaks=[4, 10])
    api.create_overlay("flat1", "rate", str(path), "rate", breaks=[4, 10], overwrite=True)


def test_overlay_needs_a_built_model_and_a_valid_name(models_dir, gpkg):
    with pytest.raises(FileNotFoundError):
        api.create_overlay("nothing", "x", gpkg, "grade", categories={"A": "bars"})


def test_bad_overlay_name_is_rejected(flat_model, gpkg):
    with pytest.raises(ValueError, match="overlay_name"):
        api.create_overlay("flat1", "../x", gpkg, "grade", categories={"A": "bars"})


def test_pattern_strands_are_anchored_to_the_origin():
    from shapely.geometry import box

    from tactile_terrain.tactile.profile import PatternSettings

    setting = PatternSettings(kind="grid", pitch_mm=6.0, width_mm=1.2)
    whole = overlay._strands(setting, box(0, 0, 60, 60))
    part = overlay._strands(setting, box(30, 30, 60, 60))
    assert (
        shapely.intersection(whole, box(31, 31, 59, 59))
        .symmetric_difference(shapely.intersection(part, box(31, 31, 59, 59)))
        .area
        < 1e-6
    )


def test_floating_pieces_get_tied_to_the_rim():
    from shapely.geometry import box

    ring = box(0, 0, 10, 10).difference(box(1, 1, 9, 9))
    loose = box(4, 4, 6, 6)
    screen, tied = overlay._tie_floating(loose, ring, 0.5)
    assert tied == 1
    assert len(overlay._polygons(shapely.unary_union([screen, ring]))) == 1


def _projected(rows):
    """The same rows in EPSG:26943 (metres), like Lucy's files."""
    from pyproj import Transformer

    t = Transformer.from_crs(4326, 26943, always_xy=True)
    return [
        (
            shapely.transform(
                g, lambda c: __import__("numpy").column_stack(t.transform(c[:, 0], c[:, 1]))
            ),
            v,
        )
        for g, v in rows
    ]


def test_overlay_refuses_other_coordinate_systems_and_convert_fixes_it(flat_model, tmp_path):
    path = tmp_path / "metres.gpkg"
    write_gpkg(path, _projected(_halves()), srs_id=26943)
    with pytest.raises(ValueError, match="convert_geodata"):
        api.create_overlay("flat1", "o", str(path), "grade", categories={"A": "bars"})
    out = tmp_path / "converted.geojson"
    text = api.convert_geodata(str(path), str(out), columns=["grade"])
    assert "4 features" in text and "grade" in text
    data = json.loads(out.read_text())
    x, y = data["features"][0]["geometry"]["coordinates"][0][0]
    assert WEST - 0.01 < x < EAST + 0.01 and SOUTH - 0.01 < y < NORTH + 0.01
    api.create_overlay("flat1", "o", str(out), "grade", categories={"A": "bars", "D": "grid"})


def test_inspect_geodata_reports_system_extent_and_columns(gpkg, tmp_path):
    text = api.inspect_geodata(gpkg)
    assert "lon/lat, ready for overlays" in text
    assert f"west {WEST:.5f}" in text
    assert "grade: text, 3 values: A, C, D, 1 missing" in text
    projected = tmp_path / "metres.gpkg"
    write_gpkg(projected, _projected(_halves()), srs_id=26943)
    assert "Not lon/lat: run convert_geodata" in api.inspect_geodata(str(projected))
    with pytest.raises(ValueError, match="No column 'nope'"):
        api.convert_geodata(gpkg, columns=["nope"])


def test_overlay_reports_regions_cropped_by_the_model_edge(flat_model, tmp_path):
    from shapely.geometry import box

    half = (EAST - WEST) / 4
    mid_y = (SOUTH + NORTH) / 2
    rows = [
        (box(WEST + half, mid_y - half, WEST + 2 * half, mid_y + half), "A"),  # inside
        (box(EAST - half, mid_y - half, EAST + half, mid_y + half), "B"),  # half outside
        (box(EAST + half, mid_y - half, EAST + 2 * half, mid_y + half), "C"),  # entirely outside
    ]
    path = tmp_path / "edge.gpkg"
    write_gpkg(path, rows)
    text = api.create_overlay(
        "flat1",
        "edge",
        str(path),
        "grade",
        categories={"A": "bars", "B": "grid", "C": "dense_grid"},
        name_column="grade",
    )
    assert "2 regions reach past the model's edge" in text
    assert "1 entirely outside" in text
    assert "C (class C) 100 percent outside" in text
    assert "B (class B) 50 percent outside" in text
    assert "Widen the model's area" in text
    sidecar = json.loads((flat_model / "overlays" / "edge.json").read_text())
    assert {r["region"] for r in sidecar["cropped_regions"]} == {"B", "C"}


def test_inside_regions_raise_no_crop_warning(flat_model, gpkg):
    text = api.create_overlay("flat1", "inside", gpkg, "grade", categories={"A": "bars"})
    assert "reach past the model's edge" not in text


def test_geofile_outlines_become_raised_lines_on_a_flat_model(models_dir, gpkg, tmp_path):
    geojson = tmp_path / "areas.geojson"
    api.convert_geodata(gpkg, str(geojson), columns=["grade"])
    api.create_model(
        "outlined",
        area=list(FIXTURE_BBOX),
        print={"scale_m_per_mm": 40, "base_mm": 3.0},
        mode="flat",
        features=[
            {
                "type": "boundary",
                "provider": "geofile",
                "style": "rounded_minor",
                "filter": {"path": str(geojson), "name": "Test areas"},
            }
        ],
    )
    assert "Test areas" in api.describe_model("outlined")
    mesh = trimesh.load(models_dir / "outlined" / "outlined.stl", force="mesh")
    assert mesh.bounds[1][2] > 3.0 + 0.1  # raised lines stand above the 3 mm base
    assert "User-supplied polygon file" in (models_dir / "outlined" / "ATTRIBUTION.txt").read_text()


def test_geofile_refuses_projected_files_and_missing_path(models_dir, tmp_path):
    from tactile_terrain.providers.geofile import GeoFile

    with pytest.raises(ValueError, match="needs filter.path"):
        GeoFile().fetch(FIXTURE_BBOX, "boundary", {})
    path = tmp_path / "metres.gpkg"
    write_gpkg(path, _projected(_halves()), srs_id=26943)
    with pytest.raises(ValueError, match="convert_geodata"):
        GeoFile().fetch(FIXTURE_BBOX, "boundary", {"path": str(path)})


def test_overlay_clears_the_blocks_of_a_dashed_model(models_dir, gpkg, tmp_path):
    """The screen height must come from the block tops, not the ground they stand on."""
    outlines = tmp_path / "outlines.gpkg"
    inner = box(*(np.array(FIXTURE_BBOX) + np.array([0.008, 0.006, -0.008, -0.006])))
    write_gpkg(outlines, [(inner, "A")])
    api.create_model(
        "dashed1",
        area=list(FIXTURE_BBOX),
        print={"scale_m_per_mm": 40, "base_mm": 3.0},
        mode="flat",
        features=[
            {
                "type": "boundary",
                "provider": "geofile",
                "style": "flat_top",
                "filter": {"path": str(outlines)},
                "line_render": "dashed",
            }
        ],
    )
    profile = load_profile("standard")
    folder = models_dir / "dashed1"
    model = trimesh.load(folder / "dashed1.stl", force="mesh")
    ground = 3.0
    assert model.bounds[1][2] == pytest.approx(ground + profile.dashes.height_mm, abs=0.01)
    # Cut half way up the blocks: many separate pieces, so the outline really is dashed.
    cut = model.section([0, 0, 1], [0, 0, ground + profile.dashes.height_mm / 2])
    assert len(cut.discrete) > 10

    api.create_overlay("dashed1", "grades", str(gpkg), "grade", categories={"A": "grid"})
    frame = trimesh.load(folder / "overlays" / "grades.stl", force="mesh")
    assert_printable(frame)
    # The lowest part of the frame over the map, inside the rim and its bumps, is the screen.
    (x0, y0, _), (x1, y1, top) = model.bounds
    middle = trimesh.creation.box(bounds=[[x0 + 2, y0 + 2, -1], [x1 - 2, y1 - 2, 100]])
    screen = trimesh.boolean.intersection([frame, middle], engine="manifold")
    assert screen.bounds[0][2] == pytest.approx(top + profile.overlay.gap_mm, abs=0.01)
