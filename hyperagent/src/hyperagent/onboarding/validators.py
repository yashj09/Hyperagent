"""Validation helpers for the onboarding wizard.

Format checks live here (pure functions, easy to unit-test) and so does
the live Hyperliquid pairing check that verifies a given agent key is
actually approved to sign for a given main address.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional


_ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
_PRIVATE_KEY_RE = re.compile(r"^0x[0-9a-fA-F]{64}$")


def is_valid_address(value: str) -> bool:
    return bool(_ADDRESS_RE.match(value.strip()))


def is_valid_private_key(value: str) -> bool:
    return bool(_PRIVATE_KEY_RE.match(value.strip()))


@dataclass
class PairingResult:
    ok: bool
    error: Optional[str] = None


def verify_agent_pairing(
    agent_private_key: str, main_address: str, testnet: bool = True
) -> PairingResult:
    """Confirm the key is an agent wallet approved to sign for main_address.

    Hyperliquid's public userRole request answers this directly: for an
    approved agent it returns the account the agent belongs to.
    """
    try:
        from eth_account import Account
        from hyperliquid.api import API
        from hyperliquid.utils import constants as hl_constants
    except ImportError as exc:
        return PairingResult(False, f"Missing dependency: {exc}")

    try:
        agent_address = Account.from_key(agent_private_key).address
    except Exception:
        # Not echoing the exception: it can quote parts of the key.
        return PairingResult(False, "Invalid private key.")

    if agent_address.lower() == main_address.lower():
        return PairingResult(
            False,
            "This is the private key of your main wallet itself, which can "
            "withdraw funds. Generate an agent wallet and paste its key instead.",
        )

    network = "testnet" if testnet else "mainnet"
    url = (
        hl_constants.TESTNET_API_URL if testnet
        else hl_constants.MAINNET_API_URL
    )
    try:
        reply = API(url, timeout=15).post(
            "/info", {"type": "userRole", "user": agent_address}
        )
        role = reply["role"]
        owner = reply["data"]["user"] if role == "agent" else ""
    except Exception as exc:
        return PairingResult(
            False, f"Could not check the agent on Hyperliquid {network}: {exc}"
        )

    if role == "missing":
        return PairingResult(
            False,
            f"Agent {agent_address} is not approved on {network} "
            "(or its approval expired). Approve it, then try again.",
        )
    if role != "agent":
        return PairingResult(
            False,
            f"This key belongs to a regular account ({agent_address}), not to "
            "an agent wallet. Paste the key shown when you generated the agent.",
        )
    if owner.lower() != main_address.lower():
        return PairingResult(
            False,
            f"This agent is approved for a different account ({owner}), "
            f"not for {main_address}.",
        )
    return PairingResult(True)
