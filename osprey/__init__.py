"""
Osprey — acquisition watch for named instruments and commodity specifications.

Two regimes, deliberately distinguished:

  EXACT watches answer a *temporal* question about a fixed item ("is $130 good
  for a TD-3?") from a price distribution the tool accumulates itself.

  SPEC watches answer a *cross-sectional* question about a predicate ("cheapest
  conforming DDR3 SO-DIMM") from a single sweep, ranked on normalised unit cost.

Nothing in the engine knows what any particular product is.  Domain knowledge
lives in TOML profiles (osprey/profiles/, ~/.osprey/profiles/), which declare
attribute extraction, compatibility relations, and package quantity.  Adding a
domain is authoring a file, not editing this package.

Stdlib only.  See README.md for the pipeline, the profile grammar, and the
operating posture.
"""

__version__ = "0.2.1"

from .models import Availability, Candidate, Condition, RawOffer, Watch, WatchKind
from .rank import Economics
from .store import Store

__all__ = [
    "Availability",
    "Candidate",
    "Condition",
    "Economics",
    "RawOffer",
    "Store",
    "Watch",
    "WatchKind",
    "__version__",
]
