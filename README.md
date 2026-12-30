# SafarSaathi — Chhatrapati Sambhajinagar travel planner

A prototype comparing walking, Smart Bus corridors, auto rickshaws, and walk + bus journeys on an OpenStreetMap map.

## Run locally

### 1. Configure optional AI and voice

Copy `.env.example` to `.env`, then fill in your Gemini key and ElevenLabs API key. Gemini shows translated fallback guidance if no Gemini key is set. Speech uses the built-in George voice if `ELEVENLABS_VOICE_ID` is blank.

The speech endpoint defaults to `eleven_v4_turbo` for multilingual low-latency speech. Change `ELEVENLABS_MODEL_ID` to `eleven_flash_v2_5` if that is the model you want. ElevenLabs needs an API key. The voice ID setting is optional and defaults to George (`JBFqnCBsd6RMkjVDRZzb`).

### 2. Start the API

```powershell
cd backend
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
uvicorn main:app --reload --host 0.0.0.0 --port 8000
```

### 3. Start the web app

In a second terminal, from this project folder:

```powershell
npm install
npm run dev -- --host 0.0.0.0
```

Open the local URL Vite prints, usually `http://localhost:5173`. To test from a phone on the same Wi-Fi, open `http://<computer-LAN-IP>:5173` (for example, `http://192.168.1.20:5173`). The API is served from that same hostname on port `8000`. Allow Node.js and Python through Windows Firewall on private networks if prompted. Browser location tracking on a phone requires HTTPS; plain HTTP on a LAN address can still show the map and routes, but the browser may block GPS access.

## Data and prototype limits

- The basemap uses OpenStreetMap tiles and displays required attribution.
- Bus route numbers, endpoints, first/last departures, and frequencies come from the [official Smart Bus page](https://aurangabadsmartcity.in/sb112522820). The planner includes multiple published corridors and connects nearby endpoints with walking legs. Some added endpoint pins are approximate and bus corridor geometry is routed between published points; the live public timetable is not integrated.
- Bus geometry is now routed along streets through the listed stop sequence. It remains an approximation of the published corridor, not live operator GPS or an exact bus trace.
- Walking and auto options request a suggested route and up to two alternates from Valhalla. The displayed options are efficient candidates from the routing service, not a guarantee of the globally fastest route.
- Safest checks nearby OpenStreetMap road tags for lighting, sidewalks, and speed limits across walking, bus, and auto route segments. It shows a 0–100 estimate and how much of the sampled route had mapped coverage. Routes without enough tagged evidence are marked as limited data and ranked after scored routes; the estimate is not a guarantee of personal safety.
- If road routing is unavailable, the app labels any straight-line estimate clearly. For bus geometry it does not draw a straight-line substitute; it shows a warning instead.
- Auto fare is a rough estimate and bus fare is not confirmed. The app can track the traveller’s device location during an active journey; it does not provide live bus vehicle tracking or an accessibility guarantee.

Please verify live service, fare, and access conditions before travelling.

## Edit or correct a place pin

Open `backend/data.json` and find the place by its `id` (for example, `kranti` or `harsul`). Change `lat` and `lon` in decimal degrees. `lat` is north/south; `lon` is east/west. Keep the existing place `id` unchanged because route data refers to it.

To get a precise pin from OpenStreetMap, right-click the exact spot and choose **Show address**; the URL or details panel includes coordinates. Copy latitude to `lat` and longitude to `lon`. Save the JSON and restart FastAPI so `/api/places` reloads the file. The marker, routing start/end, and linked bus stop all use these same coordinates.

