"""Touch overlay: a window-screen frame that snaps over a built model.

Regions from a polygon file (GeoPackage or GeoJSON) are classed by one attribute column, and
each class gets a screen pattern (bars, diagonal strands, grid, dense grid, or bare). The result
is a separate STL: a rim that slides over the model's walls, and a thin open screen held above
the tallest terrain. A person feels the pattern under their fingers and the relief through the
openings. Print it screen side down so the strands need no support.

All widths, pitches and clearances come from the tactile profile's `overlay` section
(invariant 1). Nothing tactile is defined in this file.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import manifold3d as m3d
import numpy as np
import shapely
import trimesh
from shapely.geometry import LineString, Polygon, box
from shapely.geometry.polygon import orient

from tactile_terrain import geodata
from tactile_terrain.config import PrinterProfile
from tactile_terrain.geo import PrintTransform, lonlat_transformer, utm_crs_for
from tactile_terrain.mesh import stl_size_mb
from tactile_terrain.spec import Spec
from tactile_terrain.tactile.profile import OverlaySettings, PatternSettings, TactileProfile

BARE = "bare"
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")


# --- reading regions ------------------------------------------------------------------------


@dataclass
class Regions:
    geometries: list[Any]  # shapely geometries, lon/lat
    values: list[Any]
    names: list[str]  # how to refer to each region in messages
    source: str
    layer: str | None


def read_regions(
    source: str | Path, column: str, layer: str | None = None, name_column: str | None = None
) -> Regions:
    """Regions and one column's values. Overlays only take lon/lat (see geodata.py)."""
    data = geodata.read_layer(source, layer)
    values = data.column_values(column)
    named = data.column_values(name_column) if name_column else None
    names = [
        f"region {i + 1}" if named is None or named[i] is None else str(named[i])
        for i in range(len(values))
    ]
    if not data.is_lonlat:
        epsg = data.crs.to_epsg()
        raise ValueError(
            f"{data.source} is in {'EPSG:' + str(epsg) if epsg else data.crs.name}, not lon/lat "
            "(EPSG:4326). Run convert_geodata on it first, then use the converted file."
        )
    return Regions(data.geometries, values, names, data.source, data.layer)


# --- classing -------------------------------------------------------------------------------


@dataclass
class ClassInfo:
    label: str
    pattern: str
    indexes: list[int] = field(default_factory=list)  # which regions belong to the class


def _fmt(value: float) -> str:
    return f"{value:g}"


