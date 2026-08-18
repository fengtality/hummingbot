"""AccountRef + normalize_address — the surviving account surface.

The structured store, registry, and onboarding left with the direct lane
(credentials are hummingbot's keystore concern); the canonical identity
model stays and these tests pin it.
"""

import pytest
from hagent.accounts import AccountRef, normalize_address

ADDR = "0x" + "Ab" * 20
SOL_ADDR = "7fEsqLYz3Zr7SNoBn9GnCTHU5V2Ta8DFXECfWQEmYVWk"


def test_normalize_evm_lowercases():
    assert normalize_address(ADDR, "evm") == ADDR.lower()
    assert normalize_address(f"  {ADDR}  ", "evm") == ADDR.lower()


def test_normalize_evm_rejects_non_evm():
    with pytest.raises(ValueError, match="not an EVM address"):
        normalize_address("deadbeef", "evm")
    with pytest.raises(ValueError, match="not an EVM address"):
        normalize_address("0x1234", "evm")


def test_normalize_verbatim_is_case_sensitive():
    assert normalize_address(SOL_ADDR, "verbatim") == SOL_ADDR
    assert normalize_address(f" {SOL_ADDR} ", "verbatim") == SOL_ADDR


def test_normalize_rejects_empty_and_unknown_style():
    with pytest.raises(ValueError, match="empty custody address"):
        normalize_address("   ", "evm")
    with pytest.raises(ValueError, match="unknown address normalization style"):
        normalize_address(ADDR, "checksum")


def test_account_ref_round_trip_and_identity():
    ref = AccountRef(venue_id="hyperliquid", custody_address=ADDR.lower())
    assert AccountRef.from_dict(ref.as_dict()) == ref
    assert str(ref) == f"hyperliquid:{ADDR.lower()}"
    # Hashable: leases/attribution key on it.
    assert len({ref, AccountRef("hyperliquid", ADDR.lower())}) == 1
    assert AccountRef("hyperliquid-testnet", ADDR.lower()) != ref


def test_account_ref_from_dict_missing_key():
    with pytest.raises(ValueError, match="missing key"):
        AccountRef.from_dict({"venue_id": "hyperliquid"})
