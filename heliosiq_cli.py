#!/usr/bin/env python3
"""
HeliosIQ – Solar PPA Lead Finder (CLI)
======================================

One-file Python CLI to find, score, and export leads around an address.
- Finds commercial / industrial / school / multifamily buildings from OpenStreetMap (Overpass).
- Filters by area (default 10,000–100,000 ft²) and roof (flat / low-slope when tagged).
- Scores candidates with weights emphasizing roofs near end-of-life (reroof + solar strategy).
- Optionally enriches Year Built and Owner from:
  • NJGIN ArcGIS parcels (NJ only) via env NJGIN_FEATURE_URL
  • Regrid (env REGRID_TOKEN)
  • Estated (env ESTATED_API_KEY)
- Exports to Excel with a clean schema.

Dependencies
------------
python -m pip install requests pandas openpyxl shapely pyproj tqdm

Environment (recommended)
-------------------------
USER_AGENT            # e.g. "heliosiq-cli/1.0 (contact: you@example.com)"
NJGIN_FEATURE_URL    # ArcGIS FeatureServer layer URL supporting /query (NJ parcels)
REGRID_TOKEN         # (optional) Regrid API token for owner/year built
ESTATED_API_KEY      # (optional) Estated API key for owner/year built

Usage
-----
python heliosiq_cli.py --address "50 Douglas Street, Weymouth, MA 02190" --radius 15 \
  --owner-top 50 --njgin-top 50 --outfile leads.xlsx

Notes
-----
• Be polite to public APIs (Nominatim/Overpass): the script uses a custom User-Agent and modest batching.
• For large jobs, consider running with smaller radius (15–25 mi) and limiting enrichment tops.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import csv
import json
import math
import os
import sys
import time
from dataclasses import dataclass, asdict
from typing import Any, Dict, Iterable, List, Optional, Tuple

import pandas as pd
import requests
from shapely.geometry import Polygon
from pyproj import Geod
from tqdm import tqdm

# --- Constants & Config ---
GEOD = Geod(ellps="WGS84")
DEFAULT_USER_AGENT = os.getenv("USER_AGENT", "heliosiq-cli/1.0 (contact: you@example.com)")
OVERPASS_URL = "https://overpass-api.de/api/interpreter"
NOMINATIM_SEARCH = "https://nominatim.openstreetmap.org/search"
NOMINATIM_REVERSE = "https://nominatim.openstreetmap.org/reverse"

# Scoring weights (sum to 1.0)
WEIGHTS = {
    "area": 0.30,
    "type": 0.20,
    "roof": 0.15,
    "context": 0.05,  # lightweight placeholder
    "age": 0.30,
}

# Lifespan assumptions for age scoring (years)
LIFESPAN_DEFAULT = 25   # flat/unknown
LIFESPAN_METAL = 35
LIFESPAN_SHINGLE = 20

# --- Data Model ---
@dataclass
class Lead:
    name: str
    category: str
    area_sqft: int
    roof_tag: str
    score: int
    capacity_kw_mid: int
    capacity_kw_min: int
    capacity_kw_max: int
    year_built: Optional[int]
    owner_name: str
    owner_contact: str
    address: str
    county: Optional[str]
    lat: float
    lon: float
    osm_url: str
    assessor: str

    # internal/aux fields not exported
    _wikidata: Optional[str] = None
    _geom: Optional[List[Dict[str, float]]] = None


# --- HTTP helpers ---
SESSION = requests.Session()
SESSION.headers.update({"User-Agent": DEFAULT_USER_AGENT})

def http_get(url: str, params: Dict[str, Any] | None = None, timeout: int = 60) -> requests.Response:
    r = SESSION.get(url, params=params, timeout=timeout)
    r.raise_for_status()
    return r


def http_post(url: str, data: Dict[str, Any] | None = None, timeout: int = 120) -> requests.Response:
    r = SESSION.post(url, data=data, timeout=timeout)
    r.raise_for_status()
    return r


# --- Geospatial helpers ---

def polygon_area_sqft(coords: List[Tuple[float, float]]) -> float:
    """Geodesic area (ft²) from lon/lat ring."""
    if len(coords) < 3:
        return 0.0
    lons, lats = zip(*coords)
    area_m2, _ = GEOD.polygon_area_perimeter(lons, lats)
    area_m2 = abs(area_m2)
    return area_m2 * 10.7639104167


def centroid_of_ring(coords: List[Tuple[float, float]]) -> Tuple[float, float]:
    poly = Polygon(coords)
    c = poly.centroid
    return (c.y, c.x)  # lat, lon


# --- Domain logic ---

def infer_category(tags: Dict[str, str]) -> str:
    if tags.get("amenity") == "school":
        return "school"
    b = tags.get("building", "")
    if b in {"industrial", "commercial", "school", "apartments"}:
        return b
    use = tags.get("building:use", "")
    for k in ["industrial", "commercial", "school", "apartments", "residential"]:
        if k in use:
            return k
    return "unknown"


def has_flat_or_low(tags: Dict[str, str]) -> Tuple[bool, str]:
    rs = (tags.get("roof:shape") or "").lower()
    if rs:
        return (rs == "flat", rs)
    slope = (tags.get("roof:slope") or "").lower()
    if slope.endswith("deg"):
        try:
            deg = float(slope.replace("deg", ""))
            return (deg <= 5.0, f"slope:{deg}deg")
        except ValueError:
            pass
    if any(x in slope for x in ["low", "0", "0.0"]):
        return (True, f"slope:{slope}")
    return (False, "")


def score_area(a: float) -> int:
    if a < 10000 or a > 100000:
        return 0
    if 40000 <= a <= 80000:
        return 100
    if 25000 <= a < 40000:
        return round(70 + (a - 25000) * (30 / 15000))
    if 80000 < a <= 100000:
        return round(100 - (a - 80000) * (20 / 20000))
    return round(40 + (a - 10000) * (30 / 15000))


def score_type(cat: str) -> int:
    return 100 if cat == "school" else 90 if cat == "industrial" else 75 if cat == "commercial" else 65 if cat == "apartments" else 45


def score_roof(tag: str) -> int:
    if not tag:
        return 60
    if tag == "flat":
        return 100
    if tag.startswith("slope:") and tag.endswith("deg"):
        try:
            deg = float(tag.split(":", 1)[1].replace("deg", ""))
            return 90 if deg <= 5 else 65 if deg <= 15 else 30
        except ValueError:
            return 60
    return 60


def score_age(year_built: Optional[int], roof_tag: str) -> int:
    """Favor roofs approaching typical end-of-life; slight bonus if overdue."""
    roof = (roof_tag or "").lower()
    lifespan = LIFESPAN_METAL if "metal" in roof else LIFESPAN_SHINGLE if "shingle" in roof else LIFESPAN_DEFAULT
    if not year_built:
        return 70
    try:
        age = max(0, (time.gmtime().tm_year) - int(year_built))
    except Exception:
        return 70
    distance = abs(age - lifespan)
    score = max(40, 100 - distance * 5)
    if age > lifespan:
        score = min(100, score + 5)
    return round(score)


def lead_score(row: Dict[str, Any]) -> int:
    return round(
        WEIGHTS["area"] * score_area(row.get("area_sqft", 0))
        + WEIGHTS["type"] * score_type(row.get("category", ""))
        + WEIGHTS["roof"] * score_roof(row.get("roof_tag", ""))
        + WEIGHTS["context"] * 80
        + WEIGHTS["age"] * score_age(row.get("year_built"), row.get("roof_tag", ""))
    )


# --- Providers ---

def geocode(address: str) -> Tuple[float, float, str]:
    params = {"q": address, "format": "jsonv2", "limit": 1}
    r = http_get(NOMINATIM_SEARCH, params)
    js = r.json()
    if not js:
        raise RuntimeError("Address not found")
    lat = float(js[0]["lat"]) ; lon = float(js[0]["lon"]) ; name = js[0].get("display_name", address)
    return lat, lon, name


def reverse_geocode(lat: float, lon: float) -> Tuple[str, Optional[str]]:
    params = {"lat": lat, "lon": lon, "format": "jsonv2", "zoom": 18, "addressdetails": 1}
    r = http_get(NOMINATIM_REVERSE, params)
    js = r.json()
    addr = js.get("display_name", "")
    ad = js.get("address", {})
    county = ad.get("county") or ad.get("state_district")
    return addr, county


def overpass_buildings(lat: float, lon: float, radius_m: int) -> Dict[str, Any]:
    use_regex = "industrial|commercial|school|education|apartment|residential"
    ql = f"""
