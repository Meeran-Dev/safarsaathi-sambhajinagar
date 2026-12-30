import json
import logging
import heapq
import math
import os
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Response
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

ROOT = Path(__file__).parent.parent
load_dotenv(ROOT / ".env")
DATA = json.loads((Path(__file__).parent / "data.json").read_text(encoding="utf-8"))
PLACES = {place["id"]: place for place in DATA["places"]}
ROUTES = DATA["bus_routes"]
app = FastAPI(title="Sambhajinagar Mobility API", version="0.2.0")
app.add_middleware(CORSMiddleware, allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"], allow_origin_regex=r"^https?://(?:localhost|127\.0\.0\.1|10(?:\.\d{1,3}){3}|192\.168(?:\.\d{1,3}){2}|172\.(?:1[6-9]|2\d|3[01])(?:\.\d{1,3}){2})(?::\d+)?$", allow_credentials=True, allow_methods=["*"], allow_headers=["*"])

LANGUAGES = {"en": "English", "hi": "Hindi", "mr": "Marathi"}
logger = logging.getLogger("uvicorn.error")
DEFAULT_ELEVENLABS_VOICE_ID = "JBFqnCBsd6RMkjVDRZzb"
OSM_SAFETY_CACHE: dict[str, tuple[float, dict]] = {}
OSM_SAFETY_UNAVAILABLE_UNTIL = 0.0


class ExplainRequest(BaseModel):
    origin: str
    destination: str
    journeys: list[dict[str, Any]]
    preference: str = "balanced"
    language: str = "en"


class SpeakRequest(BaseModel):
    text: str
    language: str = "en"


def distance_km(a: dict, b: dict) -> float:
    lat1, lat2 = math.radians(a["lat"]), math.radians(b["lat"])
    dlat = lat2 - lat1
    dlon = math.radians(b["lon"] - a["lon"])
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 6371 * 2 * math.asin(math.sqrt(h))


def coords(place: dict) -> list[float]:
    return [place["lon"], place["lat"]]


def decode_polyline6(shape: str) -> list[list[float]]:
    points, index, lat, lon = [], 0, 0, 0
    while index < len(shape):
        values = []
        for _ in range(2):
            result, shift = 0, 0
            while True:
                value = ord(shape[index]) - 63
                index += 1
                result |= (value & 0x1F) << shift
                shift += 5
                if value < 0x20:
                    break
            values.append(~(result >> 1) if result & 1 else result >> 1)
        lat += values[0]
        lon += values[1]
        points.append([lon / 1e6, lat / 1e6])
    return points


def parse_trip(trip: dict, source: str) -> dict:
    coordinates: list[list[float]] = []
    for leg in trip.get("legs", []):
        part = decode_polyline6(leg["shape"])
        if coordinates and part and coordinates[-1] == part[0]:
            part = part[1:]
        coordinates.extend(part)
    summary = trip.get("summary", {})
    return {"coordinates": coordinates, "minutes": max(1, round(summary.get("time", 0) / 60)), "distance_km": round(float(summary.get("length", 0)), 2), "source": source}


async def routed_options(locations: list[dict], costing: str, alternates: int = 0) -> tuple[list[dict], str | None]:
    body = {"locations": [{"lat": p["lat"], "lon": p["lon"]} for p in locations], "costing": costing, "units": "kilometers", "directions_options": {"units": "kilometers"}}
    if alternates and len(locations) == 2:
        body["alternates"] = alternates
    try:
        async with httpx.AsyncClient(timeout=12) as client:
            response = await client.post("https://valhalla1.openstreetmap.de/route", json=body)
            response.raise_for_status()
            payload = response.json()
        main = parse_trip(payload["trip"], "Valhalla road route")
        routes = [main]
        for alternative in payload.get("alternates", []):
            trip = alternative.get("trip", alternative)
            routes.append(parse_trip(trip, "Valhalla alternate road route"))
        return routes, None
    except Exception as exc:
        return [], f"Route service unavailable ({type(exc).__name__}). No road-following line is available right now."


def find_bus_path(start_stop: str, end_stop: str) -> list[dict] | None:
    if start_stop == end_stop:
        return None
    graph: dict[str, list[dict]] = {}
    for route in ROUTES:
        for a, b in zip(route["stops"], route["stops"][1:]):
            graph.setdefault(a, []).append({"from": a, "to": b, "route": route})
            graph.setdefault(b, []).append({"from": b, "to": a, "route": route})
    serial = 0
    queue = [(0.0, serial, start_stop, None, 0, [])]
    best: dict[tuple, float] = {}
    while queue:
        cost, _, stop, last_route, transfers, path = heapq.heappop(queue)
        state = (stop, last_route, transfers)
        if cost >= best.get(state, float("inf")):
            continue
        best[state] = cost
        if stop == end_stop:
            return path
        if len(path) >= 12:
            continue
        for edge in graph.get(stop, []):
            line_id = edge["route"]["id"]
            changed = last_route is not None and line_id != last_route
            next_transfers = transfers + int(changed)
            if next_transfers > 3:
                continue
            ride_minutes = distance_km(PLACES[edge["from"]], PLACES[edge["to"]]) * 3
            edge_cost = ride_minutes + edge["route"].get("frequency_min", 30) / 2 + (7 if changed else 0)
            serial += 1
            heapq.heappush(queue, (cost + edge_cost, serial, edge["to"], line_id, next_transfers, path + [edge]))
    return None


def fallback_route(start: dict, end: dict, mode: str) -> dict:
    km = distance_km(start, end) * (1.27 if mode == "walk" else 1.34)
    minutes = max(3, round(km / (4.5 if mode == "walk" else 20) * 60))
    return {"coordinates": [coords(start), coords(end)], "minutes": minutes, "distance_km": round(km, 2), "source": "Straight-line estimate; route service unavailable"}


def safety_points(journey: dict) -> list[list[float]]:
    points = []
    for segment in journey.get("segments", []):
        for point in segment.get("coordinates", []):
            if len(point) == 2 and (not points or distance_km({"lat": points[-1][1], "lon": points[-1][0]}, {"lat": point[1], "lon": point[0]}) > 0.3):
                points.append(point)
    if journey.get("segments"):
        for segment in journey["segments"]:
            coords_part = segment.get("coordinates", [])
            if coords_part and coords_part[-1] not in points: points.append(coords_part[-1])
    return points[:45]


async def estimate_safety(journey: dict) -> dict:
    global OSM_SAFETY_UNAVAILABLE_UNTIL
    points = safety_points(journey)
    if not points:
        return {"safety_score": None, "safety_coverage_percent": 0, "safety_label": "Limited OSM data", "safety_status": "insufficient"}
    key = str(hash(tuple((round(p[0], 4), round(p[1], 4)) for p in points)))
    cached = OSM_SAFETY_CACHE.get(key)
    if cached and time.time() - cached[0] < 900:
        return cached[1]
    if time.time() < OSM_SAFETY_UNAVAILABLE_UNTIL:
        return {"safety_score": None, "safety_coverage_percent": 0, "safety_label": "OSM safety data unavailable", "safety_status": "unavailable"}
    locs = ",".join(f"{lat:.6f},{lon:.6f}" for lon, lat in points)
    query = f"[out:json][timeout:12];way(around:30,{locs})[highway];out tags geom;"
    try:
        async with httpx.AsyncClient(timeout=16) as client:
            response = await client.post("https://overpass-api.de/api/interpreter", data={"data": query})
            response.raise_for_status()
            ways = response.json().get("elements", [])
    except Exception as exc:
        logger.info("OSM safety estimate unavailable (%s)", type(exc).__name__)
        OSM_SAFETY_UNAVAILABLE_UNTIL = time.time() + 300
        result = {"safety_score": None, "safety_coverage_percent": 0, "safety_label": "OSM safety data unavailable", "safety_status": "unavailable"}
        OSM_SAFETY_CACHE[key] = (time.time(), result)
        return result
    relevant = []
    for way in ways:
        tags = way.get("tags", {})
        if any(k in tags for k in ("lit", "sidewalk", "maxspeed")):
            relevant.append(tags)
    if not relevant:
        result = {"safety_score": None, "safety_coverage_percent": 0, "safety_label": "Limited OSM data", "safety_status": "insufficient"}
    else:
        scores = []
        is_walk = any(s.get("mode") == "walk" for s in journey.get("segments", []))
        for tags in relevant:
            score = 50
            if tags.get("lit") == "yes": score += 14
            elif tags.get("lit") == "no": score -= 10
            hw = tags.get("highway", "")
            if is_walk:
                if hw in {"footway", "pedestrian", "path", "steps"}: score += 12
                if tags.get("sidewalk") in {"yes", "both", "left", "right", "separate"}: score += 16
                elif tags.get("sidewalk") == "no": score -= 18
                if hw in {"trunk", "motorway", "primary"}: score -= 18
            speed = "".join(c for c in str(tags.get("maxspeed", "")) if c.isdigit())
            if speed:
                limit = int(speed)
                score += 7 if limit <= 30 else 2 if limit <= 40 else -8 if limit >= 60 else 0
            scores.append(max(0, min(100, score)))
        covered = 0
        for lon, lat in points:
            near = any(
                distance_km({"lat": lat, "lon": lon}, {"lat": node.get("lat", 0), "lon": node.get("lon", 0)}) <= 0.04
                for way in ways for node in way.get("geometry", [])
            )
            covered += int(near)
        coverage = round(covered / max(1, len(points)) * 100)
        result = {"safety_score": round(sum(scores) / len(scores)), "safety_coverage_percent": coverage, "safety_label": "OSM estimate" if coverage >= 50 else "Limited OSM data", "safety_status": "available"}
    OSM_SAFETY_CACHE[key] = (time.time(), result)
    return result


def make_road_option(item: dict, mode: str, index: int, start: dict, end: dict) -> dict:
    is_fallback = "Straight-line" in item["source"]
    route_name = "Suggested route" if index == 0 else f"Alternative {index}"
    if mode == "walk":
        return {"id":f"walk-{index}", "title":f"Walk · {route_name.lower()}", "mode":"walk", "summary":"Walking route following mapped streets", "minutes":item["minutes"], "cost":0, "cost_label":"Free", "distance_km":item["distance_km"], "transfers":0, "segments":[{"mode":"walk", "coordinates":item["coordinates"], "label":f"Walk · {route_name}", "source":item["source"]}], "confidence":"Approximate straight-line estimate" if is_fallback else "Road-following route", "notes":["Walking duration is an estimate."] + ([item["source"]] if is_fallback else [])}
    fare = round(max(25, item["distance_km"] * 18))
    return {"id":f"auto-{index}", "title":f"Auto · {route_name.lower()}", "mode":"auto", "summary":"Point-to-point road journey", "minutes":item["minutes"], "cost":fare, "cost_label":f"₹{fare} est.", "distance_km":item["distance_km"], "transfers":0, "segments":[{"mode":"auto", "coordinates":item["coordinates"], "label":f"Auto rickshaw · {route_name}", "source":item["source"]}], "confidence":"Road route; fare estimate" if not is_fallback else "Approximate geometry; fare estimate", "notes":["Fare is a rough estimate, not a live quote."] + ([item["source"]] if is_fallback else [])}


@app.get("/api/health")
def health():
    return {"ok": True, "service": "Sambhajinagar Mobility API"}


@app.get("/api/places")
def places():
    return {"places": DATA["places"]}


@app.get("/api/journeys")
async def journeys(origin: str, destination: str, preference: str = "balanced", origin_lat: float | None = None, origin_lon: float | None = None):
    if destination not in PLACES:
        raise HTTPException(400, "Choose a destination from the list.")
    if origin == "live":
        if origin_lat is None or origin_lon is None or not (-90 <= origin_lat <= 90 and -180 <= origin_lon <= 180):
            raise HTTPException(400, "Current location is missing. Allow location access and try again.")
        start = {"id":"live", "name":"Current location", "short":"Current location", "lat":origin_lat, "lon":origin_lon, "kind":"Your location"}
    elif origin in PLACES and origin != destination:
        start = PLACES[origin]
    else:
        raise HTTPException(400, "Choose two different places from the list.")
    end = PLACES[destination]
    all_stop_ids = sorted({stop for line in ROUTES for stop in line["stops"]})
    origin_stop = min(all_stop_ids, key=lambda stop: distance_km(start, PLACES[stop]))
    destination_stop = min(all_stop_ids, key=lambda stop: distance_km(end, PLACES[stop]))
    origin_walk_km = distance_km(start, PLACES[origin_stop])
    destination_walk_km = distance_km(end, PLACES[destination_stop])
    bus_path = None
    if origin_walk_km <= 5 and destination_walk_km <= 5:
        bus_path = find_bus_path(origin_stop, destination_stop)
    walk_routes, walk_error = await routed_options([start, end], "pedestrian", alternates=2)
    auto_routes, auto_error = await routed_options([start, end], "auto", alternates=2)
    if not walk_routes: walk_routes = [fallback_route(start, end, "walk")]
    if not auto_routes: auto_routes = [fallback_route(start, end, "auto")]
    options = [make_road_option(route, "walk", i, start, end) for i, route in enumerate(walk_routes[:3])]
    options += [make_road_option(route, "auto", i, start, end) for i, route in enumerate(auto_routes[:3])]
    route_warning = walk_error or auto_error
    if bus_path:
        legs = []
        for edge in bus_path:
            route = edge["route"]
            if legs and legs[-1]["route"]["id"] == route["id"] and legs[-1]["stops"][-1] == edge["from"]:
                legs[-1]["stops"].append(edge["to"])
            else:
                legs.append({"route":route, "stops":[edge["from"], edge["to"]]})
        bus_segments, bus_distance, bus_minutes = [], 0.0, 0
        for leg in legs:
            stop_places = [PLACES[stop] for stop in leg["stops"]]
            routed, bus_error = await routed_options(stop_places, "bus")
            trip = routed[0] if routed else None
            if not trip:
                routed, bus_error = await routed_options(stop_places, "auto")
                trip = routed[0] if routed else None
                if trip: trip["source"] = "Road-following route through published bus stops; bus restrictions are not modeled"
            if not trip:
                route_warning = bus_error or route_warning
                bus_segments = []
                break
            line = leg["route"]
            bus_segments.append({"mode":"bus", "coordinates":trip["coordinates"], "label":f"Bus {line['number']}", "source":trip["source"] + "; approximate corridor through published endpoints"})
            bus_distance += trip["distance_km"]
            bus_minutes += trip["minutes"] + round(line.get("frequency_min", 30) / 2)
        if bus_segments:
            walk_segments, walk_minutes, walk_distance = [], 0, 0.0
            start_stop_place, end_stop_place = PLACES[origin_stop], PLACES[destination_stop]
            if origin_walk_km > 0.05:
                access_routes, _ = await routed_options([start, start_stop_place], "pedestrian")
                access = access_routes[0] if access_routes else fallback_route(start, start_stop_place, "walk")
                walk_segments.append({"mode":"walk", "coordinates":access["coordinates"], "label":"Walk to nearest bus stop", "source":"Walk access estimate to the nearest published bus stop"})
                walk_minutes += access["minutes"]
                walk_distance += access["distance_km"]
            if destination_walk_km > 0.05:
                exit_routes, _ = await routed_options([end_stop_place, end], "pedestrian")
                exit_walk = exit_routes[0] if exit_routes else fallback_route(end_stop_place, end, "walk")
                walk_segments.append({"mode":"walk", "coordinates":exit_walk["coordinates"], "label":"Walk from nearest bus stop", "source":"Walk exit estimate from the nearest published bus stop"})
                walk_minutes += exit_walk["minutes"]
                walk_distance += exit_walk["distance_km"]
            segments = walk_segments[:1] + bus_segments + walk_segments[1:]
            route_numbers = [leg["route"]["number"] for leg in legs]
            uses_walk = bool(walk_segments)
            route_title = "Walk + bus" if uses_walk else "Bus " + " + ".join(route_numbers)
            route_notes = []
            if uses_walk: route_notes.append("Walking legs connect to the nearest published bus stops.")
            if len(legs) > 1: route_notes.append(f"This option uses {len(legs)} bus routes and {len(legs) - 1} transfer(s); transfer and waiting times are estimates.")
            route_notes.extend(["Bus corridors follow published route endpoints; exact operator shapes are not available.", "Bus fare is not confirmed."])
            options.insert(0, {"id":"transit-" + "-".join(route_numbers), "title":route_title, "mode":"mixed" if uses_walk or len(legs) > 1 else "bus", "summary":"Nearest-stop walking with published bus corridors", "minutes":bus_minutes + walk_minutes + max(0, len(legs) - 1) * 5, "cost":20, "cost_label":"Bus fare not confirmed", "distance_km":round(bus_distance + walk_distance, 1), "transfers":len(legs) - 1, "segments":segments, "confidence":"Nearest-stop access; bus corridors approximate", "notes":route_notes})
    if preference == "safest":
        for option in options:
            option.update(await estimate_safety(option))
        options.sort(key=lambda item: (item.get("safety_score") is None, -(item.get("safety_score") or 0), -item.get("safety_coverage_percent", 0), item.get("minutes", 0)))
    safety_status = None
    if preference == "safest":
        states = [item.get("safety_status") for item in options]
        safety_status = ("partial" if any(state == "available" for state in states) and not all(state == "available" for state in states) else "available") if any(state == "available" for state in states) else "unavailable" if states and all(state == "unavailable" for state in states) else "insufficient"
    return {"origin":start, "destination":end, "journeys":options, "route_warning":route_warning, "data_note":DATA["data_note"], "safety_status": safety_status}


def cost_sort_key(journey: dict) -> tuple[int, float]:
    label = str(journey.get("cost_label", "")).lower()
    if "not confirmed" in label or "unknown" in label:
        return (2, float("inf"))
    if label == "free" or journey.get("cost") == 0:
        return (0, 0)
    return (1, float(journey.get("cost", float("inf"))))


def best_route_picks(journeys: list[dict]) -> list[dict]:
    if not journeys:
        return []
    cheapest = min(journeys, key=cost_sort_key)
    fastest = min(journeys, key=lambda item: item.get("minutes", float("inf")))
    max_minutes = max(1, max(item.get("minutes", 1) for item in journeys))
    priced = [item.get("cost", 0) for item in journeys if cost_sort_key(item)[0] < 2]
    max_cost = max(priced, default=1) or 1
    def balance_score(item: dict) -> float:
        tier, cost = cost_sort_key(item)
        cost_part = 1.25 if tier == 2 else cost / max_cost
        return 0.55 * item.get("minutes", max_minutes) / max_minutes + 0.45 * cost_part
    balanced = min(journeys, key=balance_score)
    picks = [
        {"kind": "cheapest", "route": cheapest},
        {"kind": "fastest", "route": fastest},
        {"kind": "balanced", "route": balanced},
    ]
    scored = [item for item in journeys if item.get("safety_score") is not None]
    if scored:
        picks.append({"kind": "safest", "route": max(scored, key=lambda item: (item["safety_score"], item.get("safety_coverage_percent", 0)))})
    return picks


@app.post("/api/explain")
async def explain(payload: ExplainRequest):
    language = LANGUAGES.get(payload.language, "English")
    picks = best_route_picks(payload.journeys)
    route_rows = [{
        "kind": item["kind"], "id": item["route"]["id"],
        "title": item["route"].get("title", "Route"),
        "minutes": item["route"].get("minutes"),
        "cost_label": item["route"].get("cost_label", "Cost unconfirmed"),
        "summary": item["route"].get("summary", ""),
        "safety_score": item["route"].get("safety_score"),
        "safety_coverage_percent": item["route"].get("safety_coverage_percent"),
    } for item in picks]
    localized_labels = {
        "en": {"cheapest": "Cheapest", "fastest": "Fastest", "balanced": "Most balanced", "safest": "Safest (OSM estimate)"},
        "hi": {"cheapest": "सबसे सस्ता", "fastest": "सबसे तेज़", "balanced": "सबसे संतुलित", "safest": "सुरक्षिततम (OSM अनुमान)"},
        "mr": {"cheapest": "सर्वात स्वस्त", "fastest": "सर्वात जलद", "balanced": "सर्वात संतुलित", "safest": "सर्वाधिक सुरक्षित (OSM अंदाज)"},
    }
    fallback_labels = localized_labels.get(payload.language, localized_labels["en"])
    fallback_sentence = {
        "en": "{label} option: {minutes} min, {fare}.",
        "hi": "{label} विकल्प: {minutes} मिनट, किराया {fare}।",
        "mr": "{label} पर्याय: {minutes} मि., भाडे {fare}।",
    }.get(payload.language, "{label} option: {minutes} min, {fare}.")
    def make_fallback(row: dict) -> dict:
        fare = row.get("cost_label", "Fare unconfirmed")
        if payload.language == "hi":
            fare = "मुफ़्त" if fare.lower() == "free" else "किराया पक्का नहीं" if "not confirmed" in fare.lower() else fare.replace(" est.", " अनुमानित")
        elif payload.language == "mr":
            fare = "मोफत" if fare.lower() == "free" else "भाडे निश्चित नाही" if "not confirmed" in fare.lower() else fare.replace(" est.", " अंदाजे")
        elif fare.lower() == "free":
            fare = "Free"
        elif "not confirmed" in fare.lower():
            fare = "fare unconfirmed"
        sentence = fallback_sentence.format(label=fallback_labels[row["kind"]], minutes=row.get("minutes", "?"), fare=fare)
        if row["kind"] == "safest":
            score, coverage = row.get("safety_score"), row.get("safety_coverage_percent", 0)
            sentence = {
                "en": f"OSM safety estimate: {score}/100 with {coverage}% tag coverage; not a safety guarantee.",
                "hi": f"OSM सुरक्षा अनुमान: {score}/100, टैग कवरेज {coverage}%; यह सुरक्षा की गारंटी नहीं है।",
                "mr": f"OSM सुरक्षितता अंदाज: {score}/100, टॅग कव्हरेज {coverage}%; सुरक्षिततेची हमी नाही.",
            }.get(payload.language, f"OSM safety estimate: {score}/100, {coverage}% tag coverage; not a safety guarantee.")
        return {**row, "label": fallback_labels[row["kind"]], "sentence": sentence}
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        return {"picks": [make_fallback(row) for row in route_rows], "source": "Fallback guidance", "language": payload.language}
    try:
        from google import genai
        client = genai.Client(api_key=api_key)
        prompt = (f"You are a concise public transport helper for Chhatrapati Sambhajinagar. Write every sentence in {language}. "
                  "The routes and categories have already been chosen from the supplied journey data. For each supplied row, write one natural, plain-language sentence pointing out that route and explaining its category using only supplied data. "
                  "Do not change route ids or categories, add routes, invent fares, or claim live data. Keep uncertainty explicit. "
                  "Return valid JSON only: {\"picks\":[{\"kind\":\"cheapest|fastest|balanced|safest\",\"id\":\"exact route id\",\"sentence\":\"one sentence\"}]}. Include each supplied row exactly once. For safest, call it an OSM estimate and do not imply a guarantee.\n"
                  + json.dumps({"origin": payload.origin, "destination": payload.destination, "picks": route_rows}, ensure_ascii=False))
        response = await client.aio.models.generate_content(model="gemini-3.5-flash-lite", contents=prompt)
        data = json.loads((response.text or "").strip().removeprefix("```json").removesuffix("```").strip())
        returned = {(item.get("kind"), item.get("id")): item.get("sentence", "") for item in data.get("picks", [])}
        results = []
        for row in route_rows:
            sentence = returned.get((row["kind"], row["id"]))
            if not sentence:
                sentence = make_fallback(row)["sentence"]
            results.append({**row, "label": fallback_labels[row["kind"]], "sentence": str(sentence)})
        return {"picks": results, "source": "Gemini", "language": payload.language}
    except Exception as exc:
        logger.error("Gemini request failed (%s): %s", type(exc).__name__, str(exc)[:500])
        raise HTTPException(502, f"Gemini request failed ({type(exc).__name__}). Check the API key, model, and network; see the backend log for details.")


@app.post("/api/speak")
async def speak(payload: SpeakRequest):
    api_key = os.getenv("ELEVENLABS_API_KEY")
    voice_id = os.getenv("ELEVENLABS_VOICE_ID") or DEFAULT_ELEVENLABS_VOICE_ID
    if not api_key:
        raise HTTPException(503, "Add ELEVENLABS_API_KEY to the project .env file to enable speech.")
    language_code = {"en":"en", "hi":"hi", "mr":"mr"}.get(payload.language, "en")
    model_id = os.getenv("ELEVENLABS_MODEL_ID", "eleven_v4_turbo")
    url = f"https://api.elevenlabs.io/v1/text-to-speech/{quote(voice_id, safe='')}?output_format=mp3_44100_128"
    try:
        async with httpx.AsyncClient(timeout=45) as client:
            response = await client.post(url, headers={"xi-api-key":api_key, "Accept":"audio/mpeg", "Content-Type":"application/json"}, json={"text":payload.text, "model_id":model_id, "language_code":language_code})
            response.raise_for_status()
        return Response(content=response.content, media_type="audio/mpeg", headers={"Cache-Control":"no-store"})
    except httpx.HTTPStatusError as exc:
        raise HTTPException(exc.response.status_code, "ElevenLabs rejected the speech request. Check the key, voice ID, and model setting.")
    except Exception:
        raise HTTPException(502, "ElevenLabs could not generate speech right now.")

