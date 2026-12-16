"""Routes (issue #2): VRS standing data first, the leg the aircraft is on, and nothing when its position fits no leg."""
import asyncio
import io
import json
import sqlite3
import sys
import tarfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app as backend  # noqa: E402

SFO = {'code': 'SFO', 'icao': 'KSFO', 'lat': 37.619, 'lon': -122.375}
DEN = {'code': 'DEN', 'icao': 'KDEN', 'lat': 39.862, 'lon': -104.673}
SAN = {'code': 'SAN', 'icao': 'KSAN', 'lat': 32.734, 'lon': -117.190}
SEA = {'code': 'SEA', 'icao': 'KSEA', 'lat': 47.449, 'lon': -122.309}
FRA = {'code': 'FRA', 'icao': 'EDDF', 'lat': 50.033, 'lon': 8.571}
HND = {'code': 'HND', 'icao': 'RJTT', 'lat': 35.552, 'lon': 139.780}


class FakeRedis:
    def __init__(self, routes):
        self.store = {backend.route_key(cs): json.dumps(r) for cs, r in routes.items()}

    async def mget(self, *keys):
        return [self.store.get(k) for k in keys]


def enrich(monkeypatch, plane, route):
    monkeypatch.setattr(backend, 'redis_client', FakeRedis({plane['flight']: route}))
    asyncio.run(backend.enrich_with_routes([plane]))
    return plane


def test_ual1999_near_ord_with_sfo_den_route_is_dropped(monkeypatch):
    p = enrich(monkeypatch, {'flight': 'UAL1999', 'lat': 41.98, 'lon': -87.90, 'alt_baro': 7500, 'gs': 250},
               {'airports': [SFO, DEN]})
    assert not {'origin', 'dest', 'progress', 'dest_dist_nm'} & set(p)
    assert p['flight'] == 'UAL1999' and p['alt_baro'] == 7500 and p['lat'] == 41.98


def test_aircraft_on_the_route_keeps_it(monkeypatch):
    p = enrich(monkeypatch, {'flight': 'UAL1999', 'lat': 39.2, 'lon': -112.0}, {'airports': [SFO, DEN]})
    assert p['origin'] == 'SFO' and p['dest'] == 'DEN' and 0 < p['progress'] < 1 and p['dest_dist_nm'] > 0


def test_old_cache_format_still_works(monkeypatch):
    p = enrich(monkeypatch, {'flight': 'UAL1999', 'lat': 39.2, 'lon': -112.0}, {'origin': SFO, 'destination': DEN})
    assert p['origin'] == 'SFO' and p['dest'] == 'DEN'


def test_multi_stop_route_shows_the_leg_the_aircraft_is_on(monkeypatch):
    # UAL1302 DEN-SAN-SFO, between San Diego and San Francisco
    p = enrich(monkeypatch, {'flight': 'UAL1302', 'lat': 35.3, 'lon': -120.1, 'track': 315},
               {'airports': [DEN, SAN, SFO]})
    assert (p['origin'], p['dest']) == ('SAN', 'SFO')
    assert abs(p['dest_dist_nm'] - backend.haversine_nm(35.3, -120.1, SFO['lat'], SFO['lon'])) < 1


def test_round_trip_picks_the_leg_by_heading():
    route = {'airports': [SEA, SFO, SEA]}
    south = backend._pick_leg({'lat': 42.5, 'lon': -122.4, 'track': 180}, route)
    north = backend._pick_leg({'lat': 42.5, 'lon': -122.4, 'track': 0}, route)
    assert (south['origin']['code'], south['destination']['code']) == ('SEA', 'SFO')
    assert (north['origin']['code'], north['destination']['code']) == ('SFO', 'SEA')


def test_long_haul_detour_around_closed_airspace_is_kept():
    # FRA -> HND flown south of Russia, over Kazakhstan: ~580 nm off the great circle, under 25 %
    assert backend._pick_leg({'lat': 43.2, 'lon': 76.9}, {'airports': [FRA, HND]})