[out:json][timeout:180];
(
  way["building"~"^(industrial|commercial|school|apartments)$"](around:{radius_m},{lat},{lon});
  relation["building"~"^(industrial|commercial|school|apartments)$"](around:{radius_m},{lat},{lon});
  way["amenity"="school"](around:{radius_m},{lat},{lon});
  relation["amenity"="school"](around:{radius_m},{lat},{lon});
  way["building:use"~"{use_regex}"](around:{radius_m},{lat},{lon});
  relation["building:use"~"{use_regex}"](around:{radius_m},{lat},{lon});
);
out tags center geom;
""".strip()
    r = http_post(OVERPASS_URL, data={"data": ql})
    return r.json()


def estated_lookup(address: str) -> Dict[str, Any] | None:
    token = os.getenv("ESTATED_API_KEY")
    if not token:
        return None
    u = "https://api.estated.com/property/v3"
    resp = http_get(u, {"token": token, "combined_address": address})
    js = resp.json()
    props = js.get("properties") or []
    if not props:
        return None
    p = props[0]
    out: Dict[str, Any] = {}
    y = (p.get("structure", {}) or {}).get("year_built") or (p.get("building", {}) or {}).get("year_built") or (p.get("summary", {}) or {}).get("year_built")
    if y:
        out["year_built"] = int(str(y)[:4])
    owners = p.get("owner") or p.get("owners") or []
    if isinstance(owners, list) and owners:
        o = owners[0]
    else:
        o = owners or {}
    if isinstance(o, dict):
        name = o.get("name") or f"{o.get('first_name','')} {o.get('last_name','')}".strip()
        email = (o.get("contact") or {}).get("email")
        phone = (o.get("contact") or {}).get("phone")
        mail = o.get("mailing_address") or o.get("mail_address") or {}
        mailing = ", ".join([str(mail.get("line1") or mail.get("street") or "").strip(), str(mail.get("city") or ""), str(mail.get("state") or ""), str(mail.get("zip") or "")]).strip(", ")
        out.update({"owner_name": name or "", "owner_contact": " | ".join([x for x in [email, phone, mailing] if x])})
    return out


def regrid_lookup(address: str) -> Dict[str, Any] | None:
    token = os.getenv("REGRID_TOKEN")
    if not token:
        return None
    u = "https://api.regrid.com/api/v1/parcels/combined_address"
    resp = http_get(u, {"combined_address": address, "token": token})
    js = resp.json()
    rec = js.get("parcel") or (js.get("results") or [None])[0] or (js.get("parcels") or [None])[0]
    if not rec:
        return None
    out: Dict[str, Any] = {}
    y = rec.get("year_built") or rec.get("yr_blt") or rec.get("yrbuilt") or rec.get("yr_built")
    if y:
        out["year_built"] = int(str(y)[:4])
    owner = rec.get("owner") or rec.get("owner_name") or rec.get("owner1")
    mailing = rec.get("mailing_addr") or rec.get("mail_address") or rec.get("mailing_address_line1")
    if owner or mailing:
        out.update({"owner_name": owner or "", "owner_contact": mailing or ""})
    return out


def njgin_parcel_lookup(lat: float, lon: float) -> Dict[str, Any] | None:
    base = os.getenv("NJGIN_FEATURE_URL")
    if not base:
        return None
    url = base.rstrip("/") + "/query"
    geom = json.dumps({"x": float(lon), "y": float(lat), "spatialReference": {"wkid": 4326}})
    params = {
        "f": "json",
        "geometry": geom,
        "geometryType": "esriGeometryPoint",
        "inSR": "4326",
        "spatialRel": "esriSpatialRelIntersects",
        "outFields": "*",
        "returnGeometry": "true",
    }
    r = http_get(url, params)
    js = r.json()
    feats = js.get("features") or []
    if not feats:
        return None
    a = feats[0].get("attributes", {})

    def pick(*c):
        for k in c:
            if k in a and a[k] not in (None, ""):
                return a[k]
        return None

    out: Dict[str, Any] = {}
    owner = pick("OWNER", "OWNERNAME", "OWNERNME1", "OWN_NAME", "PROP_OWNER", "MAILNAME")
    mail1 = pick("MAILADDR1", "MAILADD1", "MAIL_ADD1", "MAILADDRESS", "MADDR1")
    mail2 = pick("MAILADDR2", "MAILADD2", "MAIL_ADD2", "MADDR2")
    mcity = pick("MAILCITY", "MCITY", "MAIL_CITY")
    mstate = pick("MAILSTATE", "MSTATE", "MAIL_STATE")
    mzip = pick("MAILZIP", "MZIP", "MAIL_ZIP")
    mailing = ", ".join([x for x in [", ".join([y for y in [mail1, mail2] if y]), mcity, mstate, mzip] if x])
    yb = pick("YEAR_BUILT", "YRBUILT", "YR_BLT", "YRBLT", "YEARBLT")
    situs = pick("SITUS", "LOCATION", "PROPLOC", "SITE_ADDR", "ADDRESS")
    if yb:
        out["year_built"] = int(str(yb)[:4])
    if owner or mailing:
        out.update({"owner_name": owner or "", "owner_contact": mailing or ""})
    if situs:
        out["address_override"] = situs
    return out


# --- Export ---

def export_excel(leads: List[Lead], path: str) -> None:
    rows = [asdict(x) for x in leads]
    # strip internal fields
    for r in rows:
        r.pop("_geom", None)
        r.pop("_wikidata", None)
    df = pd.DataFrame(rows)
    with pd.ExcelWriter(path, engine="openpyxl") as xw:
        df.to_excel(xw, index=False, sheet_name="leads")
        meta = pd.DataFrame(
            [
                {"key": "generated_at", "value": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())},
                {"key": "weights_area", "value": WEIGHTS["area"]},
                {"key": "weights_type", "value": WEIGHTS["type"]},
                {"key": "weights_roof", "value": WEIGHTS["roof"]},
                {"key": "weights_context", "value": WEIGHTS["context"]},
                {"key": "weights_age", "value": WEIGHTS["age"]},
            ]
        )
        meta.to_excel(xw, index=False, sheet_name="meta")


# --- Pipeline ---

def capacity_kw(a_ft2: float) -> Tuple[int, int, int]:
    kw5 = (a_ft2 * 5) / 1000
    kw7 = (a_ft2 * 7) / 1000
    kw10 = (a_ft2 * 10) / 1000
    return round(kw5), round(kw7), round(kw10)


def build_osm_url(el_type: str, el_id: int) -> str:
    return f"https://www.openstreetmap.org/{el_type}/{el_id}"


def assessor_search_link(county: Optional[str], address: str) -> str:
    q = " ".join([county or "", "assessor property search", address or ""]).strip()
    return f"https://www.google.com/search?q={requests.utils.quote(q)}"


def run(address: str,
        radius_miles: float = 25.0,
        area_min: int = 10000,
        area_max: int = 100000,
        strict_roof: bool = False,
        top_n: int = 200,
        owner_top: int = 50,
        njgin_top: int = 50,
        outfile: str = "heliosiq_leads.xlsx") -> str:

    lat, lon, display = geocode(address)
    radius_m = int(round(radius_miles * 1609.344))

    print(f"🔎 Address: {display}\n📍 Center: {lat:.6f}, {lon:.6f} | Radius: {radius_miles} mi")

    data = overpass_buildings(lat, lon, radius_m)
    elements = data.get("elements") or []
    print(f"🧱 OSM candidates returned: {len(elements)}")

    leads: List[Lead] = []
    seen: set[str] = set()

    for el in elements:
        geom = el.get("geometry")
        if not geom or len(geom) < 4:
            continue
        ring = [(p["lon"], p["lat"]) for p in geom]
        area = polygon_area_sqft(ring)
        if area < area_min or area > area_max:
            continue
        tags = el.get("tags", {})
        category = infer_category(tags)
        if category == "unknown":
            continue
        flat, roof_info = has_flat_or_low(tags)
        if strict_roof and not flat:
            continue
        key = f"{el.get('type')}:{el.get('id')}"
        if key in seen:
            continue
        seen.add(key)
        cy, cx = centroid_of_ring(ring)  # lat, lon
        kw_min, kw_mid, kw_max = capacity_kw(area)
        row = {
            "name": tags.get("name", ""),
            "category": category,
            "area_sqft": round(area),
            "roof_tag": roof_info or "",
            "year_built": None,
        }
        sc = lead_score(row)
        leads.append(
            Lead(
                name=row["name"],
                category=category,
                area_sqft=row["area_sqft"],
                roof_tag=row["roof_tag"],
                score=sc,
                capacity_kw_mid=kw_mid,
                capacity_kw_min=kw_min,
                capacity_kw_max=kw_max,
                year_built=None,
                owner_name="",
                owner_contact="",
                address="",
                county=None,
                lat=cy,
                lon=cx,
                osm_url=build_osm_url(el.get("type"), el.get("id")),
                assessor="",
                _wikidata=tags.get("wikidata"),
                _geom=geom,
            )
        )
        if len(leads) >= 1000:
            break

    # Sort and clip
    leads.sort(key=lambda L: L.score, reverse=True)
    leads = leads[:top_n]
    print(f"✅ After filtering + scoring: {len(leads)} candidates")

    # Reverse-geocode top K for addresses
    K = min(len(leads), 150)
    print(f"📨 Reverse-geocoding top {K}… (Nominatim)")
    for i in tqdm(range(K)):
        addr, county = reverse_geocode(leads[i].lat, leads[i].lon)
        leads[i].address = addr
        leads[i].county = county
        leads[i].assessor = assessor_search_link(county, addr)
        # Recompute score if year later becomes known

        time.sleep(1.0 / 1.5)  # politeness throttle (~1.5 rps)

    # NJGIN enrichment (owner/year built) – top M
    if os.getenv("NJGIN_FEATURE_URL") and njgin_top > 0:
        M = min(len(leads), njgin_top)
        print(f"🗺️  NJGIN parcel enrichment for top {M}…")
        for i in tqdm(range(M)):
            try:
                j = njgin_parcel_lookup(leads[i].lat, leads[i].lon)
            except Exception:
                j = None
            if j:
                if not leads[i].year_built and j.get("year_built"):
                    leads[i].year_built = j.get("year_built")
                if not leads[i].address and j.get("address_override"):
                    leads[i].address = j.get("address_override")
                if j.get("owner_name") or j.get("owner_contact"):
                    leads[i].owner_name = leads[i].owner_name or j.get("owner_name", "")
                    leads[i].owner_contact = " | ".join([x for x in [leads[i].owner_contact, j.get("owner_contact")] if x])
                # update score with age
                row = {
                    "category": leads[i].category,
                    "area_sqft": leads[i].area_sqft,
                    "roof_tag": leads[i].roof_tag,
                    "year_built": leads[i].year_built,
                }
                leads[i].score = lead_score(row)

    # Owner/Year enrich via Regrid/Estated – top N
    if owner_top > 0:
        M = min(len(leads), owner_top)
        print(f"📇 Owner/Year enrichment for top {M} (Regrid/Estated)…")
        for i in tqdm(range(M)):
            addr = leads[i].address
            merged: Dict[str, Any] = {}
            try:
                if addr:
                    r1 = regrid_lookup(addr)
                    if r1:
                        merged.update({k: v for k, v in r1.items() if v})
            except Exception:
                pass
            try:
                if addr:
                    r2 = estated_lookup(addr)
                    if r2:
                        merged.update({k: v for k, v in r2.items() if v})
            except Exception:
                pass
            if merged.get("year_built") and not leads[i].year_built:
                leads[i].year_built = merged["year_built"]
            if merged.get("owner_name") or merged.get("owner_contact"):
                leads[i].owner_name = merged.get("owner_name", leads[i].owner_name)
                if merged.get("owner_contact"):
                    leads[i].owner_contact = " | ".join([x for x in [leads[i].owner_contact, merged["owner_contact"]] if x])
            # update score
            row = {
                "category": leads[i].category,
                "area_sqft": leads[i].area_sqft,
                "roof_tag": leads[i].roof_tag,
                "year_built": leads[i].year_built,
            }
            leads[i].score = lead_score(row)

    # Final sort
    leads.sort(key=lambda L: L.score, reverse=True)

    # Export
    export_excel(leads, outfile)
    print(f"📦 Exported: {outfile}")
    return outfile


# --- CLI ---

def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="HeliosIQ – Solar PPA Lead Finder (CLI)")
    p.add_argument("--address", required=True, help="Search center address")
    p.add_argument("--radius", type=float, default=25.0, help="Radius in miles (default 25)")
    p.add_argument("--area-min", type=int, default=10000, help="Min area ft²")
    p.add_argument("--area-max", type=int, default=100000, help="Max area ft²")
    p.add_argument("--strict-roof", action="store_true", help="Require explicit flat roof tag")
    p.add_argument("--top-n", type=int, default=200, help="Max rows in table")
    p.add_argument("--owner-top", type=int, default=50, help="Owner/year enrichment top N")
    p.add_argument("--njgin-top", type=int, default=50, help="NJGIN enrichment top N")
    p.add_argument("--outfile", default="heliosiq_leads.xlsx", help="Output Excel path")
    return p.parse_args(argv)


def main():
    args = parse_args()
    try:
        run(
            address=args.address,
            radius_miles=args.radius,
            area_min=args.area_min,
            area_max=args.area_max,
            strict_roof=args.strict_roof,
            top_n=args.top_n,
            owner_top=args.owner_top,
            njgin_top=args.njgin_top,
            outfile=args.outfile,
        )
    except KeyboardInterrupt:
        print("\nInterrupted.")
        sys.exit(130)
    except Exception as e:
        print(f"Error: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
