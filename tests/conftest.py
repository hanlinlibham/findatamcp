"""Keep tests hermetic: the Gangtise bridge is off unless a test turns it on.

Tests that fake ``api.pro.<x>`` expect their fake to answer; with Gangtise
credentials in the environment the bridge would answer first.
test_gangtise_bridge.py re-enables it with a fake client.
"""

import pytest


@pytest.fixture(autouse=True)
def _gangtise_off_by_default(monkeypatch):
    monkeypatch.setenv("FINDATA_GANGTISE", "0")