def classify(
    values: list[Any],
    pattern_names: list[str],
    categories: dict[str, str] | None = None,
    breaks: list[float] | None = None,
    n_classes: int | None = None,
    patterns: list[str] | None = None,
) -> tuple[list[ClassInfo], list[str]]:
    """Assign every region a class. Returns the classes and notes about values left bare."""
    given = [x is not None for x in (categories, breaks, n_classes)]
    if sum(given) != 1:
        raise ValueError("Give exactly one of categories, breaks or n_classes")
    valid = {BARE, *pattern_names}
    notes: list[str] = []

    if categories is not None:
        for value, pattern in categories.items():
            if pattern not in valid:
                raise ValueError(
                    f"Unknown pattern '{pattern}' for '{value}'. "
                    f"Valid patterns: {', '.join([BARE, *pattern_names])}"
                )
        order: list[str] = []
        by_label: dict[str, ClassInfo] = {}
        unmapped: set[str] = set()
        for i, value in enumerate(values):
            key = "(no value)" if value is None else str(value)
            if key in categories:
                label, pattern = key, categories[key]
            else:
                label, pattern = "(not listed)", BARE
                unmapped.add(key)
            if label not in by_label:
                by_label[label] = ClassInfo(label, pattern)
                order.append(label)
            by_label[label].indexes.append(i)
        if unmapped:
            notes.append(
                f"Values not listed in categories were left bare: {', '.join(sorted(unmapped))}."
            )
        used = len({c.pattern for c in by_label.values()} - {BARE})
        if used > len(pattern_names):
            raise ValueError(
                f"Too many patterns in use ({used}); the profile has {len(pattern_names)}"
            )
        return [by_label[k] for k in sorted(order, key=lambda k: (k.startswith("("), k))], notes

    numeric = np.array([np.nan if v is None else float(v) for v in values], dtype=float)
    finite = numeric[~np.isnan(numeric)]
    if finite.size == 0:
        raise ValueError("The column has no numbers to class")
    if breaks is None:
        if n_classes < 2:
            raise ValueError("n_classes must be at least 2")
        cuts = np.quantile(finite, np.linspace(0, 1, n_classes + 1)[1:-1])
        breaks = sorted({float(c) for c in cuts})
        if len(breaks) + 1 < n_classes:
            notes.append(
                f"Many values were identical, so only {len(breaks) + 1} classes could be made."
            )
    breaks = sorted(float(b) for b in breaks)
    count = len(breaks) + 1
    ladder = [BARE, *pattern_names] if patterns is None else patterns
    if patterns is not None:
        bad = [p for p in patterns if p not in valid]
        if bad:
            raise ValueError(
                f"Unknown pattern '{bad[0]}'. Valid: {', '.join([BARE, *pattern_names])}"
            )
    if len(ladder) < count:
        raise ValueError(
            f"{count} classes need {count} patterns but there are {len(ladder)} "
            f"({', '.join(ladder)}). Use fewer breaks."
        )
    if patterns is None and count > 1:  # spread the patterns from bare up to the densest
        picks = np.linspace(0, len(ladder) - 1, count).round().astype(int)
        ladder = [ladder[i] for i in picks]
    classes = []
    for k in range(count):
        if k == 0:
            label = f"below {_fmt(breaks[0])}"
        elif k == count - 1:
            label = f"{_fmt(breaks[-1])} or more"
        else:
            label = f"{_fmt(breaks[k - 1])} up to {_fmt(breaks[k])}"
        classes.append(ClassInfo(label, ladder[k]))
    missing = []
    for i, v in enumerate(numeric):
        if np.isnan(v):
            missing.append(i)
        else:
            classes[int(np.searchsorted(breaks, v, side="right"))].indexes.append(i)
    if missing:
        classes.append(ClassInfo("(no value)", BARE, missing))
    return classes, notes


# --- geometry -------------------------------------------------------------------------------


def _strands(setting: PatternSettings, area: Polygon):
    """Strands of a pattern across `area`, phased from the origin so neighbours line up."""
    minx, miny, maxx, maxy = area.bounds
    pitch, half = setting.pitch_mm, setting.width_mm / 2
    lines = []
    if setting.kind in ("bars", "grid"):
        for y in np.arange(math.floor(miny / pitch) * pitch, maxy + pitch, pitch):
            lines.append(LineString([(minx - pitch, y), (maxx + pitch, y)]))
    if setting.kind == "grid":
        for x in np.arange(math.floor(minx / pitch) * pitch, maxx + pitch, pitch):
            lines.append(LineString([(x, miny - pitch), (x, maxy + pitch)]))
    if setting.kind == "diagonal":
        step = pitch * math.sqrt(2)  # pitch is measured across the strands
        for c in np.arange(math.floor((minx - maxy) / step) * step, maxx - miny + step, step):
            lines.append(
                LineString([(minx - pitch, minx - pitch - c), (maxx + pitch, maxx + pitch - c)])
            )
    return shapely.unary_union([ln.buffer(half, cap_style="flat") for ln in lines])


def _polygons(geometry) -> list[Polygon]:
    if geometry.is_empty:
        return []
    if geometry.geom_type == "Polygon":
        return [geometry]
    return [
        g for g in getattr(geometry, "geoms", []) if g.geom_type == "Polygon" and not g.is_empty
    ]


def _drop_thin(screen, width_mm: float):
    """Remove every part of the screen narrower than `width_mm`.

    Clipping strands to region outlines leaves wedge tips where an outline crosses a strand at a
    shallow angle, and necks where two clipped pieces barely meet. Both print as joints far
    thinner than a strand and snap off. An opening (shrink, then grow back by the same amount)
    erases them and leaves whole strands as they were, apart from rounded ends. Pieces cut loose
    by it are tied back to the rim afterwards at full strand width.
    """
    r = width_mm / 2 - SNAP_MM
    return screen.buffer(-r).buffer(r)


