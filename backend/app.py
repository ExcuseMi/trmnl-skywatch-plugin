import os
import re
import sqlite3
import tarfile
import asyncio
import csv
import io
import httpx
import time
import json
import logging
import math
import yaml
from datetime import datetime, timezone
from pathlib import Path
import redis.asyncio as aioredis
from quart import Quart, request, jsonify

import cities as geocities

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logging.getLogger('httpx').setLevel(logging.WARNING)
logging.getLogger('httpcore').setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

app = Quart(__name__)

REDIS_URL        = os.getenv('REDIS_URL', 'redis://localhost:6379')
CACHE_TTL        = int(os.getenv('CACHE_TTL_SECONDS', '840'))   # 14 min
USER_AGENT       = os.getenv('USER_AGENT', 'TRMNL-Skywatch-Plugin/1.0')
GEO_CACHE_TTL    = 30 * 24 * 3600                               # 30 days
ENABLE_IP_WHITELIST = os.getenv('ENABLE_IP_WHITELIST', 'false').lower() == 'true'
IP_REFRESH_HOURS = 24
MAX_QUEUE_SIZE   = 20
QUEUE_TIMEOUT    = 5.0
MAX_PLANES       = 30

STATS_STARTED_AT_KEY = 'skywatch:stats:started_at'

AIRPORT_CACHE_TTL    = 24 * 3600   # airports barely change
ROUTE_CACHE_TTL      = 4 * 3600    # routes don't change mid-flight
OURAIRPORTS_CSV_URL  = 'https://davidmegginson.github.io/ourairports-data/airports.csv'
OURAIRPORTS_CACHE_KEY = 'skywatch:ourairports'
RADIUS_NM            = float(os.getenv('RADIUS_NM', '50'))
FETCH_RADIUS_NM      = RADIUS_NM + 25.0
RADIUS_DEG           = RADIUS_NM / 60.0 * 1.1  # bounding box pre-filter with margin
AIRPORT_RADIUS_NM       = float(os.getenv('AIRPORT_RADIUS_NM', str(RADIUS_NM)))  # independent of plane search radius
AIRPORT_FETCH_RADIUS_NM = AIRPORT_RADIUS_NM + 25.0  # same tile-center margin as FETCH_RADIUS_NM
NM_PER_DEG_LAT       = 60.0
CITIES_CACHE_KEY     = 'skywatch:geonames'
CITIES_TILE_TTL      = 7 * 24 * 3600
CITIES_REFRESH       = 7 * 24 * 3600
MAX_CACHE_PLANES     = 250

