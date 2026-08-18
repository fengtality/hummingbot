"""Account identity model.

Only the canonical :class:`AccountRef` identity (venue_id + custody address)
and address normalization live here. The structured account store, venue
registry, and onboarding are gone: exchange credentials are hummingbot's own
keystore concern (``hbot connect``), and an agent's ``account`` field is an
opaque label carried through run records for attribution.
"""

from hagent.accounts.model import AccountRef, normalize_address

__all__ = [
    "AccountRef",
    "normalize_address",
]
