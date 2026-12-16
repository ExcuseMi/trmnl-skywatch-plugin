"""Routes that don't fit the aircraft's position are dropped (issue #2), the aircraft itself is kept."""
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app as backend  # noqa: E402

SFO = {'code': 'SFO', 'icao': 'KSFO', 'lat': 37.619, 'lon': -122.375}
DEN = {'code': 'DEN', 'icao': 'KDEN', 'lat': 39.862, 'lon': -104.673}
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
               {'origin': SFO, 'destination': DEN})
    assert not {'origin', 'dest', 'progress', 'dest_dist_nm'} & set(p)
    assert p['flight'] == 'UAL1999' and p['alt_baro'] == 7500 and p['lat'] == 41.98


def test_aircraft_on_the_route_keeps_it(monkeypatch):
    p = enrich(monkeypatch, {'flight': 'UAL1999', 'lat': 39.2, 'lon': -112.0}, {'origin': SFO, 'destination': DEN})
    assert p['origin'] == 'SFO' and p['dest'] == 'DEN' and 0 < p['progress'] < 1 and p['dest_dist_nm'] > 0


def test_long_haul_detour_around_closed_airspace_is_kept():
    # FRA -> HND flown south of Russia, over Kazakhstan: ~580 nm off the great circle, under 25 %
    assert backend._route_plausible({'lat': 43.2, 'lon': 76.9}, {'origin': FRA, 'destination': HND})


def test_unknown_coordinates_are_not_judged():
    assert backend._route_plausible({'lat': 41.98, 'lon': -87.90},
                                    {'origin': {'code': 'SFO'}, 'destination': {'code': 'DEN', 'lat': None}})
