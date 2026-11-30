# BtApiFeed calendar ranges

`BtApiFeed.trading_windows(start, end)` reads a half-open UTC range. A Direct
feed queried without an owner-day closure reports `PARTIAL`: querying each
natural date cannot rule out a later trading day owning an earlier night
session. An empty partial result is not proof that the market is closed.

For a local simulation calendar, callers can supply both `simulation_closure`
(an SDK `SimulationUtcClosure`) and `range_policy` (an SDK
`CalendarRangePolicy`). Both must declare the exact route, venue, kind,
product and contract. The closure identifies its UTC interval, inclusive owner
days, source declarations, night lead and the exact snapshot version and
artifact hashes. The policy declares the scope and maximum advance/spill days.
The declarations must cover the requested interval and agree with the fixed
snapshot; missing data, contradictory bounds, or a changed configuration or
CURRENT yield `UNKNOWN`. `COMPLETE` means complete under the supplied
simulation declaration. The returned `direct_policy` and `closure_assumption`
expose that qualification: source and identity remain unauthenticated and the
result does not bind an account or authorize trading. Obtain these declarations
from the simulation deployment owner; do not derive them from observed rows.

This simulated range capability currently also requires a matching
`bt_api_ctp` distribution, because the SDK's simulation query consumes its
`CalendarSnapshot` contract. Install it explicitly for this capability; it is
not required by an ordinary core backtest or automatically selected by the
`live` extra. If the range reader or its dependency is unavailable, the feed
reports `UNKNOWN` with reason `READ_UNAVAILABLE`. Local development candidates
are not evidence that a matching set has been published.

Gateway uses its existing registered fixed-view policy and does not accept the
Direct-only closure or policy arguments.
