import pytest

from engine import live_feed, variant_engine


@pytest.fixture(autouse=True)
def _clear_process_caches():
    variant_engine._history_cache.clear()
    live_feed._last_tick.clear()
