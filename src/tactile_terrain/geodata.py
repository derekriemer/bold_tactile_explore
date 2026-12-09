"""Reading, inspecting and converting polygon data, so mapping code only sees lon/lat.

Overlays (and later other mapping tools) work in one coordinate system, EPSG:4326 lon/lat, the
same one areas use. Anything else is converted here first, by the `convert_geodata` tool, so the
mapping code never reprojects. Reads GeoPackage (.gpkg) and GeoJSON (.geojson, .json).
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import shapely
from pyproj import CRS, Transformer
from shapely.geometry import mapping
from shapely.geometry import shape as geojson_shape

LONLAT = 4326
_ENVELOPE_BYTES = {0: 0, 1: 32, 2: 48, 3: 48, 4: 64}
MAX_SHOWN_COLUMNS = 60
MAX_SHOWN_VALUES = 8


@dataclass
class Layer:
    geometries: list[Any]  # shapely geometries in `crs`
    rows: list[dict[str, Any]]  # attributes, one dict per geometry
    columns: list[str]
    crs: CRS
    source: str
    layer: str | None
    layers: list[str] = field(default_factory=list)

    @property
    def is_lonlat(self) -> bool:
        return self.crs.to_epsg() == LONLAT

    def column_values(self, column: str) -> list[Any]:
        if column not in self.columns:
            raise ValueError(f"No column '{column}'. Columns: {', '.join(self.columns)}")
        return [row.get(column) for row in self.rows]


def _gpkg_geometry(blob: bytes | None):
    """Decode a GeoPackage geometry blob: an 8 byte header, an envelope, then plain WKB."""
    if blob is None:
        return None
    blob = bytes(blob)
    if blob[:2] != b"GP":
        raise ValueError("A geometry in the file is not a GeoPackage geometry")
    flags = blob[3]
    if (flags >> 4) & 1:  # the empty-geometry flag
        return None
    envelope = _ENVELOPE_BYTES.get((flags >> 1) & 7)
    if envelope is None:
        raise ValueError("A GeoPackage geometry has an invalid envelope flag")
    return shapely.from_wkb(blob[8 + envelope :])


def _read_gpkg(path: Path, layer: str | None) -> Layer:
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        tables = [
            r[0]
            for r in con.execute("SELECT table_name FROM gpkg_contents WHERE data_type='features'")
        ]
        if layer is None:
            if len(tables) != 1:
                raise ValueError(
                    f"The file has {len(tables)} layers ({', '.join(tables)}). Give layer."
                )
            layer = tables[0]
        elif layer not in tables:
            raise ValueError(f"No layer '{layer}'. Layers: {', '.join(tables)}")
        geom_col, srs_id = con.execute(
            "SELECT column_name, srs_id FROM gpkg_geometry_columns WHERE table_name=?", (layer,)
        ).fetchone()
        every = [r[1] for r in con.execute(f'PRAGMA table_info("{layer}")')]
        columns = [c for c in every if c != geom_col]
        org, org_id, definition = con.execute(
            "SELECT organization, organization_coordsys_id, definition "
            "FROM gpkg_spatial_ref_sys WHERE srs_id=?",
            (srs_id,),
        ).fetchone()
        crs = CRS.from_epsg(org_id) if str(org).upper() == "EPSG" else CRS.from_wkt(definition)
        geoms, rows = [], []
        for record in con.execute(f'SELECT * FROM "{layer}"'):
            row = dict(zip(every, record, strict=True))
            geom = _gpkg_geometry(row.pop(geom_col))
            if geom is not None and not geom.is_empty:
                geoms.append(geom)
                rows.append(row)
    finally:
        con.close()
    return Layer(geoms, rows, columns, crs, path.name, layer, tables)


def _read_geojson(path: Path) -> Layer:
    data = json.loads(path.read_text(encoding="utf-8"))
    features = data["features"] if data.get("type") == "FeatureCollection" else [data]
    features = [f for f in features if f.get("geometry")]
    geoms = [geojson_shape(f["geometry"]) for f in features]
    rows = [dict(f.get("properties") or {}) for f in features]
    columns = list(rows[0]) if rows else []
    return Layer(geoms, rows, columns, CRS.from_epsg(LONLAT), path.name, None)


def read_layer(source: str | Path, layer: str | None = None) -> Layer:
    path = Path(source).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"No file at {path}")
    suffix = path.suffix.lower()
    if suffix == ".gpkg":
        result = _read_gpkg(path, layer)
    elif suffix in (".geojson", ".json"):
        result = _read_geojson(path)
    else:
        raise ValueError("The source must be a .gpkg or .geojson file")
    if not result.geometries:
        raise ValueError("The file has no polygons")
    return result


def _apply(transformer: Transformer, coords: np.ndarray) -> np.ndarray:
    x, y = transformer.transform(coords[:, 0], coords[:, 1])
    return np.column_stack([x, y])


def _lonlat_bounds(layer: Layer) -> tuple[float, float, float, float]:
    x0, y0, x1, y1 = (float(v) for v in shapely.total_bounds(layer.geometries))
    if layer.is_lonlat:
        return x0, y0, x1, y1
    t = Transformer.from_crs(layer.crs, LONLAT, always_xy=True)
    west, south = t.transform(x0, y0)
    east, north = t.transform(x1, y1)
    return west, south, east, north


def _describe_column(name: str, values: list[Any]) -> str:
    present = [v for v in values if v is not None]
    missing = len(values) - len(present)
    tail = f", {missing} missing" if missing else ""
    if not present:
        return f"  {name}: empty"
    if all(isinstance(v, int | float) and not isinstance(v, bool) for v in present):
        return f"  {name}: numbers, {min(present):g} to {max(present):g}{tail}"
    distinct = sorted({str(v) for v in present})
    if len(distinct) <= MAX_SHOWN_VALUES:
        return f"  {name}: text, {len(distinct)} values: {', '.join(distinct)}{tail}"
    sample = ", ".join(distinct[:MAX_SHOWN_VALUES])
    return f"  {name}: text, {len(distinct)} distinct values, for example {sample}{tail}"


def inspect_geodata(source: str, layer: str | None = None) -> str:
    """Plain-text summary: layers, coordinate system, extent in lon/lat, and every column."""
    data = read_layer(source, layer)
    west, south, east, north = _lonlat_bounds(data)
    epsg = data.crs.to_epsg()
    system = f"EPSG:{epsg}" if epsg else data.crs.name
    verdict = (
        " (lon/lat, ready for overlays)."
        if data.is_lonlat
        else ". Not lon/lat: run convert_geodata before create_overlay."
    )
    lines = [
        f"File: {data.source}",
        f"Layers: {', '.join(data.layers) if data.layers else '(GeoJSON has one)'}"
        + (f". Showing: {data.layer}." if data.layer else ""),
        (
            f"Features: {len(data.geometries)}. Geometry: "
            f"{', '.join(sorted({g.geom_type for g in data.geometries}))}."
        ),
        f"Coordinate system: {system}{verdict}",
        f"Extent (lon/lat): west {west:.5f}, south {south:.5f}, east {east:.5f}, north {north:.5f}.",
        "Columns:",
    ]
    for name in data.columns[:MAX_SHOWN_COLUMNS]:
        lines.append(_describe_column(name, data.column_values(name)))
    if len(data.columns) > MAX_SHOWN_COLUMNS:
        lines.append(f"  ...and {len(data.columns) - MAX_SHOWN_COLUMNS} more columns.")
    return "\n".join(lines)


def convert_geodata(
    source: str,
    output: str | None = None,
    columns: list[str] | None = None,
    layer: str | None = None,
) -> str:
    """Write a GeoJSON copy in lon/lat (EPSG:4326), optionally with only some columns."""
    data = read_layer(source, layer)
    keep = data.columns if columns is None else columns
    for name in keep:
        if name not in data.columns:
            raise ValueError(f"No column '{name}'. Columns: {', '.join(data.columns)}")
    geoms = data.geometries
    if not data.is_lonlat:
        t = Transformer.from_crs(data.crs, LONLAT, always_xy=True)
        geoms = [shapely.transform(g, lambda c, t=t: _apply(t, c)) for g in geoms]
    features = [
        {"type": "Feature", "properties": {k: row.get(k) for k in keep}, "geometry": mapping(g)}
        for g, row in zip(geoms, data.rows, strict=True)
    ]
    src = Path(source).expanduser()
    path = Path(output).expanduser() if output else src.with_name(src.stem + "-lonlat.geojson")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"type": "FeatureCollection", "features": features}), "utf-8")
    return (
        f"Wrote {path} with {len(features)} features in lon/lat (EPSG:4326), "
        f"columns: {', '.join(keep) or '(none)'}."
    )