def test_unknown_coordinates_are_not_judged():
    leg = backend._pick_leg({'lat': 41.98, 'lon': -87.90}, {'airports': [{'code': 'SFO'}, {'code': 'DEN', 'lat': None}]})
    assert leg['origin']['code'] == 'SFO'


def test_vrs_db_built_from_the_tarball(monkeypatch, tmp_path):
    files = {
        'standing-data-main/routes/schema-01/U/UAL-all.csv':
            '﻿Callsign,Code,Number,AirlineCode,AirportCodes\nUAL1999,UAL,1999,UAL,KLAS-KORD\nUAL7,UAL,7,UAL,KLAS-XXXX\n',
        'standing-data-main/airports/schema-01/K/KL.csv':
            '﻿Code,Name,ICAO,IATA,Location,CountryISO2,Latitude,Longitude,AltitudeFeet\n'
            'KLAS,Harry Reid International Airport,KLAS,LAS,Las Vegas,US,36.080101,-115.152,2181\n',
        'standing-data-main/airports/schema-01/K/KO.csv':
            '﻿Code,Name,ICAO,IATA,Location,CountryISO2,Latitude,Longitude,AltitudeFeet\n'
            "KORD,Chicago O'Hare International Airport,KORD,ORD,Chicago,US,41.978600,-87.904800,672\n",
        'standing-data-main/aircraft/schema-01/A/x.csv': 'ignored\n',
    }
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w:gz') as tf:
        for name, text in files.items():
            data = text.encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    db = tmp_path / 'vrs.sqlite'
    assert backend.build_vrs_db(buf.getvalue(), db) == (2, 2)
    monkeypatch.setattr(backend, '_vrs_db', sqlite3.connect(db))
    r = backend.vrs_route('UAL1999')
    assert r['source'] == 'vrs' and [a['code'] for a in r['airports']] == ['LAS', 'ORD']
    assert r['airports'][1]['municipality'] == 'Chicago' and r['airports'][1]['lat'] == 41.9786
    assert backend.vrs_route('UAL7') is None      # unknown airport: no half routes
    assert backend.vrs_route('NOPE1') is None


# ---- helpers for the lookup-order tests --------------------------------------------------------------------------

import httpx  # noqa: E402
import pytest  # noqa: E402


def make_tarball(files: dict) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w:gz') as tf:
        for name, text in files.items():
            data = text.encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


ROUTES_HDR = '﻿Callsign,Code,Number,AirlineCode,AirportCodes\n'
AIRPORTS_HDR = '﻿Code,Name,ICAO,IATA,Location,CountryISO2,Latitude,Longitude,AltitudeFeet\n'
SMALL = {
    'standing-data-main/routes/schema-01/U/UAL-all.csv': ROUTES_HDR + 'UAL1999,UAL,1999,UAL,KLAS-KORD\n',
    'standing-data-main/airports/schema-01/K/K.csv': AIRPORTS_HDR
    + 'KLAS,Harry Reid International Airport,KLAS,LAS,Las Vegas,US,36.080101,-115.152,2181\n'
    + "KORD,Chicago O'Hare International Airport,KORD,ORD,Chicago,US,41.978600,-87.904800,672\n",
}


class StoreRedis:
    def __init__(self):
        self.store = {}

    async def get(self, key):
        return self.store.get(key)

    async def setex(self, key, ttl, value):
        self.store[key] = value

    async def mget(self, *keys):
        return [self.store.get(k) for k in keys]


@pytest.fixture
def vrs(monkeypatch, tmp_path):
    db = tmp_path / 'vrs.sqlite'
    backend.build_vrs_db(make_tarball(SMALL), db)
    monkeypatch.setattr(backend, '_vrs_db', sqlite3.connect(db))
    monkeypatch.setattr(backend, '_adsbdb_backoff_until', 0.0)
    monkeypatch.setattr(backend, '_route_semaphore', asyncio.Semaphore(5))
    red = StoreRedis()
    monkeypatch.setattr(backend, 'redis_client', red)
    return red


