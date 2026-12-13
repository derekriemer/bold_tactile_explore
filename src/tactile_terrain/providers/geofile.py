"""Outlines from a polygon file you supply: neighbourhoods, police beats, census tracts.

Draws every polygon's edge as a line, with shared edges drawn once. The file must be lon/lat
(EPSG:4326); run convert_geodata on anything else (see geodata.py).
"""

from __future__ import annotations

from typing import Any, ClassVar

import shapely
from shapely.geometry import box

from tactile_terrain import geodata
from tactile_terrain.providers.base import BBox, LineFeature, SourceInfo
from tactile_terrain.registry import line_providers

DEFAULT_NAME = "Boundaries"


class GeoFile:
    """Polygon outlines from a file you supply"""

    filters: ClassVar[dict[str, str]] = {
        "boundary": (
            "path (required: a .gpkg or .geojson file in lon/lat), layer (only if the file has "
            "several), name (what to call the outlines, default Boundaries)"
        )
    }
    source = SourceInfo(
        name="User-supplied polygon file",
        licence="As supplied with the file",
        attribution="Boundary lines from a file supplied by the user; check its licence before sharing.",
    )

    def fetch(self, bbox: BBox, feature_type: str, filter: dict[str, Any]) -> list[LineFeature]:
        if feature_type != "boundary":
            raise ValueError(f"geofile only provides 'boundary' features, not '{feature_type}'")
        unknown = set(filter) - {"path", "layer", "name"}
        if unknown:
            raise ValueError(f"Unknown geofile filter: {', '.join(sorted(unknown))}")
        if "path" not in filter:
            raise ValueError("A boundary feature needs filter.path, the polygon file to outline")
        data = geodata.read_layer(filter["path"], filter.get("layer"))
        if not data.is_lonlat:
            raise ValueError(
                f"{data.source} is not in lon/lat (EPSG:4326). Run convert_geodata on it first."
            )
        edges = shapely.unary_union([g.boundary for g in data.geometries])  # shared edges once
        clipped = shapely.intersection(edges, box(*bbox))
        if clipped.is_empty:
            return []
        name = str(filter.get("name") or DEFAULT_NAME)
        return [LineFeature(geometry=clipped, name=name, kind="boundary")]


line_providers.register("geofile", GeoFile())
