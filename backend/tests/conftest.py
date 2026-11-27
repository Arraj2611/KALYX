"""Shared test setup.

Tests never read `backend/.env`, which holds real broker keys: the settings are pointed at an empty file, and
the two required Zerodha values are replaced with dummies. This has to happen before anything imports `app.config`.

Tests that import the real FastAPI app need `kiteconnect`, the Zerodha SDK, which is only present in the
real runtime. When it is not installed a stand-in module is registered; routing and auth do not use it.
"""

import os
import sys
import types

import pytest

os.environ["KALYX_ENV_FILE"] = os.devnull
os.environ["ZERODHA_API_KEY"] = "test-zerodha-key"
os.environ["ZERODHA_API_SECRET"] = "test-zerodha-secret"

try:
    import kiteconnect  # noqa: F401
except ImportError:
    stub = types.ModuleType("kiteconnect")
    stub.KiteConnect = type("KiteConnect", (), {"__init__": lambda self, *a, **k: None})
    stub.KiteTicker = type("KiteTicker", (), {"__init__": lambda self, *a, **k: None})
    sys.modules["kiteconnect"] = stub


def pytest_addoption(parser):
    parser.addoption("--run-slow", action="store_true", default=False, help="run tests marked slow")


def pytest_configure(config):
    config.addinivalue_line("markers", "drill(id): safety drill id from harness.drills.DRILLS")
    config.addinivalue_line("markers", "slow: slow test, skipped unless --run-slow or KALYX_RUN_SLOW=1")


def pytest_collection_modifyitems(config, items):
    if config.getoption("--run-slow") or os.environ.get("KALYX_RUN_SLOW") == "1":
        return
    skip_slow = pytest.mark.skip(reason="slow: pass --run-slow or set KALYX_RUN_SLOW=1")
    for item in items:
        if item.get_closest_marker("slow"):
            item.add_marker(skip_slow)
