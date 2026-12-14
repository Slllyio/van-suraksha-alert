"""Fire fields in the words eNetra app 5.0 reads (Monkhub's FIRE_API_V5.md, Dec 2026).

The engine's own fields stay as they are; these are added next to them so eNetra's backend can copy them
without re-deriving fire logic:
- burn_status: scar / faint / none / waiting / no_clear_image ("none" is never a false alarm: small, litter-only
  and under-canopy fires leave no scar a 20 m sensor can see).
- burnt_ha: the scar area, null when no scar (the app shows "Fire", never "0 ha").
- satellite: VIIRS or MODIS; pass: Day or Night (of the first point).
- evidence_zone: where a photo counts. The burnt outline (clipped to forest) plus 200 m once found; before that
  500 m from any fire point (1 km when the alert has only MODIS points). The same zone grades photos here
  (evidence.check_photo), so the app, eNetra's upload check and this engine agree.
"""
import json
import threading
from collections import OrderedDict

from shapely.geometry import MultiPoint, Point, mapping, shape
from shapely.ops import nearest_points

from . import config
from .geo import haversine_km

OUTLINE_M, VIIRS_M, MODIS_M = 200, 500, 1000
FOREST_CLASSES = (10, 20, 30)   # WorldCover tree, shrub, grassland; crop, built-up, bare and water are cut away


def burn_status(scar):
    if not scar:
        return "waiting"                     # not checked yet
    f = scar.get("scar_found")
    if f == "yes":
        return "scar"
    if f == "faint":
        return "faint"
    if f == "none_visible":
        return "none"
    return "no_clear_image" if scar.get("live_status") == "no_clear_image" else "waiting"


def burnt_ha(scar):
    if not scar or scar.get("scar_found") not in ("yes", "faint"):
        return None
    ha = scar.get("scar_ha")
    return round(ha, 2) if ha else None


def satellite(pts):
    inst = {(p["instrument"] or "").upper() for p in pts}
    if not inst:
        return None
    return "VIIRS" if "VIIRS" in inst else "MODIS"


def pass_of(pts):
    if not pts:
        return None
    first = min(pts, key=lambda p: p["acq_utc"])
    return {"D": "Day", "N": "Night"}.get((first["daynight"] or "").upper())


def fields(pts, scar):
    """The list fields of FIRE_API_V5.md section 2 that come from the engine (eNetra adds source_label itself)."""
    return {"burn_status": burn_status(scar), "burnt_ha": burnt_ha(scar), "satellite": satellite(pts), "pass": pass_of(pts)}


# ---- forest clip of the scar outline (BE-11) ----
_clip_cache, _clip_lock = OrderedDict(), threading.Lock()


def _forest_boxes(geom, wc):
    """Forest pixels (WorldCover 10 m) inside the outline's bounding box, as one geometry of row runs."""
    import numpy as np
    from shapely.geometry import box
    from shapely.ops import unary_union
    minx, miny, maxx, maxy = geom.bounds
    res = 1 / 12000
    cols = int((maxx - minx) / res) + 2
    rows = int((maxy - miny) / res) + 2
    if rows * cols > 4_000_000:          # over ~40 km2 of box: too big to read on a request; keep the outline
        return None
    boxes = []
    for i in range(rows):
        lat = maxy - (i + 0.5) * res
        lons = minx + (np.arange(cols) + 0.5) * res
        cls = wc.row_classes(lat, lons)
        if cls is None:
            return None
        ok = np.isin(cls, FOREST_CLASSES)
        if not ok.any():
            continue
        d = np.diff(np.concatenate(([0], ok.astype(np.int8), [0])))
        for s, e in zip(np.where(d == 1)[0], np.where(d == -1)[0]):
            boxes.append(box(lons[s] - res / 2, lat - res / 2, lons[e - 1] + res / 2, lat + res / 2))
    return unary_union(boxes) if boxes else None


_WC = None


def _worldcover():
    global _WC
    if _WC is None:
        from .landcover import WorldCover
        _WC = WorldCover()
    return _WC


def clip_to_forest(key, g, wc=None):
    """(outline clipped to forest, clipped?) The unclipped outline comes back when WorldCover cannot be read;
    None when no forest is left inside it."""
    with _clip_lock:
        if key in _clip_cache:
            return _clip_cache[key]
    try:
        if wc is None:
            wc = _worldcover()
        geom = shape(g)
        forest = _forest_boxes(geom, wc)
        if forest is None:
            res = (g, False)
        else:
            c = geom.intersection(forest).simplify(0.00005, preserve_topology=True)
            res = (mapping(c), True) if not c.is_empty and c.area > 0 else (None, True)
    except Exception:
        res = (g, False)
    with _clip_lock:
        _clip_cache[key] = res
        if len(_clip_cache) > 2000:
            _clip_cache.popitem(last=False)
    return res


def _polygonal(g):
    if not g:
        return None
    if g["type"] in ("Polygon", "MultiPolygon"):
        return g
    if g["type"] == "GeometryCollection":   # an intersection can leave lines and points next to the polygons
        polys = [x for x in shape(g).geoms if x.geom_type in ("Polygon", "MultiPolygon")]
        if polys:
            from shapely.ops import unary_union
            return mapping(unary_union(polys))
    return None


def evidence_zone(pts, scar, clip=True):
    """FIRE_API_V5.md section 3b. pts: the alert's satellite points (lat, lon, instrument)."""
    g = (scar or {}).get("geometry") if (scar or {}).get("scar_found") in ("yes", "faint") else None
    if g and clip and config.FOREST_CLIP:
        g, clipped = clip_to_forest((scar.get("event_id"), json.dumps(g)[:64]), g)
    else:
        clipped = False
    g = _polygonal(g)
    if g:
        return {"type": "outline", "radius_m": OUTLINE_M, "geo": g, "forest_clipped": clipped}
    if not pts:
        return None
    r = VIIRS_M if satellite(pts) == "VIIRS" else MODIS_M
    coords = [[p["lon"], p["lat"]] for p in pts]
    geo = {"type": "Point", "coordinates": coords[0]} if len(coords) == 1 else {"type": "MultiPoint", "coordinates": coords}
    return {"type": "points", "radius_m": r, "geo": geo}


def zone_distance_m(zone, lat, lon):
    """Metres from the zone's shape (0 inside an outline; a hole counts as outside). None without a position."""
    if not zone or lat is None or lon is None:
        return None
    p = Point(lon, lat)
    geom = shape(zone["geo"])
    if zone["type"] == "outline" and geom.contains(p):
        return 0.0
    q = nearest_points(geom, p)[0]
    return haversine_km(lat, lon, q.y, q.x) * 1000.0


def refusal_text(dist_m, zone):
    """The officer-facing line for a photo outside the zone (eNetra returns it as `message` with a 4xx)."""
    where = "the burnt area" if zone["type"] == "outline" else "the fire points"
    return f"Photo is {dist_m:,.0f} m from {where}; it must be within {zone['radius_m']} m."
