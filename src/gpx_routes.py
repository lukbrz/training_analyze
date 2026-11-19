"""Custom TrainingPeaks Virtual routes from GPX files.

TPV rides a custom route (one built from a GPX file, e.g. in TrainingPeaks) on the file's
real-world coordinates, but its FIT files never name the route — only the title Garmin
Connect gives the ride does, and imported recordings have none. A GPX of the route fills
that in: it becomes a catalogue entry like TPV's own routes (name, loop distance — so loops
are counted at the exact distance), and a ride whose GPS follows its track can be named
after it. Pure functions; tpv_import applies them to the stored activities."""

import math
import xml.etree.ElementTree as ET
from pathlib import Path

LatLon = tuple[float, float]

# A route whose ends are this close is a loop (its lap is the whole track).
LOOP_CLOSE_M = 60.0
# A ride follows a route when this share of its GPS points lies within MATCH_RADIUS_M of the
# route's track (a lead-in or way back can lie off it)...
MATCH_RADIUS_M = 30.0
MIN_RIDE_SHARE = 0.9
# ...and its points come near this share of the route's (it rode the whole thing).
MIN_ROUTE_COVERAGE = 0.9
STEP_M = 10.0  # the track is filled in to a point every this many metres
STORED_POINTS = 2000  # at most this many points kept per route
EARTH_RADIUS_M = 6_371_000.0


class GpxError(ValueError):
    """A file that isn't a GPX route or track."""


def parse(data: bytes, file_name: str = "") -> tuple[str, list[LatLon]]:
    """(name, points) of a GPX file's track (or route) — its own name, else the file's."""
    try:
        root = ET.fromstring(data)
    except ET.ParseError as e:
        raise GpxError(f"{file_name or 'GPX file'}: not valid GPX ({e})") from None
    points: list[LatLon] = []
    for element in root.iter():
        if _local(element.tag) in ("trkpt", "rtept"):
            try:
                points.append((float(element.attrib["lat"]), float(element.attrib["lon"])))
            except (KeyError, ValueError):
                continue
    if len(points) < 2:
        raise GpxError(f"{file_name or 'GPX file'}: no track or route points")
    name = next((
        (child.text or "").strip()
        for parent in root.iter() if _local(parent.tag) in ("metadata", "trk", "rte")
        for child in parent if _local(child.tag) == "name" and (child.text or "").strip()
    ), "") or Path(file_name).stem or "Custom route"
    return name, points


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def distance_m(a: LatLon, b: LatLon) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (*a, *b))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 2 * EARTH_RADIUS_M * math.asin(math.sqrt(h))


def catalogue_entry(name: str, points: list[LatLon], file_name: str = "") -> dict:
    """The route as a TPV catalogue entry (tpv.parse_catalogue's fields) plus its track."""
    length = sum(distance_m(a, b) for a, b in zip(points, points[1:]))
    loop = distance_m(points[0], points[-1]) <= LOOP_CLOSE_M
    step = max(1, math.ceil(len(points) / STORED_POINTS))
    kept = points[::step] if points[::step][-1] == points[-1] else [*points[::step], points[-1]]
    return {
        "id": f"gpx:{name}", "name": name, "description": f"Custom route from {file_name or 'a GPX file'}",
        "point_to_point": not loop, "leadin_m": 0.0, "leadin_ascent_m": 0.0,
        "lap_m": length, "lap_ascent_m": 0.0, "custom": True, "file": file_name,
        "points": [[round(lat, 6), round(lon, 6)] for lat, lon in kept],
    }


def follows(track: list[LatLon], route_points: list[LatLon]) -> bool:
    """Whether a ride's GPS track rode the route: nearly all of it on the route's track,
    and nearly all of the route covered."""
    if len(track) < 2 or len(route_points) < 2:
        return False
    origin = route_points[0]
    route = _densified([_project(p, origin) for p in route_points])
    ride = _densified([_project(p, origin) for p in track])
    route_grid, ride_grid = _Grid(route), _Grid(ride)
    ride_sample = ride[:: max(1, len(ride) // 2000)]
    route_sample = route[:: max(1, len(route) // 1000)]
    on_route = sum(route_grid.near(p) for p in ride_sample) / len(ride_sample)
    if on_route < MIN_RIDE_SHARE:
        return False
    return sum(ride_grid.near(p) for p in route_sample) / len(route_sample) >= MIN_ROUTE_COVERAGE


def _project(point: LatLon, origin: LatLon) -> tuple[float, float]:
    """Metres east and north of `origin` (flat-earth: fine over a route's extent)."""
    lat0 = math.radians(origin[0])
    return (
        math.radians(point[1] - origin[1]) * EARTH_RADIUS_M * math.cos(lat0),
        math.radians(point[0] - origin[0]) * EARTH_RADIUS_M,
    )


def _densified(points: list[tuple[float, float]]) -> list[tuple[float, float]]:
    out = [points[0]]
    for (x1, y1), (x2, y2) in zip(points, points[1:]):
        steps = max(1, math.ceil(math.hypot(x2 - x1, y2 - y1) / STEP_M))
        out += [(x1 + (x2 - x1) * k / steps, y1 + (y2 - y1) * k / steps) for k in range(1, steps + 1)]
    return out


class _Grid:
    """Points bucketed by MATCH_RADIUS_M cells, for 'is any point within the radius'."""

    def __init__(self, points: list[tuple[float, float]]) -> None:
        self.cells: dict[tuple[int, int], list[tuple[float, float]]] = {}
        for p in points:
            self.cells.setdefault(self._cell(p), []).append(p)

    @staticmethod
    def _cell(p: tuple[float, float]) -> tuple[int, int]:
        return int(math.floor(p[0] / MATCH_RADIUS_M)), int(math.floor(p[1] / MATCH_RADIUS_M))

    def near(self, p: tuple[float, float]) -> bool:
        cx, cy = self._cell(p)
        return any(
            math.hypot(q[0] - p[0], q[1] - p[1]) <= MATCH_RADIUS_M
            for dx in (-1, 0, 1) for dy in (-1, 0, 1)
            for q in self.cells.get((cx + dx, cy + dy), ())
        )
