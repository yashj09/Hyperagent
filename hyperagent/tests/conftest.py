"""Test isolation: no real keys, no real state file, no network."""

import os
import socket
import tempfile

_tmp = tempfile.mkdtemp(prefix="hyperagent-tests-")
# Must happen before hyperagent.config is imported: it loads .env on import.
os.environ["HYPERAGENT_ENV_FILE"] = os.path.join(_tmp, "missing.env")
os.environ["HYPERAGENT_STATE_FILE"] = os.path.join(_tmp, "state.json")
for _k in (
    "HL_AGENT_PRIVATE_KEY",
    "HL_MAIN_ADDRESS",
    "TESTNET_PRIVATE_KEY",
    "HYPERAGENT_ENABLED_STRATEGIES",
    "HYPERAGENT_ANTHROPIC_API_KEY",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_PROFILE",
    "ANTHROPIC_BASE_URL",
):
    os.environ.pop(_k, None)

import pytest  # noqa: E402

from hyperagent import config  # noqa: E402

_real_connect = socket.socket.connect


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def guard(self, address):
        if self.family in (socket.AF_INET, socket.AF_INET6) and address[0] not in ("127.0.0.1", "::1"):
            raise RuntimeError(f"test tried to reach the network: {address}")
        return _real_connect(self, address)

    monkeypatch.setattr(socket.socket, "connect", guard)


@pytest.fixture(autouse=True)
def _restore_config():
    """Strategies read and the TUI mutates module globals; undo per test."""
    before = {k: v for k, v in vars(config).items() if k.isupper()}
    yield
    for k, v in before.items():
        setattr(config, k, v)


@pytest.fixture
def enabled_strategies(monkeypatch):
    """Enable classic strategies (and the test stub) for tests that need entries."""
    monkeypatch.setattr(
        config,
        "ENABLED_STRATEGIES",
        (config.KNOWN_STRATEGIES - {"ai_trader"}) | {"stub"},
    )
