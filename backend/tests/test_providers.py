"""A failing upstream falls through to the next provider and is skipped for a while."""
import asyncio
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app as backend  # noqa: E402

PROVIDERS = [
    {'name': 'a', 'url': 'https://a/{lat}/{lon}/{radius}', 'ac_key': 'ac', 'cooldown_ms': 1000},
    {'name': 'b', 'url': 'https://b/{lat}/{lon}/{radius}', 'ac_key': 'ac', 'cooldown_ms': 1000},
    {'name': 'c', 'url': 'https://c/{lat}/{lon}/{radius}', 'ac_key': 'aircraft', 'cooldown_ms': 1000},
]


def setup(monkeypatch, behaviour):
    calls = []

    def handler(request):
        host = request.url.host
        calls.append(host)
        b = behaviour[host]
        if b == 'timeout':
            raise httpx.ConnectTimeout('slow', request=request)
        if isinstance(b, int):
            return httpx.Response(b, json={'error': 'no'})
        return httpx.Response(200, json={b: [{'lat': 50.5, 'lon': 3.5, 'flight': 'X'}]})

    transport = httpx.MockTransport(handler)
    real = httpx.AsyncClient
    monkeypatch.setattr(backend.httpx, 'AsyncClient', lambda **kw: real(transport=transport, **kw))

    async def noop(*a, **k):
        return None

    monkeypatch.setattr(backend, 'increment_stat', noop)
    monkeypatch.setattr(backend, 'set_cache', noop)
    monkeypatch.setattr(backend, '_providers', PROVIDERS)
    monkeypatch.setattr(backend, '_provider_last_call', {})
    monkeypatch.setattr(backend, '_provider_down_until', {})
    return calls


def fetch():
    return asyncio.run(backend._do_api_call(101, 7, False))


def test_403_falls_through_and_is_skipped_for_an_hour(monkeypatch):
    calls = setup(monkeypatch, {'a': 403, 'b': 'ac', 'c': 'aircraft'})
    assert fetch()['provider'] == 'b' and calls == ['a', 'b']
    left = backend._provider_down_until['a'] - backend.time.monotonic()
    assert 3500 < left <= 3600
    assert backend.select_provider()['name'] != 'a'


def test_timeout_and_5xx_fall_through_to_last(monkeypatch):
    calls = setup(monkeypatch, {'a': 'timeout', 'b': 503, 'c': 'aircraft'})
    out = fetch()
    assert out['provider'] == 'c' and len(out['ac']) == 1 and calls == ['a', 'b', 'c']


def test_all_failing_raises(monkeypatch):
    setup(monkeypatch, {'a': 403, 'b': 500, 'c': 'timeout'})
    try:
        fetch()
    except Exception as e:
        assert 'All providers failed' in str(e) and 'a: HTTP 403' in str(e)
    else:
        raise AssertionError('expected failure')