def adsbdb_mock(monkeypatch, status=200, origin='SFO', dest='DEN'):
    calls = []

    def handler(request):
        calls.append(str(request.url))
        if status != 200:
            return httpx.Response(status)
        ap = {'SFO': (37.619, -122.375), 'DEN': (39.862, -104.673)}
        mk = lambda c: {'iata_code': c, 'icao_code': 'K' + c, 'name': c, 'municipality': c, 'country_iso_name': 'US',
                        'latitude': ap[c][0], 'longitude': ap[c][1]}
        return httpx.Response(200, json={'response': {'flightroute': {'origin': mk(origin), 'destination': mk(dest)}}})

    real = httpx.AsyncClient
    monkeypatch.setattr(backend.httpx, 'AsyncClient', lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    return calls


# ---- lookup order: cache, VRS, adsbdb ----------------------------------------------------------------------------

def test_vrs_hit_is_used_and_cached_without_calling_adsbdb(monkeypatch, vrs):
    calls = adsbdb_mock(monkeypatch)
    route, hit = asyncio.run(backend.fetch_route('UAL1999'))
    assert not hit and route['source'] == 'vrs' and [a['code'] for a in route['airports']] == ['LAS', 'ORD']
    assert calls == [] and json.loads(vrs.store[backend.route_key('UAL1999')]) == route
    again, hit = asyncio.run(backend.fetch_route('UAL1999'))
    assert hit and again == route


def test_vrs_miss_falls_back_to_adsbdb(monkeypatch, vrs):
    calls = adsbdb_mock(monkeypatch)
    route, _ = asyncio.run(backend.fetch_route('DAL123'))
    assert route['source'] == 'adsbdb' and [a['code'] for a in route['airports']] == ['SFO', 'DEN']
    assert calls == ['https://api.adsbdb.com/v0/callsign/DAL123']


def test_vrs_not_loaded_yet_falls_back_to_adsbdb(monkeypatch, vrs):
    monkeypatch.setattr(backend, '_vrs_db', None)
    calls = adsbdb_mock(monkeypatch)
    route, _ = asyncio.run(backend.fetch_route('UAL1999'))
    assert route['source'] == 'adsbdb' and len(calls) == 1


def test_unknown_everywhere_caches_none(monkeypatch, vrs):
    adsbdb_mock(monkeypatch, status=404)
    route, _ = asyncio.run(backend.fetch_route('DAL123'))
    assert route is None and vrs.store[backend.route_key('DAL123')] == 'null'


def test_invalid_callsign_is_not_looked_up(monkeypatch, vrs):
    calls = adsbdb_mock(monkeypatch)
    assert asyncio.run(backend.fetch_route('N12345')) == (None, False) and calls == []


def test_new_cache_key_ignores_old_entries():
    assert backend.route_key(' UAL1999 ') == 'skywatch:route2:ual1999'


# ---- building the database ---------------------------------------------------------------------------------------

def test_build_skips_bad_rows_and_other_folders(tmp_path):
    files = dict(SMALL)
    files['standing-data-main/routes/schema-01/U/UAL-all.csv'] += 'UAL5,UAL,5,UAL,\n,UAL,6,UAL,KLAS-KORD\n'
    files['standing-data-main/airports/schema-01/K/K.csv'] += 'KBAD,Bad,KBAD,BAD,X,US,notanumber,1,0\n'
    files['standing-data-main/routes/schema-02/U/x.csv'] = ROUTES_HDR + 'UAL8,UAL,8,UAL,KLAS-KORD\n'
    files['standing-data-main/README.md'] = 'not csv'
    assert backend.build_vrs_db(make_tarball(files), tmp_path / 'v.sqlite') == (1, 2)


def test_failed_build_keeps_the_old_database(tmp_path):
    db = tmp_path / 'v.sqlite'
    backend.build_vrs_db(make_tarball(SMALL), db)
    with pytest.raises(Exception):
        backend.build_vrs_db(b'not a tarball', db)
    assert sqlite3.connect(db).execute('SELECT COUNT(*) FROM routes').fetchone()[0] == 1


def test_rebuild_replaces_the_data(tmp_path):
    db = tmp_path / 'v.sqlite'
    backend.build_vrs_db(make_tarball(SMALL), db)
    files = dict(SMALL)
    files['standing-data-main/routes/schema-01/U/UAL-all.csv'] = ROUTES_HDR + 'UAL2,UAL,2,UAL,KORD-KLAS\n'
    backend.build_vrs_db(make_tarball(files), db)
    con = sqlite3.connect(db)
    assert con.execute('SELECT callsign, codes FROM routes').fetchall() == [('UAL2', 'KORD-KLAS')]


def test_background_refresh_loads_and_survives_failure(monkeypatch, tmp_path):
    monkeypatch.setattr(backend, 'VRS_DB', tmp_path / 'v.sqlite')
    monkeypatch.setattr(backend, '_vrs_db', None)
    responses = [httpx.Response(500), httpx.Response(200, content=make_tarball(SMALL))]
    real = httpx.AsyncClient
    monkeypatch.setattr(backend.httpx, 'AsyncClient',
                        lambda **kw: real(transport=httpx.MockTransport(lambda r: responses.pop(0)), **kw))
    sleeps = []

    async def fake_sleep(s):
        sleeps.append(s)
        if len(sleeps) == 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(backend.asyncio, 'sleep', fake_sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(backend._background_vrs())
    assert sleeps == [3600, backend.VRS_REFRESH]          # failure: retry in 1 h; success: next refresh in 24 h
    assert backend.vrs_route('UAL1999')['airports'][0]['code'] == 'LAS'


# ---- choosing the leg --------------------------------------------------------------------------------------------

def leg_codes(leg):
    return (leg['origin']['code'], leg['destination']['code']) if leg else None


def test_detour_limit_is_100_nm_on_short_legs():
    # SFO-DEN is 834 nm: 25 % is 208 nm, so the limit is 208 nm there; a 120 nm hop takes the 100 nm floor
    a, b = {'code': 'A', 'lat': 50.0, 'lon': 4.0}, {'code': 'B', 'lat': 52.0, 'lon': 4.0}
    assert backend._pick_leg({'lat': 51.0, 'lon': 4.0}, {'airports': [a, b]})          # on the line
    assert backend._pick_leg({'lat': 51.0, 'lon': 5.3}, {'airports': [a, b]})          # ~49 nm off: detour < 100
    assert backend._pick_leg({'lat': 51.0, 'lon': 7.0}, {'airports': [a, b]}) is None  # ~113 nm off: detour > 100


def test_detour_limit_scales_with_long_legs():
    assert backend._pick_leg({'lat': 39.2, 'lon': -112.0}, {'airports': [SFO, DEN]})
    far = {'lat': 46.0, 'lon': -113.0}   # Montana, far north of the SFO-DEN line
    direct = backend.haversine_nm(SFO['lat'], SFO['lon'], DEN['lat'], DEN['lon'])
    detour = (backend.haversine_nm(SFO['lat'], SFO['lon'], far['lat'], far['lon'])
              + backend.haversine_nm(far['lat'], far['lon'], DEN['lat'], DEN['lon']) - direct)
    assert detour > 0.25 * direct > 100
    assert backend._pick_leg(far, {'airports': [SFO, DEN]}) is None


def test_near_an_airport_the_track_is_ignored():
    # just after take-off from SEA, still turning: heading north while the leg goes south
    assert leg_codes(backend._pick_leg({'lat': 47.6, 'lon': -122.3, 'track': 0}, {'airports': [SEA, SFO]})) == ('SEA', 'SFO')


def test_single_leg_heading_away_is_still_kept():
    # a go-around or vectors: the only leg that fits is shown even when the track points away
    assert leg_codes(backend._pick_leg({'lat': 39.2, 'lon': -112.0, 'track': 270}, {'airports': [SFO, DEN]})) == ('SFO', 'DEN')


def test_no_position_keeps_only_a_single_leg():
    assert leg_codes(backend._pick_leg({}, {'airports': [SFO, DEN]})) == ('SFO', 'DEN')
    assert backend._pick_leg({}, {'airports': [DEN, SAN, SFO]}) is None


def test_route_with_one_airport_has_no_leg():
    assert backend._pick_leg({'lat': 39.2, 'lon': -112.0}, {'airports': [SFO]}) is None


# ---- what the plugin receives ------------------------------------------------------------------------------------

def test_two_aircraft_on_one_callsign_each_get_their_own_leg(monkeypatch):
    # QFA2 had one A380 leaving London and one landing in Sydney
    LHR = {'code': 'LHR', 'lat': 51.47, 'lon': -0.46}
    SIN = {'code': 'SIN', 'lat': 1.36, 'lon': 103.99}
    SYD = {'code': 'SYD', 'lat': -33.95, 'lon': 151.18}
    monkeypatch.setattr(backend, 'redis_client', FakeRedis({'QFA2': {'airports': [LHR, SIN, SYD]}}))
    london = {'flight': 'QFA2', 'lat': 51.17, 'lon': 0.56, 'track': 92}
    sydney = {'flight': 'QFA2', 'lat': -34.07, 'lon': 151.21, 'track': 348}
    asyncio.run(backend.enrich_with_routes([london, sydney]))
    assert (london['origin'], london['dest']) == ('LHR', 'SIN') and london['progress'] < 0.05
    assert (sydney['origin'], sydney['dest']) == ('SIN', 'SYD') and sydney['dest_dist_nm'] < 10


def test_cities_display_uses_vrs_municipality(monkeypatch, vrs):
    route = backend.vrs_route('UAL1999')
    monkeypatch.setattr(backend, 'redis_client', FakeRedis({'UAL1999': route}))
    p = {'flight': 'UAL1999', 'lat': 39.0, 'lon': -101.0}
    asyncio.run(backend.enrich_with_routes([p], route_display='cities'))
    assert (p['origin'], p['dest']) == ('LAS VEGAS (US)', 'CHICAGO (US)')


def test_hidden_display_sends_progress_but_no_labels(monkeypatch):
    p = {'flight': 'UAL1999', 'lat': 39.2, 'lon': -112.0}
    monkeypatch.setattr(backend, 'redis_client', FakeRedis({'UAL1999': {'airports': [SFO, DEN]}}))
    asyncio.run(backend.enrich_with_routes([p], route_display='hidden'))
    assert 'origin' not in p and 'dest' not in p and 0 < p['progress'] < 1


def test_progress_and_distance_follow_the_chosen_leg(monkeypatch):
    p = enrich(monkeypatch, {'flight': 'UAL1302', 'lat': SAN['lat'], 'lon': SAN['lon'] + 0.01, 'track': 300,
                             'baro_rate': 1500}, {'airports': [DEN, SAN, SFO]})
    assert (p['origin'], p['dest']) == ('SAN', 'SFO') and p['progress'] < 0.05
    assert abs(p['dest_dist_nm'] - backend.haversine_nm(SAN['lat'], SAN['lon'], SFO['lat'], SFO['lon'])) < 2


def test_at_a_stop_climbing_takes_the_next_leg_and_descending_this_one():
    route = {'airports': [DEN, SAN, SFO]}
    near_san = {'lat': SAN['lat'] + 0.1, 'lon': SAN['lon']}
    assert leg_codes(backend._pick_leg({**near_san, 'baro_rate': 1500}, route)) == ('SAN', 'SFO')
    assert leg_codes(backend._pick_leg({**near_san, 'baro_rate': -900}, route)) == ('DEN', 'SAN')


def test_aircraft_without_callsign_or_route_are_untouched(monkeypatch):
    monkeypatch.setattr(backend, 'redis_client', FakeRedis({}))
    a, b = {'flight': '', 'lat': 1, 'lon': 1}, {'flight': 'UAL1999', 'lat': 1, 'lon': 1}

    async def no_route(cs):
        return None, False

    monkeypatch.setattr(backend, 'fetch_route', no_route)
    asyncio.run(backend.enrich_with_routes([a, b]))
    assert a == {'flight': '', 'lat': 1, 'lon': 1} and b == {'flight': 'UAL1999', 'lat': 1, 'lon': 1}
