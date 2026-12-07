"""Local Maps, Places & Distance Engine (`PlacesEngine`).

Solves real-world local errands (like "nearest Zolos to ARTGarage", restaurants, clinics,
driving ETA) with exact geo-coordinates instead of guessing from web snippets:
  * Google Places API (New) when `GOOGLE_MAPS_API_KEY` is configured (ratings, hours, places)
  * Zero-cost OpenStreetMap Nominatim + OSRM fallback when no Maps API key is set
"""
from __future__ import annotations

import math
from typing import Any

from ..journal import Journal
from .registry import READ, CapabilityRegistry, CapabilitySpec

GOOGLE_PLACES_TEXT_URL = "https://places.googleapis.com/v1/places:searchText"
NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
OSRM_ROUTE_URL = "https://router.project-osrm.org/route/v1/driving"


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in kilometers between two WGS84 points."""
    r = 6371.0088
    p1, p2 = math.radians(float(lat1)), math.radians(float(lat2))
    dp = math.radians(float(lat2) - float(lat1))
    dl = math.radians(float(lon2) - float(lon1))
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return round(2.0 * r * math.asin(min(1.0, math.sqrt(a))), 2)


def _ok(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}]}


def _err(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "is_error": True}


class PlacesEngine:
    """Read-only nearby place search and point-to-point distance lookup."""

    def __init__(
        self,
        journal: Journal,
        *,
        google_maps_api_key: str = "",
        default_region: str = "India",
        http_client: Any = None,
    ):
        self._journal = journal
        self._gmaps_key = str(google_maps_api_key or "").strip()
        self._region = str(default_region or "").strip()
        self._client = http_client

    async def _http(self):
        if self._client is None:
            import httpx
            self._client = httpx.AsyncClient(
                timeout=15.0,
                headers={"User-Agent": "OdysseusPersonalAI/2.0"},
            )
        return self._client

    async def close(self) -> None:
        if self._client is not None and hasattr(self._client, "aclose"):
            await self._client.aclose()
            self._client = None

    async def _geocode(self, place: str) -> tuple[float, float, str] | None:
        q = " ".join(str(place or "").split())
        if not q:
            return None
        client = await self._http()
        if self._gmaps_key:
            r = await client.post(
                GOOGLE_PLACES_TEXT_URL,
                headers={
                    "X-Goog-Api-Key": self._gmaps_key,
                    "X-Goog-FieldMask": "places.displayName,places.formattedAddress,places.location",
                },
                json={"textQuery": q, "maxResultCount": 1},
            )
            if r.status_code < 400:
                places = (r.json() or {}).get("places") or []
                if places:
                    p0 = places[0]
                    loc = p0.get("location") or {}
                    if "latitude" in loc and "longitude" in loc:
                        name = ((p0.get("displayName") or {}).get("text") or q)
                        return float(loc["latitude"]), float(loc["longitude"]), f"{name} ({p0.get('formattedAddress', '')})"

        query_q = f"{q}, {self._region}" if self._region and self._region.lower() not in q.lower() else q
        r = await client.get(NOMINATIM_URL, params={"q": query_q, "format": "jsonv2", "limit": 1})
        if r.status_code < 400:
            rows = r.json() or []
            if not rows and query_q != q:
                r = await client.get(NOMINATIM_URL, params={"q": q, "format": "jsonv2", "limit": 1})
                rows = (r.json() or []) if r.status_code < 400 else []
            if rows:
                row = rows[0]
                return float(row["lat"]), float(row["lon"]), str(row.get("display_name") or q)[:140]
        return None

    async def search_nearby(self, query: str, near: str, limit: int = 8) -> dict[str, Any]:
        q = " ".join(str(query or "").split())
        anchor_q = " ".join(str(near or "").split())
        if not q or not anchor_q:
            raise ValueError("places_nearby requires both `query` and `near`.")
        lim = max(1, min(15, int(limit or 8)))
        anchor = await self._geocode(anchor_q)
        if anchor is None:
            return {"anchor": None, "results": [], "source": "none", "note": f"Could not locate {anchor_q!r}."}
        alat, alon, alabel = anchor

        client = await self._http()
        results: list[dict[str, Any]] = []
        source = "openstreetmap"

        if self._gmaps_key:
            r = await client.post(
                GOOGLE_PLACES_TEXT_URL,
                headers={
                    "X-Goog-Api-Key": self._gmaps_key,
                    "X-Goog-FieldMask": "places.displayName,places.formattedAddress,places.location,places.rating,places.userRatingCount",
                },
                json={
                    "textQuery": f"{q} near {anchor_q}",
                    "maxResultCount": lim,
                    "locationBias": {"circle": {"center": {"latitude": alat, "longitude": alon}, "radius": 15000.0}},
                },
            )
            if r.status_code < 400:
                source = "google_places"
                for p in (r.json() or {}).get("places") or []:
                    loc = p.get("location") or {}
                    if "latitude" not in loc or "longitude" not in loc:
                        continue
                    lat, lon = float(loc["latitude"]), float(loc["longitude"])
                    dkm = haversine_km(alat, alon, lat, lon)
                    results.append({
                        "name": str((p.get("displayName") or {}).get("text") or q),
                        "address": str(p.get("formattedAddress") or ""),
                        "lat": lat,
                        "lon": lon,
                        "distance_km": dkm,
                        "est_drive_km": round(dkm * 1.3, 2),
                        "rating": p.get("rating"),
                    })

        if not results:
            r = await client.get(
                NOMINATIM_URL,
                params={"q": f"{q} near {anchor_q}", "format": "jsonv2", "limit": lim},
            )
            rows = (r.json() or []) if r.status_code < 400 else []
            for row in rows:
                lat, lon = float(row["lat"]), float(row["lon"])
                dkm = haversine_km(alat, alon, lat, lon)
                results.append({
                    "name": str(row.get("name") or str(row.get("display_name") or "").split(",")[0]),
                    "address": str(row.get("display_name") or "")[:140],
                    "lat": lat,
                    "lon": lon,
                    "distance_km": dkm,
                    "est_drive_km": round(dkm * 1.3, 2),
                })

        results.sort(key=lambda item: item["distance_km"])
        results = results[:lim]
        self._journal.write("places", action="nearby", source=source, count=len(results))
        return {
            "anchor": {"query": anchor_q, "label": alabel, "lat": alat, "lon": alon},
            "results": results,
            "source": source,
        }

    async def distance(self, origin: str, destination: str) -> dict[str, Any]:
        a = await self._geocode(origin)
        b = await self._geocode(destination)
        if a is None or b is None:
            missing = origin if a is None else destination
            return {"ok": False, "error": f"Could not geocode {missing!r}."}
        straight_km = haversine_km(a[0], a[1], b[0], b[1])
        drive_km = round(straight_km * 1.3, 2)
        drive_min = None
        source = "haversine"

        try:
            client = await self._http()
            r = await client.get(
                f"{OSRM_ROUTE_URL}/{a[1]},{a[0]};{b[1]},{b[0]}",
                params={"overview": "false"},
            )
            if r.status_code < 400:
                routes = (r.json() or {}).get("routes") or []
                if routes:
                    drive_km = round(float(routes[0]["distance"]) / 1000.0, 2)
                    drive_min = round(float(routes[0]["duration"]) / 60.0, 1)
                    source = "osrm"
        except Exception:
            pass

        return {
            "ok": True,
            "origin": a[2],
            "destination": b[2],
            "straight_km": straight_km,
            "drive_km": drive_km,
            "drive_minutes": drive_min,
            "source": source,
        }

    def register_into(self, registry: CapabilityRegistry) -> None:
        async def _nearby(args: dict[str, Any]) -> dict[str, Any]:
            try:
                res = await self.search_nearby(
                    str(args.get("query") or ""),
                    str(args.get("near") or ""),
                    limit=int(args.get("limit") or 8),
                )
            except Exception as e:
                return _err(f"places_nearby failed: {e}")
            if not res.get("results"):
                return _ok(res.get("note") or "No matching places found nearby.")
            lines = [f"Anchor: {res['anchor']['label']} (source: {res['source']})"]
            for idx, r in enumerate(res["results"], 1):
                rate = f" | rating {r['rating']}" if r.get("rating") else ""
                lines.append(f"{idx}. {r['name']} — {r['distance_km']} km straight (~{r['est_drive_km']} km drive){rate}\n   {r['address']}")
            return _ok("\n".join(lines))

        async def _dist(args: dict[str, Any]) -> dict[str, Any]:
            res = await self.distance(str(args.get("origin") or ""), str(args.get("destination") or ""))
            if not res.get("ok"):
                return _err(res.get("error") or "Distance lookup failed.")
            eta = f" (~{res['drive_minutes']} min drive)" if res.get("drive_minutes") is not None else ""
            return _ok(
                f"From: {res['origin']}\nTo: {res['destination']}\n"
                f"Straight-line: {res['straight_km']} km | Road distance: {res['drive_km']} km{eta} [{res['source']}]"
            )

        registry.register(CapabilitySpec(
            name="places_nearby",
            description="Find and rank nearby real-world places (restaurants, hostels, PGs, clinics, offices) by exact distance from a landmark or neighborhood.",
            schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Place or category to find (e.g. 'Zolo stays unisex', 'South Indian restaurant')."},
                    "near": {"type": "string", "description": "Anchor landmark or neighborhood (e.g. 'ARTGarage, Jalahalli, Bengaluru')."},
                    "limit": {"type": "integer", "description": "Max ranked results (default 8)."},
                },
                "required": ["query", "near"],
            },
            handler=_nearby,
            risk=READ,
        ))
        registry.register(CapabilitySpec(
            name="places_distance",
            description="Compute exact straight-line and driving road distance/ETA between two addresses or landmarks.",
            schema={
                "type": "object",
                "properties": {
                    "origin": {"type": "string", "description": "Starting landmark or address."},
                    "destination": {"type": "string", "description": "Destination landmark or address."},
                },
                "required": ["origin", "destination"],
            },
            handler=_dist,
            risk=READ,
        ))