def _tie_floating(screen, ring, tie_half_width: float):
    """Join any strand piece that does not reach the rim, so nothing prints unattached."""
    tied = 0
    for _ in range(len(_polygons(screen)) + 1):
        whole = shapely.unary_union([screen, ring])
        parts = _polygons(whole)
        if len(parts) <= 1:
            return screen, tied
        main = next(p for p in parts if p.intersects(ring))
        for part in parts:
            if part is main:
                continue
            link = shapely.shortest_line(part, main)
            screen = shapely.unary_union([screen, link.buffer(tie_half_width)])
            tied += 1
    return screen, tied


CLIP_REPORT = 0.005  # a region is reported as cropped when more than this share is outside
MAX_CLIPPED_SHOWN = 6
SNAP_MM = 0.01  # geometry is snapped to this grid before meshing; far below any printable detail
CLOSE_MM = 0.05  # gaps narrower than twice this are closed before meshing
MIN_PIECE_MM2 = 0.05  # slivers smaller than this are boolean debris, not strands


def _solid(geometry, height: float, z0: float) -> m3d.Manifold | None:
    """A prism of `geometry` from z0 up by `height`, built by manifold so it is always a solid."""
    # Closing a gap this small fuses pieces that only touch at a corner, which would otherwise
    # leave a pinched edge shared by four faces.
    closed = shapely.make_valid(geometry).buffer(CLOSE_MM).buffer(-CLOSE_MM)
    clean = shapely.set_precision(closed, SNAP_MM)
    contours = []
    for poly in _polygons(clean):
        if poly.area < MIN_PIECE_MM2:
            continue
        poly = orient(poly, 1.0)  # outer rings counter-clockwise, holes clockwise
        contours.append(np.asarray(poly.exterior.coords)[:-1])
        contours += [np.asarray(ring.coords)[:-1] for ring in poly.interiors]
    if not contours:
        return None
    prism = m3d.Manifold.extrude(m3d.CrossSection(contours, m3d.FillRule.Positive), height)
    return prism.translate((0.0, 0.0, z0))


def _union(solids: list[m3d.Manifold]) -> trimesh.Trimesh:
    merged = m3d.Manifold.batch_boolean([s for s in solids if s is not None], m3d.OpType.Add)
    mesh = merged.to_mesh()
    return trimesh.Trimesh(
        np.asarray(mesh.vert_properties)[:, :3], np.asarray(mesh.tri_verts), process=True
    )


# --- build ----------------------------------------------------------------------------------


@dataclass
class OverlayResult:
    path: Path
    summary: str
    legend: list[dict[str, Any]]


def _describe_pattern(name: str, setting: PatternSettings | None) -> str:
    if setting is None:
        return "only the background grid"
    what = {
        "bars": "horizontal bars",
        "diagonal": "diagonal strands",
        "grid": "a square grid",
    }[setting.kind]
    return f"{what} every {_fmt(setting.pitch_mm)} mm, {_fmt(setting.width_mm)} mm wide"


def _to_print_mm(geometry, transform: PrintTransform):
    """Lon/lat geometry to print millimetres, the same path line features take."""
    t = lonlat_transformer(transform.crs)

    def convert(coords: np.ndarray) -> np.ndarray:
        x, y = t.transform(coords[:, 0], coords[:, 1])
        px, py = transform.world_to_print(x, y)
        return np.column_stack([px, py])

    return shapely.transform(shapely.make_valid(geometry), convert)