def haversine_nm(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Distance between two points in nautical miles using Haversine formula."""
    R = 3440.065  # Radius of Earth in nautical miles
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi/2)**2 + math.cos(phi1)*math.cos(phi2)*math.sin(dlambda/2)**2
    return 2 * R * math.atan2(math.sqrt(a), math.sqrt(1-a))

TRMNL_IPS: set = set()

redis_client: aioredis.Redis = None
api_queue: asyncio.Queue     = None
_inflight: dict              = {}   # (lat_key, lon_key, show_ground) -> Future
_providers: list             = []
_provider_last_call: dict    = {}   # provider name -> monotonic timestamp
_provider_down_until: dict   = {}   # provider name -> monotonic time it may be tried again after a failure
PROVIDER_DOWN_AUTH_S  = 3600.0      # 401/403: the provider refuses us; retry hourly
PROVIDER_DOWN_ERROR_S = 60.0        # timeouts, 5xx, bad JSON
_route_semaphore: asyncio.Semaphore = None
_adsbdb_backoff_until: float        = 0.0

STATS_KEY = 'skywatch:stats'

# ---------------------------------------------------------------------------
# Providers
# ---------------------------------------------------------------------------

def _load_providers() -> list:
    path = Path(__file__).parent / 'providers.yml'
    with open(path) as f:
        data = yaml.safe_load(f)
    providers = data.get('providers', [])
    logger.info(f"Loaded {len(providers)} providers: {[p['name'] for p in providers]}")
    return providers


def provider_ready_at(p: dict) -> float:
    """Monotonic time the provider may be called: after its cooldown and any failure penalty."""
    return max(_provider_last_call.get(p['name'], 0.0) + p['cooldown_ms'] / 1000.0,
               _provider_down_until.get(p['name'], 0.0))


def select_provider(exclude=()) -> dict:
    """Return the highest-priority provider (list order) that is ready, skipping names in exclude."""
    now = time.monotonic()
    for p in _providers:
        if p['name'] not in exclude and now >= provider_ready_at(p):
            return p
    return None


# ---------------------------------------------------------------------------
# Tile key — 0.5° resolution (~55 km), well within the 50 nm API radius
# ---------------------------------------------------------------------------

def tile_key(lat: float, lon: float):
    return round(lat * 2), round(lon * 2)


def tile_center(lat_key: int, lon_key: int):
    return lat_key / 2.0, lon_key / 2.0


def cache_key(lat_key: int, lon_key: int, show_ground: bool) -> str:
    return f"skywatch:planes:{lat_key}:{lon_key}:{int(show_ground)}"


def geo_key(address: str) -> str:
    return f"skywatch:geo:{address.lower().strip()}"


# ---------------------------------------------------------------------------
# Cache helpers
# ---------------------------------------------------------------------------

async def get_from_cache(lat_key: int, lon_key: int, show_ground: bool):
    key = cache_key(lat_key, lon_key, show_ground)
    raw = await redis_client.get(key)
    if raw:
        return json.loads(raw)
    return None


async def set_cache(lat_key: int, lon_key: int, show_ground: bool, data: dict):
    if CACHE_TTL <= 0:
        return
    key = cache_key(lat_key, lon_key, show_ground)
    await redis_client.setex(key, CACHE_TTL, json.dumps(data))


# ---------------------------------------------------------------------------
# Stats
# ---------------------------------------------------------------------------

async def increment_stat(field: str, amount: int = 1):
    await redis_client.hincrby(STATS_KEY, field, amount)


async def _background_stats_logger():
    """Log a stats summary every hour, including period and rates."""
    while True:
        await asyncio.sleep(3600)
        now = datetime.now(timezone.utc)
        raw = await redis_client.hgetall(STATS_KEY)
        s   = {k: int(v) for k, v in raw.items()}

        total  = s.get('requests', 0)
        hits   = s.get('cache_hits', 0)
        misses = s.get('cache_misses', 0)
        dedup  = s.get('inflight_hits', 0)
        errors = s.get('api_errors', 0)

        hit_pct = f"{hits/total*100:.1f}%" if total else "n/a"
        err_pct = f"{errors/total*100:.2f}%" if total else "n/a"

        started_str = await redis_client.get(STATS_STARTED_AT_KEY)
        if started_str:
            started     = datetime.fromisoformat(started_str)
            period_secs = max(1, (now - started).total_seconds())
            period_days = period_secs / 86400
            period_hrs  = period_secs / 3600
            req_day     = int(total / period_days)
            req_hr      = int(total / period_hrs)
            upstream    = sum(s.get(f"calls:{p['name']}", 0) for p in _providers)
            up_day      = int(upstream / period_days)
            up_hr       = int(upstream / period_hrs)
            period_tag  = f"since {started_str[:16]}Z ({period_days:.1f}d)"
        else:
            req_day = req_hr = up_day = up_hr = 0
            period_tag = "period unknown"

        logger.info(
            f"STATS [{period_tag}] | requests={total} cache_hits={hits}({hit_pct}) "
            f"misses={misses} inflight_dedup={dedup} api_errors={errors}({err_pct})"
        )
        logger.info(
            f"  rates: req/day={req_day} req/hr={req_hr} "
            f"upstream/day={up_day} upstream/hr={up_hr}"
        )
        for p in _providers:
            name  = p['name']
            calls = s.get(f"calls:{name}", 0)
            rl    = s.get(f"rate_limited:{name}", 0)
            errs  = s.get(f"errors:{name}", 0)
            logger.info(f"  {name}: calls={calls} rate_limited={rl} errors={errs}")


# ---------------------------------------------------------------------------
# IP whitelist
# ---------------------------------------------------------------------------

async def fetch_trmnl_ips() -> set:
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get('https://trmnl.com/api/ips')
            response.raise_for_status()
            data = response.json()
            ips = set(data.get('data', {}).get('ipv4', []))
            ips.update(data.get('data', {}).get('ipv6', []))
            logger.info(f"Fetched {len(ips)} TRMNL IPs")
            return ips
    except Exception as e:
        logger.error(f"Failed to fetch TRMNL IPs: {e}")
        return set()


def check_ip_whitelist() -> bool:
    if not ENABLE_IP_WHITELIST:
        return True
    client_ip = (
        request.headers.get('CF-Connecting-IP') or
        request.headers.get('X-Forwarded-For', '').split(',')[0].strip() or
        request.remote_addr
    )
    return client_ip in TRMNL_IPS


# ---------------------------------------------------------------------------
# Airports
# ---------------------------------------------------------------------------

def airport_cache_key(lat_key: int, lon_key: int) -> str:
    return f"skywatch:airports:v2:{lat_key}:{lon_key}"


async def _load_ourairports() -> list:
    """Return the cached airport list, or [] if not yet populated."""
    raw = await redis_client.get(OURAIRPORTS_CACHE_KEY)
    return json.loads(raw) if raw else []


async def _refresh_ourairports():
    """Fetch and parse OurAirports CSV, store in Redis."""
    logger.info("Refreshing OurAirports CSV...")
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.get(OURAIRPORTS_CSV_URL)
            resp.raise_for_status()
    except Exception as e:
        logger.error(f"OurAirports fetch error: {e} — keeping existing cache")
        return

    airports = []
    reader = csv.DictReader(io.StringIO(resp.text))
    for row in reader:
        if row.get('type') not in ('large_airport', 'medium_airport'):
            continue
        iata = (row.get('iata_code') or '').strip()
        if not iata:
            continue
        try:
            a_lat = float(row['latitude_deg'])
            a_lon = float(row['longitude_deg'])
        except (ValueError, KeyError):
            continue
        try:
            elevation_ft = int(float(row.get('elevation_ft') or 0))
        except ValueError:
            elevation_ft = 0
        airports.append({
            'iata': iata,
            'icao': (row.get('gps_code') or row.get('ident') or '').strip(),
            'name': (row.get('name') or '').strip(),
            'lat':  a_lat,
            'lon':  a_lon,
            'elevation_ft': elevation_ft,
        })

    await redis_client.set(OURAIRPORTS_CACHE_KEY, json.dumps(airports))
    logger.info(f"OurAirports: {len(airports)} large/medium airports cached")


async def _refresh_cities():
    """Download GeoNames cities15000 and store the parsed list in Redis; keep the old one on any failure."""
    logger.info("Refreshing GeoNames cities...")
    try:
        async with httpx.AsyncClient(timeout=60.0, headers={'User-Agent': USER_AGENT}) as client:
            resp = await client.get(geocities.CITIES_URL)
            resp.raise_for_status()
        cities = geocities.parse_cities(geocities.read_zip(resp.content))
    except Exception as e:
        logger.error(f"GeoNames fetch error: {e} - keeping existing cache")
        return
    if not cities:
        logger.error("GeoNames: no cities parsed - keeping existing cache")
        return
    await redis_client.set(CITIES_CACHE_KEY, json.dumps(cities))
    logger.info(f"GeoNames: {len(cities)} cities cached")


async def _background_cities():
    while True:
        await _refresh_cities()
        await asyncio.sleep(CITIES_REFRESH)


async def fetch_cities(lat_key: int, lon_key: int) -> list:
    """Cities near a tile, cached per tile for 7 days like the airports."""
    key = f"skywatch:cities:v1:{lat_key}:{lon_key}"
    raw = await redis_client.get(key)
    if raw:
        return json.loads(raw)
    raw_all = await redis_client.get(CITIES_CACHE_KEY)
    if not raw_all:
        return []
    t_lat, t_lon = tile_center(lat_key, lon_key)
    nearby = geocities.within(json.loads(raw_all), t_lat, t_lon, AIRPORT_FETCH_RADIUS_NM, limit=10_000)
    await redis_client.setex(key, CITIES_TILE_TTL, json.dumps(nearby))
    return nearby


async def _background_ourairports():
    """Refresh OurAirports dataset immediately at startup, then every 24h."""
    while True:
        await _refresh_ourairports()
        await asyncio.sleep(AIRPORT_CACHE_TTL)


async def fetch_airports(lat_key: int, lon_key: int) -> list:
    key = airport_cache_key(lat_key, lon_key)
    raw = await redis_client.get(key)
    if raw:
        return json.loads(raw)

    all_airports = await _load_ourairports()
    if not all_airports:
        return []

    t_lat, t_lon = tile_center(lat_key, lon_key)
    nearby = []
    for a in all_airports:
        if haversine_nm(t_lat, t_lon, a['lat'], a['lon']) <= AIRPORT_FETCH_RADIUS_NM:
            nearby.append(a)

    await redis_client.setex(key, AIRPORT_CACHE_TTL, json.dumps(nearby))
    logger.info(f"Airports for tile {lat_key},{lon_key}: {len(nearby)} within {AIRPORT_FETCH_RADIUS_NM}nm")
    return nearby


# ---------------------------------------------------------------------------
# Geocoding
# ---------------------------------------------------------------------------

async def geocode_address(address: str):
    """Returns (result_or_None, error_code_or_None).

    error_code is 'location_not_found' when the geocoder had no match, or
    'geocoder_unavailable' when the lookup itself failed.
    """
    key = geo_key(address)
    raw = await redis_client.get(key)
    if raw:
        return json.loads(raw), None

    url = "https://nominatim.openstreetmap.org/search"
    params = {'q': address, 'format': 'json', 'limit': 1}
    try:
        async with httpx.AsyncClient(timeout=10.0, headers={'User-Agent': USER_AGENT}) as client:
            response = await client.get(url, params=params)
        if response.status_code != 200:
            logger.warning(f"Geocoding failed for {address!r}: HTTP {response.status_code}")
            return None, 'geocoder_unavailable'
        data = response.json()
        if not data:
            logger.info(f"Geocoding: no match for {address!r}")
            return None, 'location_not_found'
        result = {'lat': float(data[0]['lat']), 'lon': float(data[0]['lon'])}
        await redis_client.setex(key, GEO_CACHE_TTL, json.dumps(result))
        return result, None
    except Exception as e:
        logger.error(f"Geocoding error for {address!r}: {type(e).__name__}: {e}")
        return None, 'geocoder_unavailable'


# ---------------------------------------------------------------------------
# Payload helpers
# ---------------------------------------------------------------------------

def reduce_payload(raw_data: dict, center_lat: float, center_lon: float, show_ground: bool, ac_key: str = 'ac') -> dict:
    ac_list = raw_data.get(ac_key, [])
    processed = []

    for a in ac_list:
        p_lat = a.get('lat')
        p_lon = a.get('lon')
        alt   = a.get('alt_baro')

        if p_lat is None or p_lon is None:
            continue
        if not show_ground and alt == 'ground':
            continue

        dist = haversine_nm(p_lat, p_lon, center_lat, center_lon)
        if dist > FETCH_RADIUS_NM:
            continue

        processed.append({
            'hex':       a.get('hex', ''),
            'flight':    (a.get('flight', '')).strip(),
            'r':         a.get('r', ''),
            't':         a.get('t', ''),
            'cat':       a.get('category'),
            'desc':      a.get('desc', ''),
            'alt_baro':  alt,
            'gs':        a.get('gs'),
            'track':     a.get('track'),
            'baro_rate': a.get('baro_rate', 0),
            'squawk':    a.get('squawk', ''),
            'lat':       p_lat,
            'lon':       p_lon,
            '_dist':     dist,
        })

    processed.sort(key=lambda x: x['_dist'])
    closest = processed[:MAX_CACHE_PLANES]
    for p in closest:
        del p['_dist']

    return {
        'ac':    closest,
        'total': raw_data.get('total', len(processed)),
    }


# ---------------------------------------------------------------------------
# API queue worker
# ---------------------------------------------------------------------------

class ProviderError(Exception):
    pass


async def _call_provider(provider: dict, lat: float, lon: float) -> dict:
    """One upstream call. On failure, puts the provider down for a while and raises ProviderError."""
    name = provider['name']
    url = provider['url'].format(lat=lat, lon=lon, radius=int(FETCH_RADIUS_NM))
    _provider_last_call[name] = time.monotonic()
    t0 = time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=4.0, headers={'User-Agent': USER_AGENT}) as client:
            response = await client.get(url)
        if response.status_code == 429:
            down = float(response.headers.get('Retry-After', provider['cooldown_ms'] / 1000.0))
            await increment_stat(f"rate_limited:{name}")
        elif response.status_code in (401, 403):
            down = PROVIDER_DOWN_AUTH_S
        else:
            down = PROVIDER_DOWN_ERROR_S
        response.raise_for_status()
        raw_data = response.json()
        if not isinstance(raw_data, dict):
            raise ValueError('response is not a JSON object')
    except Exception as e:
        if not isinstance(e, httpx.HTTPStatusError):
            down = PROVIDER_DOWN_ERROR_S
        _provider_down_until[name] = time.monotonic() + down
        await increment_stat(f"errors:{name}")
        reason = f"HTTP {e.response.status_code}" if isinstance(e, httpx.HTTPStatusError) else f"{type(e).__name__}: {e}"
        logger.warning(f"PROVIDER FAILED: {name} {reason}; skipping it for {down:.0f}s")
        raise ProviderError(f"{name}: {reason}") from e
    logger.info(f"API: {name} ac={len(raw_data.get(provider.get('ac_key', 'ac'), []))} elapsed={int((time.monotonic() - t0) * 1000)}ms")
    return raw_data


async def _do_api_call(lat_key: int, lon_key: int, show_ground: bool) -> dict:
    """Try providers in list order; a failing one falls through to the next."""
    lat, lon = tile_center(lat_key, lon_key)
    tried, errors = set(), []
    while True:
        provider = select_provider(exclude=tried)
        if provider is None:
            # An untried provider that is only on its short cooldown is worth waiting for
            waiting = [provider_ready_at(p) for p in _providers
                       if p['name'] not in tried and _provider_down_until.get(p['name'], 0.0) <= time.monotonic()]
            if not waiting:
                break
            await asyncio.sleep(max(0.05, min(waiting) - time.monotonic()))
            continue
        tried.add(provider['name'])
        try:
            raw_data = await _call_provider(provider, lat, lon)
            break
        except ProviderError as e:
            errors.append(str(e))
    if provider is None:
        raise Exception("All providers failed: " + ("; ".join(errors) or "all down"))

    await increment_stat(f"calls:{provider['name']}")
    reduced = reduce_payload(raw_data, lat, lon, show_ground, ac_key=provider.get('ac_key', 'ac'))
    reduced['fetched_at_utc'] = datetime.now(timezone.utc).isoformat()
    reduced['provider'] = provider['name']

    await set_cache(lat_key, lon_key, show_ground, reduced)
    return reduced


async def api_worker():
    while True:
        lat_key, lon_key, show_ground, fut = await api_queue.get()
        inflight_key = (lat_key, lon_key, show_ground)
        try:
            if fut.done():
                continue

            # Another queued entry may have already populated the cache
            cached = await get_from_cache(lat_key, lon_key, show_ground)
            if cached is not None:
                logger.info(f"WORKER CACHE HIT (dedup): {lat_key},{lon_key}")
                if not fut.done():
                    fut.set_result(cached)
                continue

            data = await _do_api_call(lat_key, lon_key, show_ground)
            if not fut.done():
                fut.set_result(data)

        except Exception as e:
            logger.error(f"API worker error for {lat_key},{lon_key}: {type(e).__name__}: {e}")
            await increment_stat('api_errors')
            if not fut.done():
                stale = await get_from_cache(lat_key, lon_key, show_ground)
                fut.set_result(stale)
        finally:
            _inflight.pop(inflight_key, None)
            api_queue.task_done()


# ---------------------------------------------------------------------------
# fetch_planes — cache → deduplicate → queue
# ---------------------------------------------------------------------------

async def fetch_planes(lat: float, lon: float, show_ground: bool):
    lat_key, lon_key = tile_key(lat, lon)
    inflight_key = (lat_key, lon_key, show_ground)

    cached = await get_from_cache(lat_key, lon_key, show_ground)
    if cached is not None:
        logger.info(f"CACHE HIT: {lat_key},{lon_key} ground={show_ground}")
        await increment_stat('cache_hits')
        return cached

    logger.info(f"CACHE MISS: {lat_key},{lon_key} ground={show_ground}")
    await increment_stat('cache_misses')

    # Attach to an already-queued future for the same tile
    if inflight_key in _inflight:
        logger.info(f"IN-FLIGHT HIT: {lat_key},{lon_key}")
        await increment_stat('inflight_hits')
        try:
            return await asyncio.wait_for(asyncio.shield(_inflight[inflight_key]), timeout=QUEUE_TIMEOUT)
        except asyncio.TimeoutError:
            pass
        except Exception:
            pass

    if api_queue.qsize() >= MAX_QUEUE_SIZE:
        logger.warning(f"Queue full, returning stale cache for {lat_key},{lon_key}")
        return cached  # may be None; caller handles it

    loop = asyncio.get_event_loop()
    fut: asyncio.Future = loop.create_future()
    _inflight[inflight_key] = fut
    await api_queue.put((lat_key, lon_key, show_ground, fut))

    try:
        return await asyncio.wait_for(asyncio.shield(fut), timeout=QUEUE_TIMEOUT)
    except asyncio.TimeoutError:
        logger.warning(f"Queue timeout, returning stale cache for {lat_key},{lon_key}")
        stale = await get_from_cache(lat_key, lon_key, show_ground)
        return stale
    except Exception as e:
        logger.error(f"fetch_planes error: {e}")
        stale = await get_from_cache(lat_key, lon_key, show_ground)
        return stale


# ---------------------------------------------------------------------------
# Route lookup: Virtual Radar Server standing data (CC0, refreshed daily), adsbdb.com as fallback
# ---------------------------------------------------------------------------

VRS_URL     = 'https://codeload.github.com/vradarserver/standing-data/tar.gz/refs/heads/main'
VRS_DB      = Path(os.getenv('VRS_DB', '/tmp/vrs-standing-data.sqlite'))
VRS_REFRESH = 24 * 3600
_vrs_db: sqlite3.Connection | None = None


def build_vrs_db(tgz: bytes, path: Path) -> tuple[int, int]:
    """Routes and airports from the standing-data tarball into a fresh SQLite file (nothing extracted to disk)."""
    tmp = path.with_suffix('.tmp')
    tmp.unlink(missing_ok=True)
    con = sqlite3.connect(tmp)
    con.execute('CREATE TABLE routes (callsign TEXT PRIMARY KEY, codes TEXT NOT NULL)')
    con.execute('CREATE TABLE airports (code TEXT PRIMARY KEY, icao TEXT, iata TEXT, name TEXT, '
                'location TEXT, country TEXT, lat REAL, lon REAL)')
    with tarfile.open(fileobj=io.BytesIO(tgz), mode='r:gz') as tf:
        for m in tf:
            parts = m.name.split('/')   # standing-data-main/<routes|airports>/schema-01/X/file.csv
            if not m.isfile() or not m.name.endswith('.csv') or len(parts) < 4 or parts[2] != 'schema-01':
                continue
            rows = csv.DictReader(io.StringIO(tf.extractfile(m).read().decode('utf-8-sig')))
            if parts[1] == 'routes':
                con.executemany('INSERT OR REPLACE INTO routes VALUES (?, ?)',
                                ((r['Callsign'], r['AirportCodes']) for r in rows if r.get('Callsign') and r.get('AirportCodes')))
            elif parts[1] == 'airports':
                def airport(r):
                    try:
                        return (r['Code'], r['ICAO'], r['IATA'], r['Name'], r['Location'], r['CountryISO2'],
                                float(r['Latitude']), float(r['Longitude']))
                    except (KeyError, TypeError, ValueError):
                        return None
                con.executemany('INSERT OR REPLACE INTO airports VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                                (a for a in map(airport, rows) if a))
    con.commit()
    counts = tuple(con.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0] for t in ('routes', 'airports'))
    con.close()
    os.replace(tmp, path)
    return counts


async def _background_vrs():
    global _vrs_db
    while True:
        try:
            async with httpx.AsyncClient(timeout=120.0, follow_redirects=True, headers={'User-Agent': USER_AGENT}) as client:
                resp = await client.get(VRS_URL)
            resp.raise_for_status()
            routes, airports = await asyncio.to_thread(build_vrs_db, resp.content, VRS_DB)
            _vrs_db = sqlite3.connect(f'file:{VRS_DB}?mode=ro', uri=True, check_same_thread=False)
            logger.info(f"VRS standing data loaded: {routes} routes, {airports} airports")
            await asyncio.sleep(VRS_REFRESH)
        except Exception as e:
            logger.warning(f"VRS standing data refresh failed: {type(e).__name__}: {e}; retrying in 1 h")
            await asyncio.sleep(3600)


def vrs_route(callsign: str) -> dict | None:
    """{'airports': [...], 'source': 'vrs'} for every stop of the callsign's route, or None."""
    if _vrs_db is None:
        return None
    row = _vrs_db.execute('SELECT codes FROM routes WHERE callsign = ?', (callsign,)).fetchone()
    if not row:
        return None
    airports = []
    for code in row[0].split('-'):
        a = _vrs_db.execute('SELECT icao, iata, name, location, country, lat, lon FROM airports WHERE code = ?',
                            (code,)).fetchone()
        if not a:
            return None
        icao, iata, name, location, country, lat, lon = a
        airports.append({'icao': icao or code, 'code': iata or icao or code, 'name': name or '',
                         'municipality': location or '', 'country': country or '', 'lat': lat, 'lon': lon})
    return {'airports': airports, 'source': 'vrs'} if len(airports) >= 2 else None


def route_key(callsign: str) -> str:
    return f"skywatch:route2:{callsign.strip().lower()}"   # route2: multi-stop format (VRS), see _route_legs


def _valid_callsign(cs: str) -> bool:
    # Airline callsigns: 2-3 alpha prefix + digits, min 4 chars (e.g. BAW1, EZY42VZ)
    return bool(cs and len(cs) >= 4 and re.match(r'^[A-Z]{2,3}\d', cs))


async def fetch_route(callsign: str) -> tuple[dict | None, bool]:
    """Returns (route_or_None, cache_hit)."""
    callsign = callsign.strip()
    if not callsign or not _valid_callsign(callsign):
        return None, False

    key = route_key(callsign)
    raw = await redis_client.get(key)
    if raw is not None:
        return json.loads(raw), True

    route = vrs_route(callsign)
    if route:
        await redis_client.setex(key, ROUTE_CACHE_TTL, json.dumps(route))
        return route, False

    global _adsbdb_backoff_until
    if time.monotonic() < _adsbdb_backoff_until:
        return None, False

    try:
        async with _route_semaphore:
            async with httpx.AsyncClient(timeout=5.0, headers={'User-Agent': USER_AGENT}) as client:
                resp = await client.get(f'https://api.adsbdb.com/v0/callsign/{callsign}')

        if resp.status_code == 429:
            retry_after = float(resp.headers.get('Retry-After', 60))
            _adsbdb_backoff_until = time.monotonic() + retry_after
            logger.warning(f"adsbdb rate limited, backoff {retry_after}s")
            return None, False

        if resp.status_code == 200:
            data = resp.json().get('response', {}).get('flightroute')
            if data:
                def airport_info(a: dict) -> dict:
                    return {
                        'icao':         a.get('icao_code', ''),
                        'code':         a.get('iata_code') or a.get('icao_code', ''),
                        'name':         a.get('name', ''),
                        'municipality': a.get('municipality', ''),
                        'country':      a.get('country_iso_name', ''),
                        'lat':          a.get('latitude'),
                        'lon':          a.get('longitude'),
                    }
                route = {
                    'airports': [airport_info(data.get('origin') or {}), airport_info(data.get('destination') or {})],
                    'source':   'adsbdb',
                }
                await redis_client.setex(key, ROUTE_CACHE_TTL, json.dumps(route))
                return route, False
        await redis_client.setex(key, ROUTE_CACHE_TTL, json.dumps(None))
        if resp.status_code not in (400, 404, 200, 429):
            logger.warning(f"adsbdb route {callsign}: HTTP {resp.status_code}")
    except Exception as e:
        logger.debug(f"Route fetch error {callsign}: {e}")
    return None, False


ROUTE_MAX_DETOUR_NM   = 100.0   # route data is per callsign; a reused callsign can be on another leg or flight
ROUTE_MAX_DETOUR_FRAC = 0.25    # long-haul flights legitimately stray from the great circle
ROUTE_NEAR_AIRPORT_NM = 30.0    # near an airport the track says little about where the aircraft is going


def _bearing(lat1, lon1, lat2, lon2) -> float:
    p1, p2, dl = math.radians(lat1), math.radians(lat2), math.radians(lon2 - lon1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return math.degrees(math.atan2(y, x)) % 360


def _route_legs(route: dict) -> list:
    aps = route.get('airports') or [route.get('origin'), route.get('destination')]   # old cache format
    return [(a, b) for a, b in zip(aps, aps[1:]) if a and b]


def _pick_leg(plane: dict, route: dict) -> dict | None:
    """The leg of the route the aircraft is on, as {'origin', 'destination'}, or None when its position fits no leg:
    flying origin -> aircraft -> destination would add more than max(100 nm, 25 % of the leg). Among fitting legs,
    one the aircraft is heading towards wins, then the smallest detour. A single leg without coordinates is kept."""
    legs = _route_legs(route)
    try:
        plat, plon = float(plane['lat']), float(plane['lon'])
    except (KeyError, TypeError, ValueError):
        return {'origin': legs[0][0], 'destination': legs[0][1]} if len(legs) == 1 else None
    best = None
    for o, d in legs:
        try:
            olat, olon, dlat, dlon = float(o['lat']), float(o['lon']), float(d['lat']), float(d['lon'])
        except (KeyError, TypeError, ValueError):
            if len(legs) == 1:
                return {'origin': o, 'destination': d}
            continue
        direct = haversine_nm(olat, olon, dlat, dlon)
        to_o, to_d = haversine_nm(olat, olon, plat, plon), haversine_nm(plat, plon, dlat, dlon)
        detour = to_o + to_d - direct
        if detour > max(ROUTE_MAX_DETOUR_NM, ROUTE_MAX_DETOUR_FRAC * direct):
            continue
        away = 0
        track, rate = plane.get('track'), plane.get('baro_rate')
        if min(to_o, to_d) > ROUTE_NEAR_AIRPORT_NM:
            if track is not None:
                diff = abs((_bearing(plat, plon, dlat, dlon) - float(track) + 180) % 360 - 180)
                away = int(diff > 90)
        elif isinstance(rate, (int, float)) and abs(rate) >= 300:
            # at a stop between two legs: climbing starts the next leg, descending ends this one
            away = int((rate > 0) == (to_d < to_o))
        key = (away, detour)
        if best is None or key < best[0]:
            best = (key, {'origin': o, 'destination': d})
    return best[1] if best else None


def _route_progress(plane: dict, route: dict) -> float | None:
    try:
        o = route['origin']
        d = route['destination']
        olat, olon = o['lat'], o['lon']
        dlat, dlon = d['lat'], d['lon']
        plat, plon = plane['lat'], plane['lon']
        total = math.sqrt((dlat - olat) ** 2 + (dlon - olon) ** 2)
        if total < 1e-6:
            return None
        covered = math.sqrt((plat - olat) ** 2 + (plon - olon) ** 2)
        return round(max(0.0, min(1.0, covered / total)), 3)
    except (KeyError, TypeError):
        return None


def _dest_distance_nm(plane: dict, route: dict) -> float | None:
    """Great-circle distance from the aircraft to the destination, from the cached route (no extra fetch)."""
    try:
        d = route['destination']
        return round(haversine_nm(plane['lat'], plane['lon'], float(d['lat']), float(d['lon'])), 1)
    except (KeyError, TypeError, ValueError):
        return None


def _airport_label(airport: dict, route_display: str) -> str:
    if route_display == 'hidden':
        return ''
    if route_display == 'cities':
        city    = (airport.get('municipality', '') or '')[:20].upper()
        country = airport.get('country', '')
        return f"{city} ({country})" if city and country else city or country
    return airport.get('code') or airport.get('icao', '')


async def enrich_with_routes(aircraft: list, route_display: str = 'codes') -> None:
    callsigns = [a.get('flight', '').strip() for a in aircraft]
    if not any(callsigns):
        return

    # Single MGET round-trip for all callsigns
    raw_values = await redis_client.mget(*[route_key(cs) if cs else '' for cs in callsigns])

    routes: list[dict | None] = []
    hits = 0
    fetch_indices: list[int] = []
    for i, (cs, raw) in enumerate(zip(callsigns, raw_values)):
        if not cs:
            routes.append(None)
        elif raw is not None:
            routes.append(json.loads(raw))
            hits += 1
        else:
            routes.append(None)
            fetch_indices.append(i)

    # Fetch only callsigns not yet in Redis
    if fetch_indices:
        fetched = await asyncio.gather(*[fetch_route(callsigns[i]) for i in fetch_indices])
        for i, (route, _) in zip(fetch_indices, fetched):
            routes[i] = route

    resolved = implausible = 0
    for plane, route in zip(aircraft, routes):
        if not route:
            continue
        leg = _pick_leg(plane, route)
        if leg is None:
            # Another flight on this callsign: keep the aircraft, drop route, progress and distance-to-go (ETA)
            implausible += 1
            continue
        route = leg
        origin   = _airport_label(route.get('origin', {}), route_display)
        dest     = _airport_label(route.get('destination', {}), route_display)
        progress = _route_progress(plane, route)
        if origin:
            plane['origin'] = origin
        if dest:
            plane['dest'] = dest
        if progress is not None:
            plane['progress'] = progress
        dest_dist = _dest_distance_nm(plane, route)
        if dest_dist is not None:
            plane['dest_dist_nm'] = dest_dist
        if origin or dest:
            resolved += 1

    total_cs = sum(1 for cs in callsigns if cs)
    logger.info(f"routes: {total_cs} w/ callsign — {hits} cached, {len(fetch_indices)} fetched, {resolved} resolved, {implausible} implausible")


# ---------------------------------------------------------------------------
# HTTP handlers
# ---------------------------------------------------------------------------

ERROR_MESSAGES = {
    'access_denied':        'Access denied',
    'location_not_found':   'Location not found',
    'geocoder_unavailable': 'Address lookup service unavailable',
    'missing_location':     'Missing lat/lon or address',
    'invalid_location':     'Latitude must be -90..90 and longitude -180..180',
    'upstream_unavailable': 'Failed to fetch data',
}


def error_response(code: str, status: int = 200, **extra):
    return jsonify({'error': ERROR_MESSAGES[code], 'error_code': code, **extra}), status


async def _none():
    return None


@app.route('/')
async def get_planes():
    if not check_ip_whitelist():
        return error_response('access_denied', 403)

    lat           = request.args.get('lat', type=float)
    lon           = request.args.get('lon', type=float)
    address       = request.args.get('address', type=str)
    show_ground   = request.args.get('show_ground', 'false').lower() == 'true'
    route_display = request.args.get('route_display', 'codes')
    want_xsection = request.args.get('view') == 'xsection'

    if address:
        address = address.strip()
    if address:
        geo, geo_error = await geocode_address(address)
        if geo_error:
            return error_response(geo_error, address=address)
        lat, lon = geo['lat'], geo['lon']

    if lat is None or lon is None:
        if not address and (request.args.get('lat', '').strip() or request.args.get('lon', '').strip()):
            return error_response('invalid_location')
        return error_response('missing_location')
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return error_response('invalid_location', lat=lat, lon=lon)

    await increment_stat('requests')
    lat_key, lon_key = tile_key(lat, lon)
    raw_data, tile_airports, tile_cities = await asyncio.gather(
        fetch_planes(lat, lon, show_ground),
        fetch_airports(lat_key, lon_key),
        fetch_cities(lat_key, lon_key) if want_xsection else _none(),
    )

    if raw_data:
        # Precision filter aircraft to user's exact location
        user_ac = []
        for p in raw_data.get('ac', []):
            dist = haversine_nm(lat, lon, p['lat'], p['lon'])
            if dist <= RADIUS_NM:
                p['_dist'] = dist
                user_ac.append(p)

        user_ac.sort(key=lambda x: x['_dist'])
        for p in user_ac:
            del p['_dist']

        # Slice to MAX_PLANES for the final response
        data = {
            'ac':    user_ac[:MAX_PLANES],
            'total': len(user_ac),
            'lat':   lat,
            'lon':   lon,
            'provider': raw_data.get('provider'),
            'fetched_at_utc': raw_data.get('fetched_at_utc')
        }

        # Precision filter airports
        data['airports'] = [
            a for a in tile_airports
            if haversine_nm(lat, lon, a['lat'], a['lon']) <= AIRPORT_RADIUS_NM
        ]

        # Field elevation of the nearest airport in range (0 when none), for the cross-section ground strip
        data['field_elev_ft'] = min(
            data['airports'],
            key=lambda a: haversine_nm(lat, lon, a['lat'], a['lon']),
        ).get('elevation_ft', 0) if data['airports'] else 0

        # Cross-section only: nearby towns for the ground strip
        if want_xsection:
            data['cities'] = geocities.within(tile_cities or [], lat, lon, RADIUS_NM)

        await enrich_with_routes(data['ac'], route_display)
        return jsonify({'data': data})

    logger.warning(f"No aircraft data available for {lat},{lon} (upstream failed, no cache)")
    return error_response('upstream_unavailable', lat=lat, lon=lon)


@app.route('/debug/airports')
async def debug_airports():
    lat = request.args.get('lat', type=float, default=34.0)
    lon = request.args.get('lon', type=float, default=-118.0)
    lat_key, lon_key = tile_key(lat, lon)
    airports = await fetch_airports(lat_key, lon_key)
    filtered = [a for a in airports if haversine_nm(lat, lon, a['lat'], a['lon']) <= AIRPORT_RADIUS_NM]
    return jsonify({
        'user': [lat, lon],
        'tile': [lat_key, lon_key],
        'total_in_tile': len(airports),
        'count_near_user': len(filtered),
        'airports': filtered
    })


@app.route('/health')
async def health():
    redis_ok = False
    try:
        await redis_client.ping()
        redis_ok = True
    except Exception:
        pass

    return jsonify({
        'status':       'healthy' if redis_ok else 'degraded',
        'redis':        redis_ok,
        'ip_whitelist': ENABLE_IP_WHITELIST,
        'queue_size':   api_queue.qsize() if api_queue else 0,
        'inflight':     len(_inflight),
    })


# ---------------------------------------------------------------------------
# Startup / background tasks
# ---------------------------------------------------------------------------

async def _background_ip_refresh():
    global TRMNL_IPS
    while True:
        await asyncio.sleep(IP_REFRESH_HOURS * 3600)
        TRMNL_IPS = await fetch_trmnl_ips()
        logger.info(f"Refreshed TRMNL IPs ({len(TRMNL_IPS)} addresses)")


@app.before_serving
async def startup():
    global api_queue, redis_client, TRMNL_IPS, _providers, _route_semaphore

    _providers = _load_providers()
    _route_semaphore = asyncio.Semaphore(5)  # max 5 concurrent adsbdb requests

    redis_client = aioredis.from_url(REDIS_URL, decode_responses=True)
    await redis_client.ping()
    logger.info(f"Redis connected: {REDIS_URL}")

    api_queue = asyncio.Queue()
    for _ in range(3):
        asyncio.ensure_future(api_worker())
    asyncio.ensure_future(_background_ourairports())
    asyncio.ensure_future(_background_cities())
    asyncio.ensure_future(_background_vrs())
    asyncio.ensure_future(_background_stats_logger())

    if not await redis_client.get(STATS_STARTED_AT_KEY):
        await redis_client.set(STATS_STARTED_AT_KEY, datetime.now(timezone.utc).isoformat())

    if ENABLE_IP_WHITELIST:
        TRMNL_IPS = await fetch_trmnl_ips()
        asyncio.ensure_future(_background_ip_refresh())

    logger.info("Startup complete — Hypercorn/Quart ASGI server ready")


@app.after_serving
async def shutdown():
    if redis_client:
        await redis_client.aclose()