def build_overlay(
    spec: Spec,
    model_dir: Path,
    printer: PrinterProfile,
    profile: TactileProfile,
    overlay_name: str,
    source: str,
    column: str,
    categories: dict[str, str] | None = None,
    breaks: list[float] | None = None,
    n_classes: int | None = None,
    patterns: list[str] | None = None,
    layer: str | None = None,
    overwrite: bool = False,
    name_column: str | None = None,
) -> OverlayResult:
    if spec.kind == "sampler":
        raise ValueError("A sampler plate cannot take an overlay")
    if not _NAME.fullmatch(overlay_name):
        raise ValueError("overlay_name may use only letters, digits, '-' and '_'")
    settings: OverlaySettings | None = profile.overlay
    if settings is None:
        raise ValueError(
            f"The tactile profile '{profile.name}' has no overlay section. "
            "Add an [overlay] table (copy it from the standard preset)."
        )
    out_dir = model_dir / "overlays"
    stl_path = out_dir / f"{overlay_name}.stl"
    if stl_path.exists() and not overwrite:
        raise FileExistsError(f"Overlay '{overlay_name}' already exists. Use overwrite.")
    model_stl = model_dir / f"{spec.name}.stl"
    if not model_stl.exists():
        raise FileNotFoundError(f"Model '{spec.name}' has no STL yet. Build it first.")

    regions = read_regions(source, column, layer, name_column)
    classes, notes = classify(
        regions.values, list(settings.patterns), categories, breaks, n_classes, patterns
    )

    # The overlay is registered to the model's real mesh: same origin, same extent.
    model = trimesh.load(model_stl, force="mesh")
    (minx, miny, _), (maxx, maxy, max_z) = model.bounds
    footprint = box(minx, miny, maxx, maxy)
    bbox = tuple(float(v) for v in spec.area.bbox)
    crs = utm_crs_for(bbox) if spec.area.crs == "auto" else spec.area.crs
    transform = PrintTransform.build(
        bbox,
        scale_m_per_mm=spec.print.scale_m_per_mm,
        long_side_mm=spec.print.long_side_mm,
        crs=crs,
    )

    clearance, wall = settings.fit_clearance_mm, settings.rim_wall_mm
    opening = footprint.buffer(clearance, join_style="mitre")
    outer = opening.buffer(wall, join_style="mitre")
    ox0, _, _, oy1 = outer.bounds
    cut = settings.corner_chamfer_mm
    outer = outer.difference(
        Polygon([(ox0 - 1, oy1 + 1), (ox0 + cut + 1, oy1 + 1), (ox0 - 1, oy1 - cut - 1)])
    )
    ring = outer.difference(opening)

    support_setting = PatternSettings(
        kind="grid", pitch_mm=settings.support_pitch_mm, width_mm=settings.strand_width_mm
    )
    reach = opening.buffer(wall / 2, join_style="mitre")  # strands overlap the rim to fuse
    screen = _strands(support_setting, reach).intersection(reach)

    legend: list[dict[str, Any]] = []
    clipped: list[tuple[float, str, str]] = []  # share outside, region name, class label
    area_all = area_out = 0.0
    total_area = footprint.area
    covered = 0.0
    for cls in classes:
        geoms = [_to_print_mm(regions.geometries[i], transform) for i in cls.indexes]
        for i, g in zip(cls.indexes, geoms, strict=True):
            area_all += g.area
            outside = g.area - g.intersection(footprint).area
            area_out += outside
            if g.area > 0 and outside / g.area > CLIP_REPORT:
                clipped.append((outside / g.area, regions.names[i], cls.label))
        region = shapely.unary_union(geoms).intersection(footprint)
        covered += region.area
        setting = None if cls.pattern == BARE else settings.patterns[cls.pattern]
        if setting is not None and not region.is_empty:
            screen = shapely.unary_union([screen, _strands(setting, region).intersection(region)])
        legend.append(
            {
                "label": cls.label,
                "pattern": cls.pattern,
                "feel": _describe_pattern(cls.pattern, setting),
                "regions": len(cls.indexes),
                "area_percent": round(100 * region.area / total_area, 1),
            }
        )
    narrowest = min(
        profile.min_line_width_mm,
        settings.strand_width_mm,
        *(settings.patterns[c.pattern].width_mm for c in classes if c.pattern != BARE),
    )
    screen = _drop_thin(screen, narrowest)
    screen, tied = _tie_floating(screen, ring, settings.strand_width_mm / 2)

    plane_z = float(max_z) + settings.gap_mm
    parts = [_solid(ring, plane_z + settings.thickness_mm, 0.0)]
    parts.append(_solid(screen, settings.thickness_mm, plane_z))
    half = settings.bump_length_mm / 2
    cx, cy = (minx + maxx) / 2, (miny + maxy) / 2
    overlap = wall / 2
    bumps = [
        box(cx - half, miny - clearance - overlap, cx + half, miny + settings.bump_mm),
        box(cx - half, maxy - settings.bump_mm, cx + half, maxy + clearance + overlap),
        box(minx - clearance - overlap, cy - half, minx + settings.bump_mm, cy + half),
        box(maxx - settings.bump_mm, cy - half, maxx + clearance + overlap, cy + half),
    ]
    for bump in bumps:
        parts.append(_solid(bump, settings.bump_height_mm, 0.0))
    mesh = _union(parts)

    out_dir.mkdir(parents=True, exist_ok=True)
    mesh.export(stl_path)

    # Warnings in plain words.
    warnings = list(notes)
    uncovered = round(100 * (1 - min(covered, total_area) / total_area))
    if covered < 0.05 * total_area:
        warnings.append(
            f"The regions cover only {100 - uncovered} percent of the model. "
            "Check that the file and the model are the same place."
        )
    if clipped:
        clipped.sort(reverse=True)
        entirely = sum(1 for share, _, _ in clipped if share > 1 - CLIP_REPORT)
        worst = "; ".join(
            f"{name} (class {label}) {round(100 * share)} percent outside"
            for share, name, label in clipped[:MAX_CLIPPED_SHOWN]
        )
        more = len(clipped) - MAX_CLIPPED_SHOWN
        warnings.append(
            f"{len(clipped)} regions reach past the model's edge and were cropped "
            f"({entirely} entirely outside); {round(100 * area_out / area_all)} percent of all "
            f"region area is outside. Most affected: {worst}"
            + (f"; and {more} more." if more > 0 else ".")
            + " Widen the model's area to include them, or accept the crop."
        )
    if tied:
        warnings.append(f"{tied} strand pieces were joined to the rim so none print loose.")
    for name in {c.pattern for c in classes} - {BARE}:
        s = settings.patterns[name]
        if s.width_mm < profile.min_line_width_mm:
            warnings.append(f"Pattern {name} strands are narrower than the profile's line width.")
        if s.pitch_mm - s.width_mm < profile.min_parallel_spacing_mm:
            warnings.append(
                f"Pattern {name} gaps are narrower than the profile's parallel spacing."
            )
    width, depth, height = mesh.extents
    margin = 2 * printer.bed_margin_mm
    bed = printer.bed_mm
    if width > bed[0] - margin or depth > bed[1] - margin:
        warnings.append(
            f"The overlay is {width:.0f} by {depth:.0f} mm and does not fit the {bed[0]:.0f} by "
            f"{bed[1]:.0f} mm bed with its margin."
        )
    if len(bed) > 2 and height > bed[2]:
        warnings.append(
            f"The overlay is {height:.0f} mm tall and the printer takes {bed[2]:.0f} mm."
        )
    if not mesh.is_watertight:
        warnings.append("The overlay mesh is not watertight; check it in the slicer.")

    sidecar = {
        "overlay": overlay_name,
        "model": spec.name,
        "source": regions.source,
        "layer": regions.layer,
        "column": column,
        "profile": profile.name,
        "legend": legend,
        "outer_mm": [round(width, 1), round(depth, 1), round(float(height), 1)],
        "screen_height_mm": round(plane_z, 1),
        "warnings": warnings,
        "cropped_regions": [
            {"region": n, "class": c, "percent_outside": round(100 * s, 1)} for s, n, c in clipped
        ],
    }
    (out_dir / f"{overlay_name}.json").write_text(json.dumps(sidecar, indent=2) + "\n", "utf-8")

    lines = [
        f"Overlay '{overlay_name}' built for model '{spec.name}'.",
        f"File: {stl_path} ({stl_size_mb(mesh):.1f} MB)",
        f"Source: {regions.source}"
        + (f", layer {regions.layer}" if regions.layer else "")
        + f", column {column}, {len(regions.geometries)} regions.",
        "",
        "Legend (what the screen feels like, and what it means):",
    ]
    for entry in legend:
        lines.append(
            f"- {entry['label']}: {entry['pattern']} ({entry['feel']}). {entry['regions']} "
            f"{'region' if entry['regions'] == 1 else 'regions'}, "
            f"{entry['area_percent']} percent of the map."
        )
    lines += [
        f"- Outside every region: bare, {uncovered} percent of the map.",
        "",
        (
            f"Background grid everywhere: strands every {_fmt(settings.support_pitch_mm)} mm. "
            "It holds the screen together and is not part of the data."
        ),
        (
            f"Frame: {width:.1f} by {depth:.1f} mm, {height:.1f} mm tall. The screen sits "
            f"{settings.gap_mm:g} mm above the tallest point of the model. The north-west "
            "corner is cut at an angle so the frame only fits one way. Four small bumps grip "
            "the model's walls. Print screen side down."
        ),
    ]
    if warnings:
        lines += ["", "Warnings:"] + [f"- {w}" for w in warnings]
    return OverlayResult(stl_path, "\n".join(lines), legend)
