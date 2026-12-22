# Project Magoo — Pipeline Production Planner

**Standalone industry planning application for EVE Online**

Stack: Python · Flask · SQLite · SciPy · Jinja2
Status: v1.34.0 built and live (Special Orders — one-off ship orders scheduled into the index runs ahead of the standard lines, each hull with its own blueprint figures, cost and profit, and one build-ahead list of what the date forces; ▶ Update stock and Re-Plan @ Today's $$$ on the open run — every decision held at the run's saved prices until a re-decision previewed in a pop-up; contract sales carry no market fees on the Ledger; the Net Worth tab — a whole-account snapshot on every ESI update, valued at Jita sell, graphed over time, with a jEveAssets history import; planning is its own button and an ESI update never re-plans; the 2026-12-05 review's fixes; Alchemy for Profit — a per-route Never-run grid, a profit tail over the spare reaction slots, and a for-sale hold anchored to ESI installs and settled by observed sales, booked on the Ledger and the Profit tab; the Profit tab counts the hulls ESI shows installed, and the Index Runs list carries the opening Buy total with revenue and profit per run; the Buy tab — purchases recorded from ESI, realized cost at what was paid, one live run per buying cycle; engine, MILP allocation, sizing feedback
loop iterated to convergence, alchemy — landed route comparison,
lag-based costing, capital + structure pricing, Upwell structures /
rigs / components in scope, two-venue buying (Jita vs C-J6 landed) with
landed-price savings, fill pricing for every buy walked over both sell
ladders with venue splitting, fill-aware build-vs-buy, a pricing basis
per market, compressed ore / moon material / gas
sourcing with market depth and a pinned re-solve, T2/T3 invention with a per-pipeline
decryptor / relic-tier comparison, Planning tab (today's-prices Profit +
steady-state Slot Planner), ESI tab with per-corp/-character count
toggles, runs lifecycle with superseded/discard, per-item deficit
ledger, first-run onboarding with a crash-free fresh install, seeded
default settings and a one-click game-data download with live progress
that re-imports itself after an update, full web UI restyled,
accessibility- and audit-hardened, a Ledger tab (sales of pipeline
finals from ESI wallet transactions, orders and contracts, netted by
where each hull sold, cost of goods sold at each sale's own vintage,
unrealized revenue, charts, Top 10s; the ESI update pulls sales and
refreshes prices in one go), an install check that verifies every
planned job against stock on hand, in-flight output and this cycle's
buys and rations what is short (finals by return on cost, intermediates
in proportion) while the freed slots go to jobs that can actually run;
packaged as a Windows desktop
application — portable zip (the only published artifact since v1.24;
the installer is still buildable), native WebView2 window,
shared-client-id PKCE login in the user's own browser, versioned schema
with pre-migration backups, portable zip self-heals the Mark of the Web
on first launch)
Last updated: 2026-12-21

---

## 1. Purpose

Existing EVE industry tools answer *"is this item profitable to build?"* — a
single-item, point-in-time calculation. Magoo answers a different question:
**"what do I buy and which jobs do I start, right now, to keep my production
line running?"**

The user operates a pipelined production system:

- Stockpiles are maintained at *every* stage of a build chain — raw materials,
  each tier of intermediate components, and finished products.
- On each **index run**, every stage is worked simultaneously: raw materials
  are bought, stage-1 intermediates are built from existing raw stock, stage-2
  intermediates from existing stage-1 stock, and so on to the final product.
- Each stage advances one step per run, offset by one from the stage ahead.
- Once primed, every index run yields a batch of finished product *and* refills
  every stage behind it.

Magoo plans each cycle and tracks what the resulting products actually cost.

### Why standalone

The feature was originally scoped as an addition to EVE Isk per Hour (EVE-IPH),
a VB.NET/WinForms application. That was abandoned after measuring the codebase:
116,000 lines across 166 files, of which 32,000 lines are WinForms designer
code across 46 forms, with `frmMain.vb` alone carrying 21,900 lines of event
handlers entangled with business logic. WinForms is Windows-only and cannot be
built or run on Linux, making iteration impossible in this environment, and any
substantial addition would permanently diverge from upstream.

Building standalone in Python removes all of that: the application runs
anywhere, iterates quickly, and owns its own data pipeline.

---

## 2. Feature Specification

1. **Pipeline definition** — Define one or more final products (typically
   ships). The full build chain is derived automatically from blueprint data,
   never hand-entered.

2. **Unified / shared tracking** — Pipelines are not isolated. Where two
   pipelines share an intermediate or raw material, demand is merged into a
   single combined target and deficit. Manufacturing and reaction job slots are
   pooled across all active pipelines.

3. **Derived stockpile targets** — Targets are not set per item. The pipeline
   determines the minimum required at each stage; the user supplies a single
   **global percentage buffer**:

   `target = cycle_need × (1 + buffer%)` — where `cycle_need` is one
   cycle's consumption at the jobs' own rounding (§7 Phase 3.5, user
   ruling 2026-09-09; the merged BOM figure until then).

   The buffer applies to intermediates (raw materials' buffered targets are
   superseded in Phase 7 by just-in-time purchase sizing) — **final
   products of active pipelines target their exact per-run quantity**
   (revised 2026-08-15: the buffer protects the feeder stages, not the
   finished output). Final products **ignore the previous wave**: the line
   advances every cycle, always building the requested quantities —
   finished and in-progress ships from earlier cycles are bound for sale.
   Since v1.29 revision 7 (user ruling 2026-09-29) final jobs STARTED
   inside the current buying cycle are this cycle's wave: the plan sizes
   only the rest of the requested quantity (§7 Phase 4, `installed_qty`).
   Stock and in-progress output still fully count for every intermediate
   and raw material.

4. **ESI-based stock tracking, scoped by system** — Current stock is read from
   ESI assets. A global list of tracked solar systems constrains which assets
   count. Compressed ore, moon ore and gas in those hangars count as the
   raws they reprocess into at the asserted yields, in whole batches
   (never ice — v1.29 revision 6, user ruling 2026-09-28; §7 Phase 1).

5. **Index run output** — Each run produces a concrete action list: what to
   buy, and which jobs to install (blueprint, run count, job count), sized to
   close the gap between current stock and target. **One run per buying
   cycle, re-planned in place** (v1.29 revision 6, user ruling
   2026-09-28; **planning decoupled from the ESI update by the user's
   ruling of 2026-12-04** — "decouple the index run update from the ESI
   update. Make it a separate button on the index run page"): the
   *open run* (`buying.collecting_run_id` — the newest run, while it is
   not executed) is re-planned IN PLACE by its own buttons — on the
   Index Runs list, the open run's Industry Jobs and Buy tabs, and the
   dashboard (`POST /run`; no network, it reads the stored snapshot and
   prices) — and **never by ⟳ Update from ESI**, whose flash names the
   open run as not re-planned. **Two buttons since the user's ruling of
   2026-12-11** ("Instead of re-plan, make it update stock. The other
   button will be Re-Plan @ Todays $$$" — a re-plan before an install
   session flipped routes and build / buy on price moves and listed new
   purchases for a plan already bought for): **▶ Update stock** re-counts
   the open run against the stored ESI snapshot and keeps every DECISION
   — build or buy, the slot allocation, the alchemy routes and the
   for-sale tail — by taking them at the prices the run was last decided
   at (the run's saved price set, §6 `index_run_price_set`), while what
   is still to buy is filled at today's book; it pulls nothing from ESI.
   **Re-Plan @ Today's $$$** decides the run again at today's prices —
   what ▶ Re-plan did — behind a pop-up that first shows what it would
   change (new purchases, purchases no longer needed, the decisions that
   flip, the for-sale alchemy's worth either way); nothing changes until
   Apply. A new run (none open) is always decided at today's prices. In
   the text below "▶ Re-plan" names an in-place re-plan by either
   button. Same `index_run_id` and `run_number`,
   `planned_start` moved to the fetched_at of the ESI snapshot the plan
   read (costing's pre-plan cut — a ▶ Plan from a stored snapshot hours
   old never saw the purchases made since; review 2026-09-28), its
   purchases kept — so every tab reads
   the cycle as it stands. A new run number is created only when no run
   is open, i.e. after Mark executed (its `planned_start` is dated the
   same way — the snapshot's fetched_at, never later than now; pre-release
   review 2026-09-30); an executed run is never re-planned
   (Reopen makes the newest executed run the open run again, and the next
   ▶ Re-plan re-plans it). **No stop rule** (v1.29 revision 7, user
   ruling 2026-09-29 — "the real fix", replacing revision 6's B1
   default): a re-plan is always allowed, the cycle's final jobs
   installing or not,
   because final jobs started inside the current buying cycle are this
   cycle's wave and the plan sizes only the rest. The cycle opens at the
   cut `web._cycle_cut` takes from `buying.buying_windows` — the open
   run's window's lower bound (the last Mark executed, else the run's
   `opened_at`); with no open run, the last Mark executed; with no run
   at all, none (the full wave) — and a job counts when its ESI
   `start_date` is strictly after it (`esi_snapshot.job_starts`, jobs
   delivered since included; §7 Phase 4). A re-plan after the installs
   therefore plans the remainder, and every stage below the final keeps
   its target (the components built now are the next wave's stock). The
   Industry Jobs page lists a final with installs this cycle with an
   `installed N/M` badge, even when nothing of its wave is left to run.
   Known limits (unlikely, not impossible — the cut is the PC clock's
   Mark executed, `start_date` CCP's server clock): finals of the
   executed cycle installed after Mark executed, or within the clock
   skew of it, count as the new cycle's wave, which then under-plans by
   that many (the Profit tab counts them once, on the run whose cycle
   they started in — user ruling 2026-10-24, feature 19); and on the
   first cycle, finals installed before the first ▶ Plan are planned
   again. With the pools the configured ones (R2), a re-plan after the
   installs fill every line still lists a slot-limited final's rest as
   jobs to run now (the Buy-tab side of §11 "Busy lines after the
   installs"); the executed run's Profit tab counts only what ESI shows
   installed. While a live plan is older than the newest
   ESI update — the ordinary state between an update and the next
   ▶ Re-plan since 2026-12-04 (`web._stale_since`) — the Index Runs
   list, the Industry Jobs caption and the Buy tab say the plan counts
   nothing pulled since then (the Buy tab instead of "already off
   Remaining", and it drops the `in transit?` cue).

6. **Job slot constraints** — Plans respect real capacity: the user-entered
   manufacturing and reaction slot pools, taken as they are (v1.29
   revision 6, user ruling 2026-09-28 — running jobs are never subtracted;
   until then the multi-cycle jobs still running past the next index run
   were, per the 2026-08-20 decision). Jobs already installed this cycle
   drop out through stock (their output counts as in progress), so a
   re-plan mid-cycle assumes every configured line is free.

7. **Max run duration** — The user sets the interval until the next index run.
   Because all jobs are installed at once and cannot be restarted mid-cycle,
   this determines how many blueprint runs fit into a single job, and therefore
   how many parallel slots an item requires.

8. **Low stock alerts** — Any buildable stage whose projected post-run stock
   (net of this cycle's planned consumption) would fall short of sustaining
   the *next* run is flagged. Suppressed until the pipeline's first executed
   run (every stage legitimately reads low while priming), and never raised
   for just-in-time raws. The consumption feedback loop (§7) re-sizes
   suppliers to cover the actual planned draw at every tier until the
   deficits converge (2026-08-28), so once the loop converges a surviving
   flag is a genuinely uncoverable shortfall; only the capped
   no-fixed-point case under slot contention (§7) can still leave the
   single-pass era's sizing residue behind.

9. **Profit tracking with vintage costing** — Realized cost is lag-based
   (v1.5): each input of a hull delivered at executed run N is priced from
   the price/fee snapshot of the run its chain depth lags behind, clamped
   during spin-up. A finished product's profit reflects what
   its materials actually cost several runs ago, not today's prices. Since
   v1.29 the snapshot is not the last word: the **purchases ESI matched**
   to the lagged run's buying cycle (feature 20 — wallet buys and accepted
   item exchanges, never typed in) win over its price snapshot inside the
   snapshot loader, so an input bought below the plan's quote costs what
   was paid. The plan's own columns are never rewritten, and a run with
   no purchase lines costs exactly as it did before. (FIFO lot genealogy was the original design; its machinery
   remains as dormant Phase-8 primitives.)

10. **Alchemy (v1.4)** — When reaction slots are left over, cheaper Unrefined
    reaction routes substitute for direct composite reactions: run the
    unrefined formula, manually reprocess its output into the composite plus
    recovered inputs. Route selection is by unit-cost comparison — against
    the direct build for a swap, the landed price for units the plan buys
    (outright, or a split row's market-beaten share); a per-type job cap
    throttles it; it runs in the slots of direct jobs stock cannot start
    this cycle, by the original savings ranking, and never replaces bought
    units this cycle's consumers draw (§7 Phase 6.5; v1.27.1, user rulings
    2026-09-09, 2026-09-11, 2026-09-12). **Alchemy blacklist and alchemy
    for profit (schema 14, 2026-10-30):** a per-route "Never run" grid on
    the Settings page stops a route's jobs of either kind; with Alchemy for
    Profit on, the reaction slots the savings moves leave fill with
    unrefined reactions whose composite SELLS in Jita (hub quote net of
    sales tax, broker fee, SCC and freight-out) for more than the route
    costs, most profitable per slot first — added for sale, never credited
    to a deficit or purchase, under the same per-type cap; the Industry
    Jobs tab lists what to sell. **The for-sale hold (user rulings
    2026-10-31, rebuilt after the review of the same day):** the planner
    remembers the sale pile through a hold per (run, composite) anchored
    to the jobs ESI shows installed — it hides the pile from the
    composite's stock (less whatever is already on the market or in a
    contract), lives while the jobs run and for one full run after they
    deliver, and is released by the observed sales of a delivered pile or
    by a Mark sold with an optional price; the Ledger's Alchemy sales
    section and the executed run's Profit tab book what it earned (§7
    Phase 6.5).

11. **Production blacklist (v1.3)** — Per-category checkboxes plus a per-item
    "buy, don't build" list; blacklisted sub-chains are pruned at expansion.
    Never applies to a pipeline's final product.

12. **Buy-vs-build economics** — An intermediate whose vertically-integrated
    chain cost exceeds its market price is bought instead of built, contended
    or not (2026-08-20/21). Pipeline finals NEVER flip to buy (2026-08-21):
    they pre-allocate their slots ahead of the MILP, their negative paper
    margin surfaces as a badge, and any shortfall stays a flagged unmet
    build — the plan never tells the user to market-buy their own product.

13. **Capital pricing (v1.6)** — Capital-class hulls (capitals, freighters,
    JFs, Orca) are sell-quoted from a structure market (C-J6MT preset or
    custom) with their own fee pair and a fixed per-hull movement cost.

14. **Structures scope (v1.9)** — Upwell structures (category 65), Standup
    rigs / service / weapon modules (category 66) and Structure Components
    (group 536) are first-class pipeline products and chain items: their own
    item class `structures` (CCP's "Structures" rig filter), an Outpost
    Construction skill level, a dedicated Structure Components section on
    the run tabs (built AND bought rows), sub-capital sell pricing with the
    800,000 m³ XL hulls freight-exempt, a region-wide price fallback for raw
    leaves with no hub quote (NPC-seeded goods), and an ESI stock toggle
    that leaves fitted/installed items and anchored structures out.

15. **Two-venue buying (v1.10)** — Every bought input is priced at whichever
    of the Jita hub and the structure market (C-J6MT, the same market that
    sell-quotes capitals) is cheaper **landed** — order price plus that
    venue's flat freight-in on packaged volume. ~~The structure's best price
    is used when it wins, and its sell ladder is judged for depth: a buy is
    flagged *shallow* when fewer units land at or below the Jita landed
    price than the plan buys.~~ **Fill pricing (v1.25, 2026-09-05):** every
    buy is priced by walking BOTH markets' sell ladders together, cheapest
    landed order first (Jita's 300 cheapest orders are stored on every
    refresh; the structure's whole book already was), so a buy may **split**
    across the two markets; units beyond every stored order are priced at
    the last order walked and — unless Jita's stored book was truncated,
    so its real book continues — are **unsourced**: attributed to no
    market and listed in neither Multibuy All block (a group's own list,
    v1.29 revision 8, carries them as part of Remaining); the row is
    badged *N unsourced*
    (ruling 2026-09-05; the word was *shallow* until v1.26.1). That fill is
    the Buy tab's **Ladder** — its unit price is the blended fill
    average, landed — and Multibuy All's per-market blocks list each
    market's share of what is still to buy (a group's own Multibuy, since
    v1.29 revision 8, is one unsplit list); freight splits by the venue quantities in the
    realized profit view. Phase 1's single best-price quote remains the starting point (the
    chain cost's inputs, the alchemy comparison and the Planning tab's
    live views still use it), but since v1.26 the build-vs-buy rule
    judges a buildable intermediate's own buy side at its fill: its cycle
    quantity walks the merged ladder, the units at or below the chain
    cost are bought and the rest built (Phase 6; `market_buy_qty`), and a
    capacity shortfall buys only from rungs that exist. Each market has a
    **pricing basis** (v1.26, in its Settings panel): Ladder (the walk),
    Min Sell Order or Max Buy Order (any quantity at the best order — the
    market becomes one unbounded synthetic rung; no split, no unsourced
    badge). Finals are never compared (their quote is a sell reference).

16. **T2/T3 invention (v1.22)** — Per pipeline whose final is
    invention-capable (its manufacturing blueprint has at least one
    `ref_invention` source), the user
    picks a decryptor, "no decryptor", or off (a plain dropdown — the
    inline nine-option comparison was removed 2026-08-31 as clutter; the
    chosen option's economics show on the save flash and both profit
    views; the run pages carry no invention information — user ruling
    2026-09-01). A **compare** button on each capable row's action edge
    (2026-09-05) opens the **invention comparison window**: every source
    × decryptor option (relic tier × decryptor for T3 — 27 rows; the 9
    decryptor options for T2) costed end to end at today's prices — the
    whole chain re-walked at that option's invented ME, since a
    decryptor's ME modifier moves the materials bill and not just the
    invention line — with chance, runs/ME/TE, invention ISK per unit,
    cost per unit, margin per unit / % / per cycle against the final's
    net proceeds, sorted best margin first, the current choice and the
    best row badged. Fetched into a shared dialog on demand
    (`GET /pipelines/<id>/compare`), so the page GET carries none of it;
    works with invention on, off or stale, and never includes the manual
    BPC cost. Multi-source finals — T3 subsystems/hulls invented
    from relic tiers (Intact/Malfunctioning/Wrecked), and the seven T2
    targets with several T1 sources — add a **source select** beside the
    decryptor; relics are consumed one per attempt (bought like datacores,
    no copy job). Note the hull-batch consequence: an Intact-relic ship
    final builds in whole 20-hull batches (runs-per-BPC is the ship batch
    unit). The
    choice **overrides** the pipeline's runs-per-BPC and the blueprint's
    ME/TE (materialized at config time; §5 Invention, §7 Invention pass).
    Each run persists its invention cost VINTAGE and amortizes the
    computed cost per hull on both profit views (`kind='invention'`
    lines; the manual BPC-cost figure stays for bought copies) — while
    all production and purchasing lives on the **Invention tab** (v1.23):
    a live BPC stockpile workbench that targets
    `ceil(one cycle's copies × the T1/T2 BPC Stockpile Overbuild
    settings)` (default 400%, range 100–1000%), netted against BPCs on
    hand (ESI-counted; T1 copies = stack minus the BPO) and in-flight
    lab jobs, and lists the datacores/decryptors/relics to buy (with
    Multibuy) plus the copy jobs to install — recomputed from current
    stock on every load, never persisted. Lab jobs consume no slot pool.

17. **Compressed sourcing (v1.25)** — Behind three Settings toggles (one
    each for minerals, moon materials and gas), the plan's raw mineral
    (group 18), moon material (427) and gas (711) purchases are re-sourced from **compressed
    ore, compressed moon ore and compressed gas** wherever that is cheaper
    landed, reprocessed at two user-asserted pure yields (refinery yield
    for ore and moon ore, decompression yield for gas) less an explicit
    reprocessing tax on every output's value (ore and moon ore only —
    gas decompression is untaxed, v1.25.1). Market
    **depth** is walked, not guessed: the price refresh persists the Jita
    4-4 sell **ladder** for every candidate, and each candidate is costed
    by filling the quantity it would take (the structure market's ladder
    competes too when that comparison is on). One LP over every ladder
    rung decides the mix; chosen types round up to whole reprocessing
    batches (100 units for ore and moon ore, 1 for gas) and stand only if
    strictly cheaper than the raws they cover. Surplus outputs are
    leftover stock and worth nothing in the decision; compressed items
    already in the hangar are not re-sourced — since v1.29 revision 6
    (2026-09-28) they count as the raws they reprocess into, on hand
    before the pass runs (feature 4). All of it surfaces on the **Buy
    tab** (feature 20; since 2026-09-24 it is the only page that talks
    about buying): a covered raw is one row at its whole demand, badged
    and naming the ores behind it, while the compressed buy itself is a line of Multibuy All alone,
    with the "After buying — reprocess" checklist (v1.29 revision 8,
    2026-09-29: no group renders it; what ESI matched to it is in the
    Purchased totals and the Purchases section),
    and the header badge carries the landed saving. Realized costing
    prices a covered raw at its blended landed cost — re-blended from what
    the ores actually cost once purchases of them are matched to the run
    (since v1.29 the engine persists the allocation shares and landed
    totals the pass used, so the re-blend is the engine's own arithmetic,
    not a reconstruction of it) and re-normalised onto the raws that
    stayed on the ore's route when one of them is bought direct instead
    (2026-09-24).
    Ice products are out of scope. Requires an SDE
    download made since v1.25 (`ref_compressible`, `ref_type.portion_size`).

18. **Ledger (v1.27.0, 2026-09-07)** — what the pipeline finals actually
    sold for. Every "⟳ Update from ESI" runs a second, independently
    guarded step after the snapshot (and, since the same day's user
    request, the price refresh as a third, and since v1.29 purchase
    matching for the Buy tab — the re-plan of the open run that revision
    6 put between them left the update on 2026-12-04 (feature 5) — one button keeps the quotes,
    undercut verdicts and contract splits current; the Planning tab's
    profit view keeps a prices-only button, the dashboard does not —
    user ruling 2026-09-11): for each character and corporation
    with **Count sales** on (ESI tab; default on), the owner's SELL
    market orders (open + 90-day history), wallet SALE transactions
    (corporations per wallet division) and ISSUED contracts with their
    items are read and persisted under their global ESI ids — every type,
    sell side only, never deleted — so history outlives ESI's windows.
    The **Ledger** tab reads them for the finals of every pipeline (active
    or not) over a calendar-aligned UTC window (a *Show* drop-down since
    2026-12-05, the Net Worth tab's: 1 day / 7 days / 30 days / 1 year /
    All, 1 year the default since the user's ruling of 2026-12-06 — it
    was All; a bookmarked 90 still works) — except
    **1 day, which is the last 24 hours to the second** (review
    2026-12-05, as on the Net Worth tab; day-aligned it was "since
    midnight UTC", one hour of sales at 01:00 UTC), its charts drawn as
    one bar per UTC date the 24 hours touch (normally two, said in the
    chart caption):
    **wallet transactions are the units-sold truth** (order history only
    explains outcomes — filled / partial / expired / cancelled — and is
    never summed; no fallback when a wallet feed is degraded); a finished,
    priced item-exchange contract holding only finals credits its whole
    price to them (pro rata by cached quote, equal per unit with an
    *estimated split* badge without quotes); a contract that bundles other
    items (*mixed*) or asks for items back (*swap*) counts its hulls as
    units only; sales to the user's own characters or corporations
    (*internal*) and unpriced contracts are listed, never counted;
    auctions are not read at all (their winning bid is not in ESI). **Net** deducts estimated fees by **where the hull sold**
    (`costing.net_proceeds_at_venue` on the sale's ESI location): an NPC
    station pays the high-sec hub fee pair, the SCC surcharge and
    freight-out per m³; a structure pays the null-sec market fee pair, the
    SCC surcharge and the structure leg per m³; capital-class hulls take
    the flat movement cost at either venue (they fly themselves) and the
    freight-exempt XL hulls pay no per-m³ term; the undercut badge on an
    open order compares with the book the order sits in (Jita for an NPC
    station, the structure cache for the configured market, no verdict
    elsewhere); an item-exchange contract pays **no market fees** (no
    broker fee, sales tax or SCC — user ruling 2026-12-11): only the
    movement term comes off its price, and one without a location takes
    the Planning tab's class movement. The **cost basis** of a sale is `costing.hull_cost`
    on the latest run executed on or before the sale (v1.27.1, user
    ruling 2026-09-09 — `ledger.CostVintages`; every sale took the
    latest executed run until then), so executing a new run never
    re-costs an earlier sale. A run planned before any price pull totals
    zero, sets no basis and is passed over for the priced one before it;
    a sale made before ANY priced run had been executed takes the
    earliest priced run (*pre-history* badge), and where the latest
    executed run prices nothing the row badges *latest unpriced* while
    its sales keep their own vintages (review 2026-09-09/10). The unsold
    listings and the products table's cost-per-unit column read the
    latest executed run; estimated profit = net − units × cost, margin = profit ÷
    cost. The page: the header strip (user ruling 2026-09-08) — **Revenue ·
    Cost of goods sold · Net income · Margin · Unrealized revenue · Units
    sold · Contracts closed** plus the *N without cost basis* / *K
    contracts not priced* badges, where net income = net proceeds − cost
    of goods sold over the products with a basis, margin = net income ÷
    cost of goods sold, and **unrealized revenue** = what the open sell
    orders (units remaining at the listed price) and outstanding
    item-exchange contracts (at their attributed price) are listed for —
    gross like Revenue: no fees, no cost basis, every product; a plain
    figure, never coloured (user ruling 2026-09-12, unrealized profit
    before) — hangar stock excluded, not bound by the window
    (`ledger.unrealized`); three
    server-rendered SVG charts (revenue & net income per bucket, units
    sold market-over-contract, cumulative net income), Top 10 by margin /
    quantity / net income, the
    products table (with the run each cost basis comes from), open sell
    orders with an *undercut* badge against the cached sell quote (never
    under the Max Buy basis), open contracts, the per-sale ledger (net and
    estimated profit per row) and order history, plus a *partial data*
    panel: one re-login line per character lacking scopes (naming the
    feeds it affects), every current owner × feed that lacks a role, was
    rate-limited, errored or was skipped, owners switched off that still
    have sales in the window, and the contracts ESI gave no items for. Count sales is honoured at read time too
    (rows keep accruing). Needs four new scopes on the app registration
    and a re-login per character (the ESI tab badges *re-login needed*).
    Since v1.29 the same pull also keeps the BUY side — wallet buys and
    the item exchanges the pool accepted, in their own tables — for the
    Buy tab (feature 20), under a sibling **Count buys** toggle and with
    no new scope; the Ledger's own tables and queries are unchanged (the
    alchemy for-sale hold's settlement reads them too, after the pull —
    feature 10 — and the Ledger renders its matches in a section of its
    own, apart from the finals' figures). An
    owner with Count sales off but Count buys on still has its wallet and
    contracts read, so a gap there is noted as purchases possibly missing
    from the Buy tab, not sales (review 2026-09-28).

19. **Install check (v1.27.1, 2026-09-09)** — every planned run verifies
    that this cycle's jobs can actually be INSTALLED from what is there:
    each job's inputs are available at stock on hand (since v1.29
    revision 6 including what hangar compressed ore reprocesses into —
    startable once it is reprocessed) + in-flight output +
    this cycle's purchases (the Buy list is bought before the installs; a
    compressed-covered raw counts its reprocessed share) — never this
    cycle's own build output, which delivers next cycle (that one-cycle
    lag IS the pipeline), nor the alchemy route's composite. Where an
    input's planned draw exceeds that, the run is *short on stock* and the
    installs are rationed: **pipeline finals first, highest return on
    cost first** (net proceeds after sell fees − chain cost, over chain
    cost, at plan-time prices — each final's Planning / Ledger sell
    quote, so a capital hull is judged at the structure market; unpriced
    last), each taking the most runs
    its remaining inputs feed; then **intermediates in proportion** —
    every consumer of a scarce input installs the same share of its
    planned runs (max-min fair: a consumer bound tighter by another
    input leaves its share to its siblings, and nothing is cut for an
    input it never uses), floored to whole runs, re-checked at the
    game's per-job rounding, then topped back up while runs still fit.
    A short item installs the way Phase 7 sizes it (user ruling
    2026-09-09): an **intermediate as uniform jobs with the per-job count
    rounded up when the inputs allow**, else the largest uniform count
    that fits; an **exact-quantity ship or a saturating reaction as full
    jobs at the plan's runs per job plus one last job with the
    remainder** (whole-copy rounding set aside) — and the draw is judged
    at that packing. On the Industry Jobs tab the **job tables show the jobs to
    run now** (Runs/job with "· last N" on the remainder job, Jobs, Build
    qty; the plan's own figures in the tooltips; a `short` badge naming
    the binding input — no separate column, user ruling), the section
    stats and the Mfg / Reaction slots stats count those jobs ("· plan
    N" beside them where stock feeds fewer), and a *short on stock*
    panel lists the finals in install order with their return, and each
    short input's planned draw, availability (on hand + in jobs + bought
    + compressed-covered), shortfall and the cut jobs that eat it.
    Advisory: the plan's sizing, slots and buys stand underneath — the
    Buy list is unchanged and the Stockpile tab keeps the plan; the run does
    not re-plan around the shortage (§7 Phase 7.6). One thing does feed
    back (user ruling 2026-09-09): a slot held by a job stock cannot
    start is a free slot, so Phase 6 hands such slots — in savings order
    — to the contenders the pool starved whose inputs ARE there, and
    Phase 6.5 lets alchemy run in them (ranked by savings as ever). The
    starved jobs stay listed — they wait for stock — so a pool's planned
    jobs may exceed it; its startable jobs never do (the slots stat shows
    both). Once the run is
    executed, its **Profit tab counts the hulls the cycle actually
    installed** (user ruling 2026-10-24; until then the install check's
    startable figure, which assumed the plan's buys arrived): the final
    jobs ESI shows STARTED inside the run's buying cycle — the `(lo, hi]`
    window its purchases are filed under (`buying.run_window`) — read
    from the durable `industry_job` record (schema 13, §6) that every ESI
    update upserts, active / paused / ready / delivered jobs counting and
    cancelled / reverted never; this pipeline's share pro rata where
    another pipeline consumes the final, rounded up, and NOT capped at
    the plan's count (a whole-copy batch of 10 against 8 requested, or
    jobs the user added, are 10 hulls). Units and the cycle totals count
    that figure (a `short` badge and the plan's count in the tooltip
    where fewer were installed; the plan's count in the tooltip alone
    where more), the per-hull cost unchanged — and that per-hull cost
    stays the **Ledger's cost basis** whether or not the cycle installed
    a hull (user rulings 2026-09-09). The figure is as of the last ESI
    update (the tooltips say so): jobs installed after it and before
    Mark executed are counted once the next update records them. Where
    the logged pulls do not cover the run's whole cycle
    (`store.jobs_covered`, §6 `industry_job_pull`: a run executed before
    the record existed whose cycle the first pull's 90-day history did
    not reach in full, a cycle straddling an idle gap longer than the
    history, a run executed after the last pull) the tab keeps the plan's
    started figure and says so.

20. **Buy tab (v1.29, user rulings 2026-09-23, 2026-09-24, 2026-09-28
    and 2026-09-29)** — what this cycle requires, what is on hand, what is
    left to buy and what was purchased, and realized cost priced at what was
    actually PAID rather than the plan's estimate. It is one of four run
    sub-tabs, renamed for what each page is about: **Industry Jobs | Buy |
    Stockpile | Profit** (the `?view=` keys and every route keep the old
    words `plan` / `buy` / `chain` / `profit`). **Purchasing lives here and
    nowhere else**: the Industry Jobs tab is jobs and stock only — no Buy
    section, no Multibuy, no "structure components bought" sub-table, no
    Compressed sourcing section. It keeps the wallet facts (the Buy total
    stat and its "exceeds wallets" badge) and the deficit-breakdown
    dialog, which the Buy tab now shares, so a bought-only row still
    answers "why this quantity".
    **Purchases come from ESI, never from the page** (revision 3, user
    rulings 2026-09-28): no forms, no option columns, no click-to-record,
    no hand entry. The Ledger's sales pull (feature 18) already read every
    owner's wallet transactions and contracts; it now also keeps the
    wallet BUY transactions and the item exchanges the pool ACCEPTED
    (`buy_transaction`, `buy_contract` / `buy_contract_item`, §6), and
    `buying.assign_purchases` derives each run's `run_purchase` lines from
    them. It runs as a step of ⟳ Update from ESI (after
    the price step, so contract reference prices come from this refresh;
    since 2026-12-04 the update does not re-plan, so conversions and
    contract k read the open run's plan as it stands until ▶ Re-plan,
    which matches again; also when ESI is down — it reads only local rows);
    after every action that
    moves a buying window or changes whose buys count — planning a run
    (a new run takes the lines of the cycle it opens; a re-plan in place
    keeps them), discarding a run,
    marking a run executed or reopening it, flipping a Count buys toggle,
    removing a character; after saving Settings (revision 4: the venue
    rule, the unplanned-ore conversion and the live inbound rates read
    them — executed runs keep their frozen conversions and the structure
    market they were planned against); and on a Buy tab view of a run that holds no
    derived lines while any purchase is stored, but only when the pass's
    inputs changed since the last successful pass (a safety net after a
    failed pass or a restart, never a write on every view — review
    2026-09-28). Its summary line joins the refresh flash, and a failure
    never breaks the calling request. A per-owner **Count buys** toggle on the ESI tab (a sibling
    of Count sales, default on) decides whether an owner's purchases
    count. Like Count sales it is honoured at READ time: buys are always
    stored, and the wallet and contract feeds are read while either toggle
    is on, so switching it back on loses nothing.
    **A purchase belongs to a buying cycle, not a plan.** An executed run
    collects the purchases dated in (the previous executed run's
    `completed_at`, its own `completed_at`]; the newest run, while it is
    still a plan, collects everything after the last executed run's
    `completed_at`; with no executed run before it, a window opens when
    the run was first planned — `COALESCE(index_run.opened_at,
    planned_start)` (revision 6: `planned_start` moves on every re-plan in
    place, `opened_at` never does, so re-planning never empties the
    cycle's first window). A superseded (legacy) plan collects nothing — its
    tab says which run the purchases went to and reads none of its old
    lines, even ones no pass has cleared yet — and each purchase is on one
    run only. Bounds compare as parsed UTC timestamps (SQLite's
    `YYYY-MM-DD HH:MM:SS` against ESI's `…Z`). A late pull may still add a
    purchase dated inside an executed run's closed window (the window is a
    date bound, not a freeze), which reprices later runs' lagged inputs on
    the next read; the tab says so on an executed run. Reopen /
    re-execute moves the bound. Since revision 6 a re-plan is in place,
    so the open run keeps the whole cycle's purchases; a superseded run
    arises only from runs planned before it (or rows built by hand), and
    a new run is made only after Mark executed, when its window starts
    at that `completed_at`.
    **Where it was bought sets the freight** (revision 4, user ruling
    2026-09-28, superseding revision 3's "NPC station → Jita, Upwell
    structure → structure market, none → Jita"): only the price region's
    hub station (Jita 4-4) is Jita and only the configured structure
    market (`settings.structure_market()`) is the structure market; ANY
    other location — another NPC station, another structure (a corp
    Sotiyo in C-J6MT included: "C-J" is the market's structure id, not
    its system), a contract handed over elsewhere, or no location — is
    **elsewhere** (venue `other`), hauled at the new Settings rate
    **Default Inbound Freight** (`freight_in_default_isk_per_m3`, default
    0: until it is set, a purchase elsewhere carries no freight — which
    changes the revision-3 costing of wallet buys at other stations and
    structures, then charged the Jita / structure rate). The rule is
    `buying.purchase_venue(location_id, settings)`; `costing.sale_venue`
    stays the Ledger's rule for SALES. Every leg hauls at the RUN's
    persisted rates (`index_run.freight_in_default_isk_per_m3` joins the
    two existing ones; runs planned before it fall back to the live
    setting). An EXECUTED run also classes its purchases against the
    structure market it was planned against (`index_run.structure_market_id`,
    review 2026-09-28), so pointing Settings at another structure never
    moves that run's buys at the old one onto the default rate (or out of
    its Null Sec Market Share); the open run, and a run planned before the
    column, follow the live setting. Two readings are the implementer's,
    **pending the user's confirmation** (contract A4 / A17, see §11): the
    user's request named contracts, and the rate applies to every
    purchase, since it is about where the goods sit, not how they were
    bought; and "C-J" is the market's structure id, not the C-J6MT
    system. **Any bought compressed ore covers the raws it yields**
    (revision 4, user ruling 2026-09-28): the user buys whatever ore a
    seller has, so a purchase of a compressed ore / moon ore / gas the
    plan did NOT choose (no `index_run_item` row for it with
    `compressed_outputs`) is not left outside the plan. The matcher
    replaces its line with one `delivered` line per raw it reprocesses
    into (`run_purchase.via_type_id` = the ore): whole batches only
    (`units // portion_size`), outputs `CompressedSource.batch_output` at
    the asserted ore / gas yield, and the ore's LANDED ISK — price × the
    converted units + its venue freight at the run's rates + the refining
    tax on the outputs' value (ore only; gas is untaxed) — spread over the
    raws by their landed plan value (the run's `ladder_landed_unit`, else
    the reference price + Jita freight; by units when nothing is priced).
    `delivered` because the freight and tax are inside the price. The
    units short of a whole batch stay an ore line, outside the plan. So
    the raws' Purchased and realized cost take the ore in with no reader
    changed (while the ore sits unrefined in a tracked hangar, the plan
    counts it as those raws on hand anyway — revision 6, feature 4). Plan-chosen ores keep their revision-3
    path (ore lines re-blended through `compressed_alloc`), bought surplus
    included, and are never converted. Never converted either: ice (a
    compressed source with no output in `COMPRESSED_SOURCE_GROUPS` — out
    of scope, not refined at the ore yield), a kind whose yield is 0, a
    record under one batch; the compressed Settings toggles do not gate
    it. Conversion is per purchase RECORD, not per hangar stack (a
    contract's items of one ore are pooled first), so a record
    under-converts by less than one batch — at most one unit per output —
    and a record below one batch stays wholly outside the plan; accepted,
    because the freeze and the annotation work per record. An output the
    run does not hold (Mexallon from an ore on a run that buys none) is
    written too and counted outside the plan, its ISK uncosted. On an
    EXECUTED run a record's conversion is frozen once written: the stored
    via lines are re-emitted verbatim (a contract's only while its k is
    unchanged), so a later yield, tax, rate or price change never reprices
    history; the newest plan, a record new to the run and lines written
    before revision 4 compute fresh. The conversion is also kept apart
    from the lines (`run_purchase_refine`, review 2026-09-28): a record
    the pass stops costing for a while — Count buys off, a character
    removed and re-added — loses its lines, and gets the SAME conversion
    back when it counts again rather than one at that day's settings.
    Reopening a run drops its frozen conversions (it re-derives, as
    before). Via lines are dated like any other line since revision 6
    (`costing._pre_plan` is a pure date test; revision 4 made them always
    post-plan). **A bought contract's price is spread over what it
    delivered**: P = price − reward, `k = P / Σ p_i q_i` over the received
    items at reference price p_i (the cached Jita sell quote, else CCP's
    adjusted price; a blueprint copy is never priced, its adjusted price
    being the original's), each item recorded at `k × p_i` — exactly P in
    total — and an item with no reference price at 0 with the contract
    badged *unpriced*. The allocation is frozen on the contract once every
    received item that can be priced is — a blueprint copy never can, so
    it counts as 0 for the freeze (still badged): a kit of a BPC and
    minerals would otherwise re-split its price by the live quote ratio on
    every pass and move an executed run's cost with the market (review
    2026-09-28). Listed under Purchases with the reason and never costed:
    an **internal** transfer (a wallet buy from one of the pool's own
    characters or corporations, or a contract issued by one of its
    characters or ON BEHALF of one of its corporations — ESI's
    `for_corporation` — so the alt that buys at Jita and contracts the
    goods to the main at 0 ISK is not recorded twice; a corpmate outside
    the pool selling personally carries our corporation's id as ESI's
    `issuer_corporation_id` too, and is a real purchase), a **swap** (the pool
    also gave items, or price − reward ≤ 0), a contract with **no
    reference price** for any received item, an owner with Count buys off.
    **The page** (R8; columns and figures as ruled in revision 6, user
    rulings 2026-09-28). The open run is re-planned in place (feature 5), so the
    page **subtracts nothing from the plan**: what was bought and reached
    a tracked system is on hand at the next ESI update, and the next
    ▶ Re-plan nets it (until then the page says the plan is behind that
    update — user ruling 2026-12-04). The **header strip** reads
    **Required · On Hand · Remaining · Purchased**: Required, On Hand and
    Remaining as ISK at the plan's own landed ladder price (On Hand capped
    at each row's Required, its title giving the units on hand beyond it,
    so the strip reads Required − On Hand ≈ Remaining), Purchased as the
    LANDED ISK of the purchases matched to plan rows and compressed ores
    (price + this run's inbound freight), with rows purchased / rows. Then
    the badges that describe the buy list: unpriced (its units count 0 ISK
    in Required, On Hand and Remaining) / via structure / split /
    unsourced / via compressed / *N units outside the plan* / *N unpriced
    contract items* / *unallocated* (the ISK of a compressed buy whose
    outputs the plan valued at zero, so it allocated that cost to no raw).
    Then **Multibuy All**: one Jita block and one structure block of the
    plan's buy list across the groups, and a collapsed reprocess checklist
    for the ores it lists. Then **Input Materials** (revision 8, user
    ruling R3 2026-09-29: "the item group shall stay collapse under a
    main header of Input Materials"): ONE top-level section, open by
    default (`data-key="buy:inputs"`), headed by the group count and
    what remains at the ladder, wrapping the groups by material family
    (Minerals · Moon Materials · Gas · Planetary Industry · Fuel Blocks,
    then every other group name alphabetically). Each group is a nested
    `h3.subhead` section that starts COLLAPSED (`data-default="closed"`,
    keyed `buy:inputs:<label>`), its summary carrying the row count and
    the same four subtotals so a closed group still reads. base.html's
    section-state script stores "open" or "closed" on every toggle, as it
    always did; on load only the value that differs from a section's
    default takes effect — "closed" for a default-open section (every
    other page, unchanged), "open" for a `data-default="closed"` one. Each row reads **Item · Required · On Hand ·
    Remaining · Purchased · Ladder · Δ**:
    - **Required** (`web._required_of`) — what this cycle's plan needs of
      the item in total: `deficit_qty + on_hand_qty + in_progress_qty`
      while `deficit_qty > 0`, else `target_stock_qty`. For a raw bought
      just in time that is its target — the allocated jobs' planned
      consumption plus the purchase margin (not `cycle_need_qty`, which
      the title quotes as the steady cycle need); for a buildable it is
      target stock plus this cycle's draw, the Stockpile's deficit basis
      (the identity its deficit dialog inverts). NULLs read 0. A row the
      pipelines BUY while a special order builds its own hulls on it
      (`order_std_bought`) reads `target_stock_qty + order_qty` — the
      pipelines' just-in-time need plus the order's hulls; its Required
      ISK leaves out only the order's hulls still to build.
    - **On Hand** = `on_hand_qty + in_progress_qty` — the stock the plan
      counted. `on_hand_qty` already includes what hangar compressed ore
      reprocesses into (`on_hand_from_ore_qty`, feature 4), so the
      deficit dialog's and the install panel's identities hold unchanged;
      the title breaks it out as hangar (`on_hand_qty −
      on_hand_from_ore_qty`) + from hangar compressed ore + in jobs (with
      alchemy's expected credit from unrefined stock named inside it),
      as of the ESI update the plan read (`web._plan_snapshot_cut`: the
      newest retained snapshot fetched at or before `planned_start` —
      exact after an update-time re-plan; the run stores no snapshot
      time, so when snapshots have been pruned past it the title says
      "no longer kept" and quotes `planned_start`).
    - **Remaining** = `recommended_buy_qty + compressed_covered_qty` —
      the plan's buy, floored at 0, purchases never taken off it; its
      title splits direct vs from compressed ore. For a raw with a
      deficit, Required − On Hand = Remaining exactly (the sourcing pass
      splits the deficit into direct + covered). It diverges, and its
      title says why, where stock exceeds Required ("On Hand covers
      Required", Remaining 0) and on a buildable row, where the plan
      builds part of the deficit, expects alchemy output or leaves a
      capacity shortfall no market holds (unmet) — Remaining is only the
      part it buys. Units the plan could not source are in Remaining but in
      neither Multibuy All block (B35) — the group's own list carries
      them, as part of Remaining — and the title counts them.
    - **Purchased** — the cycle's purchase lines (`costing.bought_cell`'s
      `bought_qty` / `bought_unit` / `bought_landed`): units and the
      average landed unit, nothing else (revision 8, user ruling R1
      2026-09-29: "for the purchased column, remove the tags"). The
      sources from `web._line_sources` — Jita / the structure market /
      **elsewhere** (where) / `contract` (its title or id, k and where it
      was handed over) / one **via compressed** share (each ore's units
      and landed ISK) — are one clause each of the cell's title, which
      also names the units beyond `costing.purchase_basis` — "beyond what the cycle consumes —
      stock for the next cycle", the units realized costing leaves
      unpriced (R5).
    - **Ladder** — the plan's landed unit price (`ladder_landed_unit`; a
      covered raw's blended `effective_unit_cost`); **Δ** — Purchased
      landed − Ladder × the purchased units.
    **Known limit — purchases in transit** (contract review B2, the
    recommended default copy, **pending the user's confirmation**): On
    Hand counts only stock ESI shows in a tracked system, and a courier's
    contents are in no asset list, so a Jita buy on its way to the
    structure is re-planned into Remaining and the Multibuy until it
    lands. The live-run caption and the Multibuy text say so, and on the
    open run a row with Purchased > 0 and Remaining > 0 carries an
    **in transit?** badge titled with both figures. An executed or
    superseded run's page reads its plan as it was last planned, with
    its own caption and no badge.
    In the three raw groups **a row is the END-RESULT RAW at its whole
    cycle demand** — `recommended_buy_qty + compressed_covered_qty` —
    whether the plan buys it direct, covers it by reprocessing compressed
    ore, or both, and the compressed ore itself is **not a row** — since revision 8
    (R2b) it appears in no group at all: it is a line of Multibuy All
    only, filed (for that block's order, and for whose Purchased ISK
    its purchases join) under the group covering most of what it
    reprocesses into, so it cannot be pasted, and bought, twice. Every
    other group's rows are the items bought at `recommended_buy_qty`. On
    top of those, every non-built row carrying purchase lines is a row
    too — a re-planned row the plan no longer buys shows with Remaining 0
    and a *not on the buy list* badge, since costing prices it — so the
    tab shows every line costing uses. **Outside the plan** is exactly two
    kinds of line, counted in the strip and never in Purchased: a type the
    run does not hold, and a BUILDABLE row (`blueprint_id` set — built,
    partly built, or even bought outright on a build-vs-buy "buy" verdict
    — or an alchemy route), whose purchase is recorded but whose realized
    cost comes from its own inputs, since `hull_cost` prices every such
    row as an install. A buildable row the plan buys keeps its row (badged
    *built*). A purchase of a type the local game data does not know yet
    (CCP adds items before an SDE re-import) reads "type N" rather than
    breaking the page.
    **One compressed tag per row** (revision 5's tag cleanup, user ruling
    2026-09-28: the tables were stretched — kept by revision 6). A covered
    raw's Item cell carries exactly one compressed tag, the accent **"N
    via compressed"** badge (N = the covered units); the ores it is
    reprocessed out of are named in its title ("From <ore, ore, …> — each is a line in Multibuy All above, not a
    row of its own; N units reprocessed out of them. This group's own
    Multibuy lists the raw itself"), with no footnote under the name.
    Since revision 8 a group names an ore only in tooltips: this tag
    title (the ores the plan picked) and the Purchased title's via
    clause below (an ore the pool bought that the plan did not pick) —
    never as a row, a cell's text or a Multibuy line. In the
    Purchased cell's title every via-ore share folds into ONE **via
    compressed** clause (`web._line_sources`), listing each ore with its
    units and landed ISK; the Jita / structure / elsewhere / contract
    sources keep one clause each (badges until revision 8). The strip's "N via compressed" count badge and the
    Purchases section are unchanged.
    Each group ends with **"Multibuy — N items to buy"** (revision 8,
    user ruling R2 2026-09-29: "the straight no compression, just the
    item list with no jita vs c-j6 differing lists"): ONE read-only
    textarea, `name qty` per line (`web._group_multibuy` over
    `_multibuy_text`), one line per row whose Remaining > 0 at its
    Remaining, in the table's order — the raw itself (a covered raw at
    direct + covered, as if bought straight), unsourced units included
    — not split by market and with no ore line; a group with nothing
    remaining says so. The per-group ore table (Ore · Remaining ·
    Purchased · Ladder · Δ) and the per-group reprocess checklist are
    gone (R2b, user ruling 2026-09-29: "the only place that matters is
    the multibuy all"). **Multibuy All is unchanged**: the plan's
    sell-ladder buy, one block per market listing the plan's own venue
    split exactly (hub units to Jita, structure units to the structure
    market; nothing netted — revisions 3–5's `_reduce_shares` purchase
    netting is gone), unsourced units in neither block (B35), a covered
    raw at its direct share and every compressed ore the plan picked at
    its plan quantity, followed by the collapsed **"After buying —
    reprocess:"** checklist (moved from the Industry Jobs tab) with the
    yields and tax its quantities depend on. What was paid for a
    plan-chosen ore still counts in Purchased — the strip's and that of
    the group it is filed under, unchanged by the table's removal — and
    is listed under Purchases; its Ladder ISK is added to no total (it
    is inside the covered raws' Ladder figures already), and realized
    costing still re-blends it into the covered raws. The last
    section, **Purchases**, lists every wallet buy and bought contract
    dated in the run's window, costed or not: date, owner, venue (an
    elsewhere record names its solar system — `location_system` +
    the SDE; the app has no station or structure names — or "location
    N" while unresolved), items (each at its recorded unit price, badged
    *given* / *copy* / *outside the plan* / *refined* where so), price
    and k. A refined ore record carries "C <ore> → refined into N
    Tritanium, M Pyerite (landed X ISK incl. freight and refining tax)",
    plus "; M Pyerite outside the plan" for the outputs the run does not
    buy (the strip counts them outside too — review 2026-09-28) and
    "; R short of a batch stay outside the plan" for a remainder,
    summed from its stored via lines (`buying.refined_ores`); the tax is
    not shown apart because the lines store only a landed unit price. A
    plan-chosen ore record keeps its plain wording. When the record
    reader fails the section is rebuilt from the run's lines; a record
    there with refined lines prices them LANDED (the ore's own order price
    is stored nowhere) and its Price title says so instead of "before
    freight". In the Purchased cell's title the via-ore shares are one **via
    compressed** clause — one for every ore since revision 5, each
    ore's units and landed ISK (revision 4 badged each **via <ore>**;
    revision 8 moved every source from badges into the title) — and an
    elsewhere share an **elsewhere** clause naming the location; the strip's *outside the plan* excludes converted ore units
    and its tooltip names any remainder left outside. The price refresh
    also pulls the Jita order book for the received items of every
    contract not yet priced, so its k uses a real sell quote where one
    exists (the ids join the order-book pull only, not the region-wide
    fallback or the ladders; under the Max Buy Order hub basis the
    refresh pulls bids only and k keeps the adjusted-price fallback).
    Every figure is LANDED at the run's persisted rates — there is no
    freight toggle and no order-price view. Purchased, Ladder and Δ come
    from `costing.bought_cell` / `ladder_landed_unit`: Purchased is the
    lines landed (`blend_purchases` against an empty plan; the cell's
    `need` / `remaining` / pre- and post-plan fields are no longer read by
    the page since revision 6), Ladder the plan
    blend's landed unit (a covered raw's `effective_unit_cost`). They are
    per-unit cells, not the Profit tab's change — realized costing prices
    against the consumption basis and re-blends covered raws (§7 Phase
    7.5). The Profit tab badges a repriced line *bought*, and *approx.*
    where a pre-v1.29 run's missing shares had to be approximated, and
    *elsewhere* for a line bought wholly at neither market. A purchased
    line is a split whenever any two of Jita, the structure market, delivered
    and elsewhere hold units; its badge and title name only the venues
    that supplied units ("Jita + delivered", "delivered + elsewhere"), and
    say "both markets" only for a Jita + structure split (review
    2026-09-28). The `delivered` venue (a
    price already landed) is used by exactly one kind of ESI line since
    revision 4: the raws refined from an unplanned ore.

21. **Net Worth (schema 15, user request and rulings 2026-12-03)** — what
    the WHOLE account is worth over time, like jEveAssets' tracker: a
    Net Worth tab with one total line and a line per component —
    **Wallet**, **Assets**, **Sell orders**, **Buy orders** (escrow),
    **Manufacturing**, **Contracts**, **Couriers**.
    - **Whole account** (ruling): every authed character and every
      corporation a pool character belongs to, with every asset wherever
      it sits — no tracked-system filter, fitted and deployed items
      included, none of the planning toggles applied. Each owner has its
      own **Count net worth** toggle on the ESI tab (ruling; default
      on). Off skips that owner's capture pulls, and — because values
      are stored per owner — also leaves its stored history out of the
      graph (`networth.counted_owners`, read time), so a toggle never
      draws a cliff; switching it back on brings the history back.
      Each snapshot taken while an owner is off carries that owner's
      value rows forward from the latest snapshot that has any
      (`networth._carry_uncounted`, review 2026-12-05; only while its
      row still exists with the toggle off): hidden by the read-time
      filter while it is off, and once it is back on the stretch it
      was off reads FLAT at its last recorded figures — not a dip of
      its whole worth — until the next update values it afresh. The
      holdings tables are the latest capture's and list a
      switched-back owner again from that next update.
    - **Jita sell for everything** (ruling; never CCP's average price):
      every item is valued at Jita 4-4's cheapest sell order, from ONE
      paged pull of The Forge's sell book per capture
      (`networth.fetch_jita_sells`; the planner's per-type pull would be
      a request per held type). Sell orders are valued the same way, not
      at their listed price. A type Jita does not sell — capital hulls
      cannot enter high-sec — takes the configured structure market's
      cheapest sell (the plan's cached structure rows first, then a
      best-effort book pull for the rest); a type quoted on neither
      counts 0 and is listed under *Without a price*. The fallback is a
      user ruling (2026-12-04, "Keep the fallback") — strict Jita-only
      would value every capital hull at 0. A quote is kept for **7 days**
      after it was fetched (`networth.PRICE_MAX_AGE`; `market_price`
      sources `jita_sell` / `nw_structure`, never overwritten with "no
      order"), so a type whose last Jita order was bought out holds its
      last known price instead of dipping the graph for a day — and no
      longer than a week (review 2026-12-05: unbounded, a type listed
      once at Jita 4-4, even at an absurd price, kept that price for
      good and never reached the structure fallback). The order per
      type: this pull's Jita quote, else a stored Jita quote within the
      age → the structure's (the plan's cached row or this update's
      pull, else a stored one), each within the same age measured from
      its own fetch time (a plan row copied into `nw_structure` keeps
      the plan's `fetched_at`) → unpriced (valued 0, listed, counted in
      `unpriced_types`). A stored row whose `fetched_at` does not parse
      counts as expired.
    - **Unrefined and compressed items at their refined value** (user
      ruling 2026-12-05): an unrefined reaction product (alchemy) is
      worth its composite plus recovered inputs at
      `alchemy_reprocess_yield`; a compressed ore / moon ore / ice at
      its outputs × `compressed_ore_yield` × (1 − `compressed_reprocess_tax`);
      a compressed gas at its outputs × `compressed_gas_yield`
      (untaxed) — outputs at their own Jita sell, per unit and
      fractional (`networth.refine_recipes` / `apply_refined_values`),
      in every item component (assets, sell orders, running jobs,
      contracts). The outputs are priced in the same Jita pull; a type
      with ANY output unquoted keeps its own market quote, or stays
      unpriced (review 2026-12-05 — a sum over the quoted outputs
      alone was a partial value badged *refined*); a
      yield of 0 leaves it at market. `price_source = 'refined'`, badged
      on the holdings table. Deducting the tax and including ice are
      Claude's reading of "refined value", not spelled out by the user.
    - **Components.** Wallet: character wallets and every corp division.
      Assets: every asset; blueprint copies count 0. Sell orders: units
      remaining. Buy orders: ESI's `escrow`. Manufacturing: output units
      (runs × portion) of active / paused / ready manufacturing and
      reaction jobs, the corp feed claiming its jobs first; lab jobs
      nothing (the blueprint is still an asset). Contracts: the included
      items of OUTSTANDING item exchanges and auctions the owner issued
      (the Ledger's stored items where it has them). Couriers:
      collateral — of a courier the owner issued, outstanding or in
      transit (ESI lists no items for a courier, so its collateral
      stands in for the goods), plus collateral the owner posted on a
      courier it accepted and is hauling; a courier between two counted
      owners counts on both sides, correctly (goods on one, locked ISK
      on the other). Skill points and implants are not counted.
    - **One snapshot per ESI update, whole or not at all.** The capture
      is the update's seventh step, after purchase matching
      (`web._capture_net_worth`), reusing the asset, job and wallet
      payloads `refresh_state` just pulled (`esi.raw_capture`) and —
      review 2026-12-05 — the OPEN orders and contracts listings the
      Ledger's sales pull just read: one `raw_capture` block spans both
      steps, and the pull files each listing its fetcher returned whole
      (`ledger._file_listing`: ESI's own rows, under `char_orders` /
      `char_contracts` / `corp_orders` / `corp_contracts`, plus
      `corp_contracts_via`, the member that answered and the login the
      capture asks for a listed contract's items). A listing the pull did
      not get whole — rate budget spent, a 429, ESI down, no role — is
      not filed, and neither is anything for an owner the Ledger does
      not read (Count sales off: no orders; Count sales and Count buys
      both off: no contracts); the capture fetches those itself, with
      the same no-retry rule, so a 429 there still fails the capture
      (never a gap). A reused listing is as old as the sales step — the
      price refresh sits between it and the capture. A feed
      that fails for any reason but a 403, or a failed Jita pull, writes
      NO snapshot — a point on the graph is never a partial sum — and
      the flash says so. A 403 (no role, missing scope) is steady state:
      the feed is recorded as a gap on the snapshot and the page's
      *partial data* panel names it — a listed contract whose ITEMS
      call is refused is its own gap (`contract_items`, review
      2026-12-05; the contract's goods are left out). No capture runs unless the snapshot
      pull itself succeeded.
    - **The page.** A *Show* drop-down in the page head (user ruling
      2026-12-05, replacing the tabs): the last **1 day / 7 days / 30
      days / 1 year**, rolling to now, or **All** — **1 year** is the default (user ruling
      2026-12-06; it was All); **one dot per ESI update** (user ruling
      2026-12-05; imported jEveAssets updates too), placed by its own
      timestamp on a time axis spanning the view, the lines joining the
      dots — nothing is bucketed or dropped. The graph is drawn in
      the page by **uPlot** (user ruling 2026-12-05; v1.6.32, MIT,
      vendored under `magoo/static/vendor/uplot` and shipped through the
      PyInstaller spec's `datas` — the app works offline): the server
      sends the points as JSON (`view.plot`), and the page's script adds
      zoom (＋ / － buttons, or Ctrl + wheel about the pointer — the
      plain wheel is left to the page, user report 2026-12-05), drag to
      pan, double-click / *show all* to reset, a readout of every shown line at the pointer, and
      the legend keys as in-place line switches that keep `?show=` in
      the address. The value axis fits whatever is in view. Abbreviated ISK on
      this tab and on the Ledger is shown at **four significant
      figures** (user ruling 2026-12-05; `web.isk_sig`, the `isk4`
      filter — 2,071B / 775.4B / 5.800B), the full figure on hover as
      before; the other tabs keep `isk_short`. Without
      script the page shows its figures and tables but no graph. Every line, the total included, is a show / hide link
      (`?show=`) and the scale follows what is shown. Below: the totals
      strip (net worth, change over the window, each component), the
      last snapshot by owner, its 25 largest holdings and the unpriced
      list. Past points are frozen at their day's prices; ESI has no
      history to backfill.
    - **jEveAssets history import** (user request 2026-12-04; "only the
      three"; 2026-12-05: a picked file, offered on first use): the
      user picks jEveAssets' `tracker.json` in a file chooser — an
      upload, so nothing is assumed about where jEveAssets keeps it —
      and Magoo writes one snapshot
      per jEveAssets update (`net_worth_snapshot.source = 'jeveassets'`)
      for the owners Magoo knows BY NAME — pool characters and recorded
      corporations; every other owner in the file is ignored. Mapping:
      walletbalance → Wallet, assets → Assets, sellorders → Sell orders,
      escrows → Buy orders, manufacturing → Manufacturing, contractvalue
      → Contracts, contractcollateral → Couriers; escrowstocover,
      implants and skillpoints are left out. An owner an update skipped
      is carried at its previous point; only points older than Magoo's
      own first capture are taken; a re-import replaces the imported
      rows and *remove* deletes them. A file that yields no snapshot
      (no known owner, or no point older than Magoo's first capture)
      is reported as not imported and leaves an earlier import
      untouched; a point with a date no calendar holds, a date before
      2003, or a non-finite value is skipped; the upload is capped at
      64 MB (review 2026-12-05). The Net Worth tab carries the
      import panel on first use only (`settings.networth_import_prompt`,
      cleared by the first successful import or by *hide this*); from
      then on import and remove live under Settings › Net Worth, and
      the tab only notes what was imported. Imported points keep jEveAssets'
      valuation (its own price settings — the user's were Fuzzwork, The
      Forge region, midpoint of buy and sell), so a step where Magoo's
      Jita-sell snapshots begin is expected and the page says so.

---

22. **Special orders (schema 16, user request and rulings 2026-12-17)** —
    one-off ship orders built beside the standard pipelines, in as few
    index runs as the chain allows. A **Special Orders** tab holds the
    orders. An order is OPENED with a name, a nickname (the short tag its
    work carries on the run lists; blank = the name) and a **target
    index**: the index run its hull jobs go in — the ships come out
    during that cycle, which is when the order is delivered (user rulings
    2026-12-17). Its hulls are added afterwards: a line is a hull, an
    EXACT quantity and a sale price per unit (blank = the market sell
    price), and every line shares the order's target index.
    - **The Index Runs pages stay the master list.** The tab issues no
      buy or build instruction of its own: what an order needs in a run
      is on that run's Industry Jobs and Buy lists — the same rows and
      slot counts as standard and refill work — tagged `order: <nickname>`
      (the order's name where it has no nickname; the full name is the
      tooltip). One exception (user ruling 2026-12-20): what the DATE
      forces an order to get — the "To have ready by index" list below
      — is asked for on this tab alone and is on no run's Buy list; the
      run's plan counts on it.
      An order scheduled for a later index reaches a run's lists only
      when its first stage comes due; until then that run's plan is the
      standard plan, field for field.
    - **Scheduling** (§7 "Special orders"): every stage starts in the
      latest run that still makes the target — one index run of lead per
      chain level. Stock shortens the schedule only where the date needs
      it (ruling 1): what an earlier run built for the order and stock no
      pipeline needs are used first; a pipeline's working stock is taken
      only at the level a tight date forces — the order wins it, and
      NOTHING is bought to replace it (user ruling 2026-12-17, "treat it
      like spinning up"): the pipeline's own jobs that run short of it
      wait, the stock is re-made over the following runs, and the hull
      says it takes pipeline stock. A pipeline's finished hulls may
      serve as an input this way (a Salvation is built from an Archon)
      — the line says `takes finished hulls` — but never another
      order's ships: the hulls runs have started for the lines of
      orders still open are no stock for any job (user ruling
      2026-12-20) — until the order is marked delivered, whether or
      not another line is still in work. An order whose started hulls
      the last ESI update no longer shows says so (`N hulls not in the
      hangar — delivered?`: handed over and not marked, it goes on
      reserving them): per hull type, how many of the hulls open
      orders have out of their jobs the hangar does not hold — the
      least that can have left (a pipeline's own finished hulls of the
      type stand in for missing ones). Whose they are ESI cannot say:
      every open order with finished hulls of the type shows them,
      as a floor — `at least S hulls …` for what must be its own, `at
      least N hulls missing from the hangar — this order's or X's?`
      where none must be — with the others' names. Everything that can still start in
      an index run is BUILT, whatever buying it would cost (user ruling
      2026-12-18); only what could not be started early enough and stock
      does not cover of the ORDER's own need has to come from outside
      the index runs — bought, or built ahead (the "To have ready by
      index" list below). An intermediate the market beats
      landed is bought, as on any run (ruling 2) — as many units as the
      order books hold at or below the build cost; the rest is built
      (review 2026-12-18). The tab shows each
      line's earliest feasible index and warns when the target is sooner.
      A later target can force MORE than an earlier one — built later,
      a stage's inputs are date-forced where the earlier index took the
      finished item from stock. The rule stays (user ruling 2026-12-20:
      taking the finished item at the later index instead was explored
      — the pipelines use it in the run before, so the purchase comes
      back at that index, on the finished part); the warning says so
      where it happens, and each open order shows, folded under its
      hulls, **what every index it could be moved to would force**: the
      whole schedule worked out again with the order there — for its
      own lines and for all open orders together, with the pipelines'
      stock it would take (`special_order.target_options`).
    - **Priority**: in every run an order touches, its jobs take their
      slots before the pipelines' finals and before the MILP, which then
      allocates the rest as it always did; the install check hands scarce
      stock to an order's OWN runs first — a row an order shares with
      standard work is served in two parts, the order's runs with the
      orders and the rest with the pipelines' (review 2026-12-18).
    - **Forward ledger**: the slots and stock the open orders commit in
      the run being planned and in every index after it
      (`special_order_commitment`), rewritten by every plan, every order
      save and **↻ Recalculate** — while a run is open, at the prices
      that run was last decided at, as ▶ Update stock decides (so the
      three agree, and only Re-Plan @ Today's $$$ moves the schedule to
      today's prices; second check 2026-12-19, kept by user ruling
      2026-12-20). Saving an order never re-plans a run
      (ruling 2026-12-04): the open run takes a change in on its next
      ▶ Update stock or Re-Plan @ Today's $$$, and the tab says while it
      has not. Mark executed, Reopen and Discard work the schedule out
      again as well (the schedule only — no run is re-planned); the tab
      says when the schedule shown is older than the last ESI update or
      than an order saved since (an update never plans, and does not
      work the schedule out either — user ruling 2026-12-20; an order
      just opened, with no hull yet, has changed nothing), when no ESI update
      has come in since the last index was executed and the last one
      shows none of that sitting's jobs (the next index's schedule then
      still counts the stock they used), and when a change could not be
      worked into the schedule at all — a refresh that failed leaves a
      mark (`settings.orders_schedule_dirty`) until a schedule is
      written again; a run that still lists an order or a hull deleted
      since it was planned (`index_run.orders_removed`, set on every run
      that carries it, open or not) keeps the "not on the run yet"
      banner until its next plan (review 2026-12-18, second and third
      check 2026-12-19). While a run is open the tab names the prices
      the schedule and the build-ahead list were worked out at ("index
      N's prices", with the decision's time) and says when the price
      cache has been refreshed since: each line's cost ESTIMATE is
      always at today's prices, so the two differ from then until
      Re-Plan @ Today's $$$.
    - **What is bought for an order stays bought** (second check
      2026-12-19): the run's purchase record (ESI's wallet buys and
      accepted contracts, as on the Buy tab) says what was bought since
      the run first carried an order, and the stock's own growth — past
      the highest it has stood, so units that leave and come back are no
      purchase arriving — says how much of it has reached the hangar. A
      purchase that has landed
      is neither asked for again nor read as the pipelines' stock: the
      line's record still says "bought" and its cost is what was paid.
      One still on its way stays listed like every other — on the Buy
      list, or on the "To have ready" list where the date forced it. Stock
      that arrives with no purchase behind it — built ahead, moved in —
      is stock, and the order takes it.
    - **The sitting changes nothing** (third check 2026-12-19): the
      schedule reads the hangar as the CYCLE found it — what the jobs
      of this cycle still in flight drew is added back, and what they
      make is left out (it is delivered at the next sitting: the next
      index's stock; a job already delivered is in the hangar, so an
      item built ahead counts the moment it is). While a job building a
      "To have ready" item ahead is still running, its output counts
      against what the list asks for: the item is off the list — named
      under it as in build — and the run counts it once, as stock in
      flight (check of 2026-12-20). So
      with every job installed, ESI updated and ▶ Update stock pressed,
      each line's record and cost, what is bought for the orders and the
      build-ahead list are what they were before the installs (the
      per-job rounding aside, where hull jobs went in split differently
      from the plan), and the run's lists say what is in build. What the
      run still lists after a sitting is what could not start — and,
      the slot pools being the configured pools at every plan, a row the
      pool had left unbuilt gets its slots back (§11). A job of the
      sitting that is DELIVERED before the run is marked executed is
      stock from the next plan on, like an item built ahead: the lines'
      records are then worked out again from that stock (§11 (10)).
    - **Blueprints are decoupled from scheduling**: the planner assumes
      the copy is on hand when the hull job starts. An invented hull's
      copies are a demand line on the Invention tab (blueprint, runs,
      needed-by index, the order's tag), folded into that tab's targets,
      attempts and buy list, and flagged when the hull is due in the run
      being planned with no copy on hand. A hull's blueprint is **set
      up on its row like a Pipelines row** (user ruling 2026-12-17) and
      saved as each figure is changed: the Invention select (Off, no
      decryptor or a decryptor — and the source, for a hull with a relic
      tier), Runs / BPC, ME, TE and **BPC cost**: the all-in ISK for ONE
      copy, spread over its runs. With a decryptor chosen the runs, ME, TE
      and cost come from the choice; an invention-capable hull starts
      invented with no decryptor (from its highest-chance source), so its
      copies are on the Invention tab from the start. A hull with no
      original and no invention path (navy, pirate, Triglavian, EDENCOM,
      special editions — read from the game data) wants a BPC cost,
      remembered per hull type; left blank, the line warns and its profit
      excludes the blueprint. **Every one of these figures is the line's
      own** (user ruling 2026-12-18: "I dont want it to pull from the
      pipeline input page. Make each input one that can be inputted on
      this page"): nothing on an order is read from a pipeline, and an
      order writes nothing on the Pipelines page or on the blueprint's
      own ME / TE. A new line of a hull one of the pipelines makes
      STARTS from that pipeline's figures — copied once; after that
      neither moves the other. A hull with no ME / TE on record starts
      at 0 / 0 (user ruling 2026-12-20, as a ship pasted on the
      Pipelines page does) — except one a pipeline's chain builds as a
      stage, which starts at the figure that chain builds it at. Where
      the order's hull and standard jobs
      of the same hull fall on one row of a run, the order's jobs are
      its own: packed at the line's Runs / BPC and TE, drawn at the
      line's ME, beside the standard runs at the blueprint's.
    - **Cost and profit per line**: material (stock at its lag vintage
      — costed as the run it lags to BUILT it, also where that run
      bought it: pricing bought stock at what was paid was explored and
      dropped, user ruling 2026-12-20, for want of a durable record of
      what a run bought and what it built; a stage whose run left no
      install fee on record takes the next run's —
      purchases, inbound freight, the blueprint's materials) and job cost
      (every install fee in the chain, the invention and copy fees), per
      unit and per line, with the order's total. A figure starts as an
      estimate at today's order books — walked for what a plan of that
      run will buy of the item: the orders' units ON TOP of the row's
      own (the open run's planned purchase; one cycle of the pipelines'
      need of a raw input in a run not planned yet), and flagged `thin
      market` where the books hold fewer units than that, also once the
      open run carries the purchase (review 2026-12-18, second check
      2026-12-19) — and turns actual run by run as each is
      executed and its purchases are recorded. Sale price less cost is
      the profit — no market fees (ruling 4) — and profit ÷ cost the
      margin (the Profit tab's figure), shown under each line's profit,
      in each order's heading and for all open orders together (user
      request 2026-12-18). A pipeline's Units and
      profit never count an order's hulls: where the two share a hull,
      installs count to the order first (ruling 3).
    - **To have ready by the next index** (user rulings 2026-12-18:
      "when I get large orders, I may decide to build the items from
      scratch outside of the index. I want a way to see what needs to be
      built initially that will allow the hulls to be completed on
      time" — one list "for all the orders back traced to the next
      index"): one section for EVERY open order together, none per
      order or per hull. Each order is traced back down its chain to
      what must be in the hangar when the next index's jobs go in; the
      list is the items that could not be started early enough in an
      index run and that stock does not cover — the purchases the DATE
      forces (`forced` on the stage), which by the build-what-fits rule
      all fall at the index being planned. For each: the quantity, the
      units each order needs, the cost to buy it, the cost to build it
      from raws, and what building saves — in ISK and as a percent of
      the buy cost, `(buy − build) ÷ buy` (user requests 2026-12-18; the
      job times are on the job list under it, not in this table).
      Under it, folded: **every job that builds them from raw
      materials** — one row an item for all orders, in steps (step 1
      has no built input and can start at once), with runs, the jobs an
      index run would pack them into and how long a job takes — and
      **the materials those jobs buy** (raw inputs, inputs the market
      beats, inputs the plan never builds) with ONE Multibuy. **The
      items on the list are on no index's Buy list** (user ruling
      2026-12-20): this list is the one place that asks for them — with
      a Multibuy of the items themselves, for buying rather than
      building — and the index's plan COUNTS ON them being in the hangar
      when its jobs go in (the order's jobs keep their slots, and the
      install check reads them as it reads a purchase). The Buy tab and
      the run page say how many items the plan counts on this way, with
      a link here. What is
      bought or built ahead counts as stock the next time the schedule
      is worked out after an ESI update — ↻ Recalculate, an order save
      or a plan (an update itself never plans; the page says when the
      schedule is older than the last one); an item bought and landed
      leaves the list, and so does one a job started this cycle is
      already bringing — an outside job building it ahead: it is named
      under the list as in build, and what that job drew is gone from
      the hangar the schedule reads, as once it is delivered (checks of
      2026-12-20). The cost to buy is the order books walked for the
      quantity — starting behind the units of the item bought ahead of
      it (the book's cheap units are the market-beaten part of the same
      purchase) — flagged `thin` where they hold fewer units (review
      2026-12-18, second check 2026-12-19). Worked out with the schedule and
      stored beside the forward ledger (`special_order_prebuild`); the
      page computes none of it. A hull's flags sit on a slim line under
      its row; nothing opens per hull.
    - **Closing an order**: **Delivered** — it commits nothing more, and
      a run still open keeps what it already lists for it until it is
      executed (that record is the order's cost). Delivered means handed
      over: its hulls are no longer set aside, so the button asks first
      while jobs of the sitting that started its hulls are still in
      build (the order's, or a pipeline's of the same hull). **Cancelled** — it is
      released: the open run drops it at its next re-plan and what was
      built for it goes back to the stockpile; the hulls runs had
      already started for it count as the pipelines' on the Profit tab
      and the Index Runs list where a pipeline has that hull on its
      books for the run that started them — hull jobs started a run
      early never are (user ruling 2026-12-20, question I —
      the books only: no plan moves; what a run built as the order's
      stage — a hull that goes into its hulls — stays off the
      pipeline's count, and still does when the order or the line is
      deleted afterwards), and its heading shows what was spent, with
      no profit (`nothing on record` where no executed run recorded
      anything for it). **Reopen** asks first where runs have started
      hulls for the order: they become its ships again.

## 3. Architecture

```
magoo/
  data/
    sde/                  downloaded SDE archives (cache)
    magoo.sqlite          all application state + imported reference data
  magoo/
    config.py             verified industry constants, paths, activity IDs
    sdeimport.py          CCP JSONL SDE download + import into reference tables
    refdata.py            read layer over imported reference data
    industry.py           ME/TE/facility/rig math, job cost, hangar
                          compressed ore as refined raws (v1.29)
    bom.py                multi-stage BOM expansion (Phase 2)
    orders.py             special-order scheduling (schema 16): pure math
                          — stages per line per index run, as late as
                          possible, stock and purchases where the date
                          forces them; engine.py feeds it and applies
                          the stages due in the run it plans
    engine.py             index run planning (Phases 2-7 + consumption
                          feedback loop; Phase 8 FIFO primitives dormant;
                          Phase 1 snapshots arrive via esi.py/market.py;
                          creates a run or re-plans the open one in
                          place, v1.29 revision 6)
    costing.py            lag-based per-hull realized cost (ESI
                          purchase lines override the plan snapshot,
                          v1.29) + the Buy tab's Purchased / Ladder / Δ
                          cells + sell-side fee model (v1.5/v1.6) + the
                          buy-venue chooser (v1.10, pure)
    esi.py                OAuth2 PKCE; corp+char assets, industry jobs,
                          wallets; structure resolution + market orders;
                          the Ledger feeds (sell orders, wallet
                          transactions, contracts + items; v1.27.0)
    ledger.py             sales pull (two-phase per owner × family, the
                          contiguous transactions cursor; since v1.29
                          also the buy side: wallet buys + accepted item
                          exchanges) + the Ledger tab's read side
                          (v1.27.0)
    buying.py             v1.29: matches ESI purchases to runs' buying
                          cycles, prices bought contracts, writes the
                          derived run_purchase lines (never imported by
                          ledger.py)
    charts.py             pure SVG chart geometry for the Ledger (v1.27.0)
    networth.py           Net Worth (schema 15): the whole-account
                          capture after each ESI update (gather, Jita
                          sell pricing, all-or-nothing snapshot) + the
                          Net Worth tab's read side
    market.py             price snapshots: regional hub quotes, the
                          structure market's best prices + sell ladders,
                          the per-type buy quote (v1.10) and the hub's
                          best buy order cached on every sell-side
                          refresh (v1.29; no reader since revision 3 —
                          §6 market_price)
    store.py              schema creation and state persistence
    web.py                Flask routes
    templates/            Jinja2 views
    static/vendor/uplot/  uPlot (MIT), the Net Worth graph's chart library
  run.py                  entry point
```

**Single SQLite database.** Reference data imported from the SDE and the
application's own state live in one file. Reference tables are rebuilt wholesale
on SDE update; state tables are never touched by import.

**Layering.** `industry.py` and `bom.py` are pure math over an injected
`Refdata` handle (`orders.py` is pure math over plain values and
callables — it never sees a database or a Refdata); `engine.py` additionally reads settings and state through
`store.py` helpers and persists runs itself with direct SQL against the
state tables (whose schema `store.py` owns). None of the three ever touch
SDE file formats or vendor table shapes — if the SDE format changes again,
only `sdeimport.py` changes.

**No ORM.** Direct SQL against `sqlite3`, matching the scale of the problem.

### Dependencies

All available in the target environment without installation:

| Purpose | Package |
|---|---|
| Web framework | Flask, Jinja2 |
| Slot allocation (MILP) | SciPy (`scipy.optimize.milp`), NumPy |
| HTTP / ESI | httpx |
| Token validation | PyJWT |
| Data handling | stdlib `sqlite3`, `json`, `zipfile` |

---

## 4. Reference Data

### Source

CCP's official Static Data Export, JSON Lines format, pulled directly from
`developers.eveonline.com`. No third-party redistributor.

### Auto-pull protocol

Documented at `developers.eveonline.com/docs/services/static-data/`:

1. Fetch `https://developers.eveonline.com/static-data/tranquility/latest.jsonl`.
   The record keyed `"sde"` holds the current build number; the `"_meta"` record
   carries `lastBuildNumber` for change detection.
2. Compare against the stored build number. If unchanged, skip — unless
   the imported build's tables predate this version's reference schema
   (`sdeimport.ref_schema_outdated`: any `REF_SCHEMA` table or column
   missing, e.g. a v1.24 import has no `ref_compressible` /
   `portion_size`), in which case the same build is imported again —
   from the cached archive when there is one. The web app starts that
   re-import itself on its first request after an update and the
   dashboard's Check for updates does the same, so a feature that
   reads new reference data is never silently inert (v1.25).
3. Download
   `https://developers.eveonline.com/static-data/tranquility/eve-online-static-data-<build>-jsonl.zip`
   (shorthand `.../static-data/eve-online-static-data-latest-jsonl.zip` redirects
   to latest).
4. Extract and import; record the build number. The drop-rebuild-import runs
   as ONE `BEGIN IMMEDIATE` transaction (2026-08-21): a failure anywhere rolls
   back to the previous working build, and a concurrently running app keeps
   reading the old build via WAL until the single commit.

**JSONL encoding note:** JSON keys must be strings, so integer-keyed records are
encoded with `_key` and `_value` fields. The importer must handle this.

### Datasets consumed

`blueprints`, `types`, `groups`, `categories`, `dogmaAttributes`, `typeDogma`,
`mapSolarSystems`, `industryModifierSources`, `industryTargetFilters` (the
last two added 2026-08-15 — see Rig applicability in §5), `typeMaterials`
(added 2026-08-17 for alchemy — reprocessing outputs; records carrying only
`randomizedMaterials`, i.e. mineral alchemy with min/max ranges, are skipped
at import), `compressibleTypes` (added v1.25 for compressed sourcing — the
raw -> compressed type map; `types` now also yields `portionSize`).

After a successful import the cache keeps the current build's archive plus
one previous and deletes older ones (review 2026-09-05).

Archive members are matched by **exact basename**: the archive also carries
`shipTreeGroups.jsonl`, `marketGroups.jsonl`, `metaGroups.jsonl`, … which a
suffix match would wrongly hit.

### Reference schema (imported)

| Table | Contents |
|---|---|
| `ref_type` | type_id, name, group_id, category_id, volume, packaged_volume, published, portion_size (v1.25: units per reprocessing batch) |
| `ref_type_market_group` | schema 16 (special orders): type_id -> market_group_id for every type CCP lists on the market. A BLUEPRINT type in it is NPC-seeded (an original can be bought); a hull whose blueprint is absent and has no `ref_invention` source is built from bought copies only. Its own table so `ref_type`'s positional INSERTs are unchanged; an import that predates it is re-imported at startup (`ref_schema_outdated`) |
| `ref_group` / `ref_category` | names and hierarchy |
| `ref_blueprint` | blueprint_id, product_id, activity_id, portion_size, base_time, max_runs |
| `ref_blueprint_material` | blueprint_id, activity_id, material_id, quantity, consumed |
| `ref_type_attribute` | type_id, attribute_id, attribute_name, value |
| `ref_blueprint_skill` | blueprint_id, activity_id, skill_type_id, level — skill prerequisites (job-time math and invention chance, never demand) |
| `ref_invention` | v1.22: blueprint_id (T1 source), product_blueprint_id (invented blueprint TYPE), probability, runs (per invented copy), time — one row per invention edge; datacores/skills live in the two tables above at activity_id 8 |
| `ref_dogma_attribute` | attribute_id, name, default_value — dogma attribute definitions |
| `ref_industry_modifier` | source_type_id, activity_id, kind, dogma_attribute_id, filter_id |
| `ref_industry_target_filter` | filter_id, name, kind (category/group), ref_id |
| `ref_type_material` | type_id, material_id, quantity — reprocessing outputs (alchemy; v1.25 compressed sourcing) |
| `ref_compressible` | type_id -> compressed_type_id (v1.25: compression targets, the compressed sourcing candidate set) |
| `ref_solar_system` | system_id, name, security, region_id |
| `ref_sde_build` | build number and import timestamp |

### Blueprint structure in the SDE

Each blueprint record carries `blueprintTypeID`, `maxProductionLimit`, and an
`activities` object with `manufacturing`, `reaction`, `copying`, `invention`,
`research_material`, `research_time`. Each activity has `time`, `materials[]`,
`products[]`, `skills[]`. Product `quantity` is the portion size.

Magoo imports `manufacturing` (activity 1) and `reaction` (activity 11) into
`ref_blueprint`, and (v1.22) `invention` (activity 8) into its own
`ref_invention` table — invention products are blueprint TYPES and one source
can carry several (T3 relics), so merging them into `ref_blueprint` would
poison `blueprint_for_product`'s `MIN(activity_id)` pick. Invention rows with
no probability or an unpublished product are skipped (only unpublished
sources carry them in live data). Copying imports no blueprint rows (it has
only `time`), but both lab activities' structure/rig bonuses land in
`ref_industry_modifier` via `SDE_MODIFIER_ACTIVITY_IDS`, feeding the
invention/copy job-fee math through the ordinary `structure_multiplier`
machinery (Raitaru cost ×0.97). Research activities stay out of scope.

### Three import rules that matter

- **Unpublished blueprints are excluded.** The SDE ships internal junk —
  notably "Test Reaction Blueprint" (45732, published: false), which
  produces Tungsten Carbide at portion 20 instead of the real formula's
  10,000. Found live 2026-08-15: it was picked arbitrarily for TC and
  inflated Rolled Tungsten Alloy / Sulfuric Acid demand ~500× (262M-unit
  buy recommendations). Blueprints whose blueprint type has
  `published: false` are skipped at import (drops ~810 of 4,968); this
  also removed every same-activity duplicate blueprint.
- **Skills are not materials.** Skill requirements appear alongside real
  materials but are prerequisites. Everything in category 16 is excluded, or
  BOM expansion will try to stockpile "Industry" as if it were a component.
- **Non-consumed materials are not demand.** Materials flagged as surviving the
  job (some reaction inputs) must be on hand but are never drawn down, so they
  are excluded from deficit calculation.

---

## 5. Industry Formulas

All values below were read from game data (dogma attributes) rather than
recalled, and verified against hand-checked worked examples.

### Material requirement

Rounding is applied **once per job**, not per run. A job always needs at least
`runs` units of each material.

```
required = max(runs, ceil(round(runs × base_qty × me_mult × struct_mult × rig_mult, 2)))

me_mult     = 1 − ME/100
struct_mult = 0.99 for engineering complexes (manufacturing only), else 1.0
rig_mult    = 1 − (rig_material_bonus × security_multiplier)/100
```

### Job time

```
seconds = base_time × runs × (1 − TE/100) × struct_time_mult × rig_time_mult
          × skill_time_mult

skill_time_mult = Industry −4%/lvl × Advanced Industry −3%/lvl × each required
science/construction skill's manufactureTimePerLevel (−1%/lvl); reactions use
Reactions −4%/lvl instead (user-entered levels, v1.1).
```

### Verified constants

| Value | Source | Number |
|---|---|---|
| T1 engineering rig ME | `attributeEngRigMatBonus` | −2.0% |
| T2 engineering rig ME | `attributeEngRigMatBonus` | −2.4% |
| Engineering rig security mult, highsec | `hiSecModifier` | 1.0 |
| Engineering rig security mult, lowsec | `lowSecModifier` | 1.9 |
| Engineering rig security mult, nullsec/WH | `nullSecModifier` | 2.1 |
| Reaction rig security mult, lowsec | `lowSecModifier` (refinery rigs) | 1.0 |
| Reaction rig security mult, nullsec/WH | `nullSecModifier` (refinery rigs) | 1.1 — no highsec band; refineries cannot deploy there (corrected 2026-08-20) |
| Per-job run ceiling (both activities) | user-verified in client 2026-08-21; re-verified 2026-09-05 that a reaction formula's `maxProductionLimit` is NOT a run ceiling (ruling R2) | ceil(30 days of modified time / time per run) — last run may overhang; single-run exception applies; the only reaction cap |
| Thukker rig ME, capital components (873/913) | `attributeThukkerEngRigMatBonus` | −3.7% |
| Thukker rig ME, other components (334/964) | `attributeEngRigMatBonus` | −2.0% |
| Thukker rig TE | `attributeEngRigTimeBonus` | −20% |
| Thukker rig security mult | `hiSecModifier`/`lowSecModifier`/`nullSecModifier` (Thukker rigs) | 0.1 highsec / 1.9 lowsec / 0.1 null-WH (verified live SDE 2026-08-21) |
| Raitaru time multiplier | `strEngTimeBonus` | 0.85 |
| Azbel time multiplier | `strEngTimeBonus` | 0.80 |
| Sotiyo time multiplier | `strEngTimeBonus` | 0.70 |
| Tatara reaction time multiplier | `strReactionTimeMultiplier` | 0.75 |
| Athanor reaction time | (no attribute) | 1.0 |
| Engineering complex ME role bonus | EVE University wiki | 1% |
| SCC surcharge (job cost) | NOT in the SDE or ESI — a settings value since 2026-08-21 (`industry_scc_surcharge`, default 0.04); **verified in-client 2026-09-05** | 4% |
| NPC station facility tax | **verified in-client 2026-09-05** | 0.25% |
| Invention / copy job fee base | `JOB_FEE_EIV_FRACTION`; **verified in-client 2026-09-05** | 2% of the T1 blueprint's manufacturing EIV |

### Rig applicability

> **Corrected 2026-08-15 against the live SDE.** The original design derived
> applicability from `canFitShipGroup01…08` matched against the product's
> group. Inspection of real data shows those attributes name the *structures
> the rig can be fitted to* (Citadel 1657, Engineering Complex 1404, Refinery
> 1406) — matching product groups against them would mean no rig ever applies.

**At planning time the app performs no rig-applicability filtering at all**:
the user asserts one rig tier per item class (2026-08-15 design), so the rig
bonus applied is the asserted tier's percentage × the rig family's security
band. `industryModifierSources` feeds STRUCTURE bonuses only (unfiltered
entries; filtered entries are ignored).

As game-data background — and how the constants were originally verified —
applicability lives in CCP data, no heuristics: `industryModifierSources.jsonl`
maps each source type (structure or rig) to the dogma attributes carrying its
bonuses per activity and kind (material/time/cost), each optionally restricted
by a `filterID` into `industryTargetFilters.jsonl` — named sets of
category/group IDs. A rig applies to a product iff the product's group or
category is in the filter. Verified: the L-Set Basic Large Ship ME rig's
material bonus carries filter 9 "Large T1 Ships" {27, 513, 941}; the Hulk's
group (Exhumer 543) is in filter 8 "Medium T2 Ships", so it would not apply —
asserting the right tier per class is the user's responsibility.

Bonus magnitudes:

- **Structures** carry resolved multipliers directly on the type
  (`strEngMatBonus` 0.99, `strEngTimeBonus` 0.85 on a Raitaru, etc.) —
  read from data, not hardcoded.
- **Rigs** reference per-family multiplier attributes (e.g. 2548) that have
  no static value — the client computes them at fit time. Magnitude therefore
  still comes from `attributeEngRigMatBonus` / `attributeEngRigTimeBonus`
  (percentages) × the rig's own security-band modifier attributes, per the
  formula above.

**Only the single best rig of each kind applies** — bonuses do not stack; the
game enforces one rig per group via `maxGroupFitted = 1`.

### Job installation cost

```
cost = EIV × ((system_cost_index × structure_cost_mult) + facility_tax + SCC_surcharge)
```

EIV uses **base** (pre-ME) quantities against CCP adjusted prices.
`structure_cost_mult` is the structure's cost bonus read from data (Raitaru
0.97 / Azbel 0.96 / Sotiyo 0.95; refineries 1.0); rig cost bonuses are not
modeled for manufacturing/reactions (`attributeEngRigCostBonus` is 0 on
those rig families) — the LAB rig families do carry one and are modeled
for the invention/copying fees (−10%/−12% on the engineering security
bands, see §5 Invention). The SCC surcharge is the
`industry_scc_surcharge` setting (default 0.04).

### Invention (v1.22)

```
P(success) = base_probability × (1 + (sci1 + sci2)/30 + encryption/40) × decryptor_prob_mult
```

clamped at 1.0. `base_probability` and the base runs per invented copy come
from `ref_invention`; the required skills from `ref_blueprint_skill` at
activity 8 — the "… Encryption Methods" skill supplies the /40 term (its own
`skill_encryption` setting), the two datacore sciences the /30 terms, each
resolved through the same `_per_bp_skill_level` name families the time math
uses (racial Starship Engineering / Tech 2 Science levels).

The invented copy is **ME 2 / TE 4** with `base_runs` licensed runs, plus
the chosen decryptor's modifiers (dogma attrs 1112
`inventionPropabilityMultiplier` — CCP's typo, verbatim — 1113 ME, 1114 TE,
1124 runs; the 8 generic decryptors are group 1304).

Per attempt: the activity-8 datacores, one decryptor (if chosen), one 1-run
T1 copy (BPO on hand — only the copy job fee is charged), and the invention
job fee.

**Relic sources (T3, 2026-08-31).** The 56 relic-invented targets (48
subsystems, 4 strategic cruisers, 4 tactical destroyers) each offer three
sources whose tier is uniform across every family — Intact 0.26 / 20 runs,
Malfunctioning 0.21 / 10, Wrecked 0.14 / 3 (time 3600s) — with identical
datacores and skills per family (Sleeper Encryption Methods rides
`skill_encryption`; decryptors apply unrestricted). A relic is an ITEM
consumed one per attempt: it is priced landed and bought like a datacore,
there is **no copy job** (copy fee 0), and the invention fee base is **2%
of the INVENTED blueprint's product manufacturing EIV** (a relic has no
manufacturing activity of its own; user decision 2026-08-31, pending
in-client verification). Relics are detected by carrying no
`ref_blueprint` rows at all. The seven multi-T1-source T2 targets use the
same source picker with the ordinary T1 fee/copy math — the choice is
which BPO you own. Each lab fee reads its own class row — `invention` and `copying`
(split 2026-08-31: copying has its own per-system cost index in game; on an
existing database the copying row seeds from the invention row it used to
share) — and the standard fee formula with the base scaled to **2% of the
T1 blueprint's manufacturing EIV** (`JOB_FEE_EIV_FRACTION`, verified
in-client 2026-09-05 along with the SCC surcharge), each with its own
activity's structure cost bonus and its class's asserted **cost-rig tier**
(2026-08-31): every Standup Invention / Blueprint Copy / Laboratory
Optimization rig, M/L/XL alike, carries `attributeEngRigCostBonus` −10%
(T1) / −12% (T2) on the engineering security bands 1.0/1.9/2.1 (verified
live SDE) — `LAB_RIG_COST_PERCENT`, stored in the lab class's `me_rig`
column. Lab job TIME bonuses stay unmodeled.

Cost (engine `_invention_pass` / `costing.invention_cost`):

```
cost_per_licensed_run = attempt_cost / (P × runs_per_copy)
```

Sizing (v1.23, the live **Invention tab** — `engine.invention_stockpile`,
never persisted, recomputed from current stock on every load):

```
cycle_copies   = ceil(ceil(output_qty_per_run / portion) / runs_per_copy)
T2 target      = ceil(cycle_copies × t2_bpc_overbuild)        -- setting, default 400%
to_invent      = target − BPCs on hand − floor(in-flight attempts × P)
attempts       = ceil(to_invent / P)
T1 target runs = ceil(attempts × t1_bpc_overbuild)           -- one run per attempt
runs_to_make   = T1 target − (stack − 1 on hand) × max_runs − licensed runs copying
copy jobs      = ceil(runs_to_make / max_runs)               -- copies at maxProductionLimit
invention jobs = ceil(attempts / max_runs)                   -- one attempt per run of a max-run copy
```

BPC stock is ESI-counted like any other material (blueprint types flow
into `on_hand` untouched); each stocked copy counts as one copy at the
CONFIGURED runs_per_copy, in-flight invention attempts convert at the
CONFIGURED chance, and the T1 BPO is assumed to sit with its copy stack
in a tracked system (stack-minus-one — user decisions 2026-09-01).
Pipelines sharing a source or invented blueprint draw from ONE shared
pool, never double-credited; datacores/decryptors/relics net once across
pipelines against stock + in-flight. The index run itself injects no buy
rows and sizes no production — `copies_needed`/`attempts` persist as
informational cycle figures, and the realized replay prices the
CONTINUOUS expectation `1/(P × runs_per_copy × portion)` from the
vintage row, so overbuild cycles never spike per-hull cost and
stock-covered cycles never dip it.

Datacore/decryptor prices in the invention cost are **landed** (venue raw +
that venue's flat ISK/m³ × packaged m³) — the invention lines carry their
own freight, and the freight-in aggregation only reads `material` lines, so
nothing double-counts. Missing prices count 0 and surface as `unpriced`
badges. Lab jobs contend for no slot pool (decision "T2 invention chain").

### Alchemy mechanics (v1.4)

Verified against the live SDE and CCP/forum sources (2026-08-17):

- 17 published "Unrefined X Reaction Formula" reaction blueprints produce
  1 unrefined unit per 21,600s run (vs 200 composite units per 10,800s run
  for the direct formula) from cheap moon goo — e.g. Unrefined Ferrofluid:
  5 Hydrogen Fuel Block + 100 Cadmium + 100 Hafnium, where direct
  Ferrofluid consumes 100 Hafnium + 100 **Dysprosium**.
- The unrefined item reprocesses into the composite plus recovered inputs;
  base outputs come from `typeMaterials` (e.g. Unrefined Ferrofluid → 73
  Ferrofluid + 173 Hafnium).
- Reprocessing follows **scrapmetal rules**: flat yield, max 55% (50%
  structure base × Scrap Metal Processing V); reprocessing rigs and ore
  bonuses do NOT apply. The yield is a user-asserted setting
  (`alchemy_reprocess_yield`, default 0.55) like the class settings.
- At 55% an alchemy slot therefore yields ~40 composite/run/6h vs 200/run/3h
  direct — roughly 10× less slot-efficient. Alchemy is a price play (it
  swaps the rare R64 input for cheap goo), never a throughput play, which is
  why it only ever runs in slots that would otherwise sit idle.
- The 8 mineral alchemy formulas (Unrefined Tritanium etc.) reprocess with
  randomized min/max outputs; their randomized reprocess records are dropped
  at import (`typeMaterials` entries carrying only `randomizedMaterials`), so
  no route ever forms — the formulas themselves import like any other
  reaction blueprint.

### Compressed sourcing mechanics (v1.25)

A compressed type's SDE `typeMaterials` are the base outputs per
`portionSize` input units — 100 for ore and moon ore, 1 for gas (compressed
gas decompresses 1:1). Per input unit, at the asserted yield:

```
per_unit(c, r)          = base_qty(c, r) / portion_size(c) x yield(kind(c))
batch_output(c, r, n)   = floor(n x base_qty(c, r) x yield)        -- n whole batches, floored ONCE over the job
```

`kind` is "ore" (Asteroid category — ore and moon ore alike, the refinery
yield) or "gas" (the Compressed Gas group, the decompression yield —
user-asserted; ruling R1 2026-09-05 kept it a plain setting, default 0.95
since v1.25.1). The floor is applied
**once over the whole job** per material, `floor(n × base × yield)`, as
the client computes a reprocessing run (2026-09-06, reversing ruling R3's
per-batch `n × floor(base × yield)`: a compressed gas batch is one unit
yielding one, so the per-batch floor valued every compressed gas at zero
below a 100% yield and no gas was ever chosen; for ore the two differ by
at most n − 1 units per output).
Candidates are data-derived: `ref_compressible` (compressibleTypes) targets
that are published, of those two kinds, and carry fixed outputs — ice never
qualifies (its outputs are ice products, outside the three source groups)
and Compressed Prismaticite (no outputs) drops out.

**The pass (Phase 7.5)** runs once after the feedback loop has converged,
over R = the demanded raws of groups {18, 427, 711} with a direct buy and a
landed quote p_r (D_r = `recommended_buy_qty`), and C = the candidates
yielding any of them. Every ladder rung (c, venue v, price, volume) whose
landed unit cost l = price + rate_v x m3_c is below sum_r per_unit(c, r) p_r
becomes an LP column (rungs past the volume that could cover the largest
single demand are dead and dropped). The reprocessing tax rides the rung
of ORE and MOON ORE candidates only (decompressing gas is untaxed in the
client — user, 2026-09-06): l also carries tax x sum over ALL outputs of
per_unit(c, m) x price(m) -
charged on leftovers too, at the landed raw price for demanded outputs and
the cached quote (0 when unpriced) for the rest; the chosen type's landed
cost carries the same term on its batch outputs:

```
variables   d_r >= 0 (direct units, cost p_r)     x_{c,v,j} in [0, volume] (cost l)
minimise    sum_r p_r d_r + sum l x
subject to  d_r + sum_{c,v,j} per_unit(c, r) x_{c,v,j} >= D_r     for every r
```

(`scipy.optimize.linprog`, HiGHS.) Surplus is uncounted by construction —
outputs outside R have no column and over-coverage is slack — so the LP can
never buy ore for minerals nobody needs. A moon ore covering a mineral and a
moon material is one column with two coefficients: one LP spans all three
groups. Then, per chosen type: batches = ceil(sum x / portion) on the venue
that took the larger share, re-filled on that venue's ladder
(`costing.fill_ladder`, shrinking to whole filled batches when the ladder
runs out); coverage is allocated per raw cheapest-first up to D_r; a type
survives only while its landed fill cost is **strictly** below sum used x
p_r (the worst offender is dropped and coverage re-allocated until every
survivor earns its place — a tie goes to the raw). Covered raws keep their
demand figures, drop `recommended_buy_qty` to the direct remainder, and carry

```
effective_unit_cost = (direct x p_r + sum_c alloc_{c,r}) / D_r
alloc_{c,r}         = landed_c x used_{c,r} p_r / sum_{r'} used_{c,r'} p_{r'}
```

— each compressed buy's landed cost split across the demand it covers pro
rata by market value; leftovers carry none. The compressed row's
`price_snapshot` is the fill's AVERAGE raw price (sum price x take / units),
so qty x price is the ISK the ladder walk costs and Multibuy, buy totals and
the run snapshot need nothing new. The saving reported is sum covered x p_r
- sum landed_c. Depth is therefore a **fill cost** here — as it is for
every buy (see *Buy fill pricing* below; the "one exception, scoped to
compressed types" clause was struck 2026-09-05 review: fill pricing had
already been extended to every direct buy the same day it was written).

### Buy fill pricing (v1.25, 2026-09-05)

Every bought item's direct quantity is filled by ONE walk over the merged
Jita + structure sell ladder sorted by `(landed, venue)` — landed = price +
that venue's freight-in × m³, hub first on a tie — the remainder last:

```
rungs      = sort(hub rungs at price + hub_rate x m3, structure rungs at price + structure_rate x m3)
fill       = take rungs in order until qty is met
unfilled   = qty - units on the stored ladders        -- priced at the LAST rung walked
             TRUNCATED Jita book (exactly HUB_LADDER_MAX_RUNGS stored rungs,
             so the real book continues): the remainder rides the Jita
             quantity. Otherwise (the whole book was stored, or there is no
             Jita ladder) the remainder is UNSOURCED: no venue, no Multibuy
             block; the *unsourced* badge says so (ruling R5, 2026-09-05)
price_snapshot = (hub cost + structure cost + unfilled x marginal) / qty   -- raw average
```

A rung is skipped when its ESI `min_volume` exceeds the units the walk
would take from it (both ladders store `min_volume` since 2026-09-05; a
10,000-minimum order cannot fill a 300-unit buy). The remainder's landed
cost is the marginal price plus the hub freight rate when the item has a
hub ladder, else the structure rate. The engine folds a remainder into the
Jita quantity ONLY when `fill_merged` names the hub (truncated book);
otherwise `hub_buy_qty` / `structure_buy_qty` stay as filled,
`unfilled_qty` / `unfilled_price` record the rest, and `buy_venue` is
decided from the filled parts alone (nothing filled at all keeps the
Phase 1 venue). Invariant: `hub_buy_qty + structure_buy_qty +
unfilled_qty == recommended_buy_qty`. The freight rates the fill landed
with are persisted on the run (`index_run.freight_in_isk_per_m3`,
`structure_freight_in_isk_per_m3`, 2026-09-05) so the realized view
prices inbound freight at the plan-time vintage, not today's setting
(pre-column runs fall back to live settings).

For one item the direct sub-problem is a fractional covering problem with
independent rung bounds, whose optimum is exactly this greedy walk — so
items with no compressed candidate never enter the LP. Raws that do have
candidates carry their own rung columns (capped at the demand) and one
remainder column at the marginal landed price; the value of covering `q`
units of a raw is what its MOST expensive direct units cost —
`direct_cost(D) − direct_cost(D − q)` on the merged walk — which drives
rung pruning (bound: the raw's remainder landed price), coverage
allocation, the strict-cheaper survival test (each candidate judged last
in, on top of the others' coverage), the saving and `effective_unit_cost =
(direct_cost(direct) + Σ alloc) / D`. Invariant per row: `hub_buy_qty ×
hub_fill_price + structure_buy_qty × structure_fill_price ==
recommended_buy_qty × price_snapshot`. Buildable items flipped to buy
(capacity losers, the savings rule) are fill-priced like raws on the Buy
list, so the build-value section stats read the fill average too — but
the REALIZED view does not follow: `costing.hull_cost` still costs a
capacity-limited item partially flipped to buy as BUILT (its docstring's
stated simplification), so that row's fill figure never enters lag
costing. Stated approximation: a remainder whose last rung walked was a
structure rung carries that structure price under the hub freight rate
whenever the item has a hub ladder. An item with no ladder anywhere keeps
the single quote unbadged.

**Re-solve after pinning (v1.26.1, 2026-09-07):** "one venue per
compressed row" is part of the solve. After each LP pass, a chosen type
the solver spread over both markets, or asked more of than its market
fills in whole batches, is PINNED to its heavier market with a cap and
the LP runs again over the pinned rungs so another candidate — or the
direct raw — covers what the pin gave up. The cap is what that market
FILLS at the wanted quantity (`costing.fill_ladder`, floored to
batches), not the ladder's whole depth: an order whose minimum volume
exceeds a fill's remainder is unfillable there (contract C3), so a
deeper book is no promise the wanted quantity can be taken; a type the
market fills in full keeps the whole depth so the re-solve may grow it.
Pins never loosen (the venue is fixed once, the cap only falls), so the
loop settles in about a pass per pinned type; it runs at most
max(`config.COMPRESSED_LP_PASSES` = 8, candidate types + 1) passes,
after which the last solution stands. The whole-batch re-fill then
shrinks a buy until the market fills all of it (a smaller fill can run
short again on a min-volume order) — so `compressed_wanted_qty`
(ruling R6, 2026-09-05) equals the buy on rows planned since unless the
pass cap was hit; the *cut short* badge it drove is retired, and the
compressed badge's tooltip states the figure whenever the two differ.

**Partly wanted batch (v1.26.1, 2026-09-07):** the LP's continuous take
of a type rounds UP to whole batches only when the last batch earns its
place: its landed cost (the rungs it adds, freight, the ore tax) must be
below what the direct units its wanted fraction displaces would cost —
the dearest units of each raw's remaining direct buy at the LP's
coverage, priced by the merged fill (the survivor loop's
`displaced_value`; a raw the other takes already over-cover counts
nothing — surplus is worth nothing, decision 2026-09-05). Otherwise the
type rounds down, those units stay direct, and the recorded wanted
quantity is the buy. (A first cut valued the fraction at each raw's
deepest stored rung; on real books that rung is an outlier price and
nearly every batch passed.)
v1.25–v1.26.0 rounded up unconditionally; the re-solve made it visible
(a 0.22-unit gap another ore was asked to cover bought a 300,000 ISK
Spodumain batch to displace 780 ISK of direct Tritanium — refute lane).

### Worked verification

Hulk, ME10 / TE20, in a Sotiyo in nullsec, with a Large Ship ME rig fitted:

- Construction Blocks: `150 × 0.90 × 0.99 = 133.65 → 134` ✓
- Build time before skills: `240,000s × 0.80 × 0.70 = 37.33h` ✓ — the
  planner then multiplies in skill_time_mult (default all-V: Industry 0.80 ×
  Adv Industry 0.85 × Laser Physics 0.95 × Gallente Starship Engineering
  0.95 = 0.6137 → 22.9h planned).
- No rig factor was applied because the governing class's asserted ME-rig
  tier was `none`. (Game background: a Large Ship rig would not cover an
  Exhumer anyway — which is why asserting tiers per class is the user's
  responsibility.)

---

## 6. Data Model

Reference tables are described in §4. Application state follows.

**Schema version and the pre-upgrade snapshot.** `store.SCHEMA_VERSION` is
stamped into `PRAGMA user_version` after a successful migration, and a build
refuses a database a NEWER build wrote. Before its first migration an
existing database is snapshotted to
`backups/magoo-pre-<version>-s<schema>.sqlite`, named after
`magoo.__version__` and the schema it came from (since 2026-10-31; the
pruner keeps only names of that shape, so a hand-named snapshot survives)
and never overwritten — so a second migration from the SAME schema under
one version string writes no fresh snapshot: a schema-changing release
should still **stamp the version before the build is run against
`data/magoo.sqlite`**, and the migrated database cannot be opened by the
installed build it was migrated from. The same applies to the `magoo` /
`magoo-dev` launch entries, which use the real data dir — preview a
schema-changing branch against a scratch copy instead.

### Pipelines

**`pipeline`**

| Column | Notes |
|---|---|
| `pipeline_id` | PK |
| `name` | |
| `final_product_type_id` | |
| `output_qty_per_run` | Desired finished output per index run |
| `is_active` | Inactive pipelines excluded from planning (cost history stays attributable) |
| `runs_per_bpc` | v1.1: runs on the final's blueprint copy — caps runs/job and is the batch rounding unit; NULL = uncapped. v1.22: MATERIALIZED from the invention math while `use_invention` is on |
| `bpc_cost_isk` | v1.5: all-in ISK per BPC, amortized per hull as bpc_cost_isk ÷ runs_per_bpc. v1.22: ignored while `use_invention` is on (the computed invention cost replaces it; greyed out in the UI) |
| `invention_source_blueprint_id` | 2026-08-31: the chosen source for a multi-source final — a relic TYPE id (T3 tiers) or a T1 blueprint id (the seven multi-T1 targets). NULL = auto (single-source). An invalid/vanished choice behaves as a stale config (bpc fallback + the reduced Off control) |
| `use_invention`, `decryptor_type_id` | v1.22: the pipeline's invention choice (`decryptor_type_id` NULL = no decryptor). Enabling/changing it materializes the derived values at CONFIG time — runs into `runs_per_bpc`, invented ME/TE into the T2 blueprint's `blueprint_setting` — so the resolver chain and the planning path are untouched; disabling restores the stashed runs and the paste-contract ME/TE defaults. The paste updates only the quantity of an invention pipeline. A stale choice (SDE drift removes the source, or the final has several sources) silently falls back to `bpc_cost_isk`, and the Pipelines page keeps the Off control reachable for it |
| `manual_runs_per_bpc` | v1.22 review: the user's own runs_per_bpc, stashed on the OFF→ON toggle (kept across decryptor changes). The manual-BPC amortization fallback (`costing.bpc_divisor`) divides by THIS while `use_invention` is on, so toggling invention can never reprice pre-invention realized history; turning invention off restores it into `runs_per_bpc` |
| `created_at`, `modified_at` | |

**`index_run_invention`** (v1.22) — the invention economics persisted with
each planned run, one row per invention-enabled pipeline whose final had
runs allocated: the source (`t1_blueprint_id` — a T1 blueprint or, since
2026-08-31, a relic type id), decryptor, skill-applied probability,
invented ME/TE/runs-per-copy, copies_needed, attempts, the datacores JSON
(`[[type_id, qty_per_attempt, landed_price|null], …]` — carries the relic
consumable triple for relic sources), decryptor price,
both per-attempt fees (copy fee 0 for relics), and cost_per_run (schema 5
dropped the never-read `copies_needed`/`attempts` sizing figures;
`cost_per_run` itself is persisted but UNREAD — the replay recomputes the
figure from the row's inputs; noted 2026-09-05 review, kept as a
human-readable audit column). Nothing
on the run pages renders it (user ruling 2026-09-01: no invention
information inside Index Runs); it exists to give lag costing a stable
vintage — the realized `hull_cost` reads THIS row (suppressing the `bpc`
line), never the live pipeline config or today's prices. Written for
every resolving invention pipeline of the run, a slot-starved final
included. Deleted with its run or its pipeline.

> **No stored BOM.** The build chain is re-derived on every planning pass
> (§7 Phase 2). There is deliberately no stage table and no per-item build/buy
> override.

**`pool_character`** — who contributes to the shared pool.

| Column | Notes |
|---|---|
| `character_id` | PK |
| `character_name` | |
| `include_assets` | Count this character's wallet toward buying power (stock is corp-scope since 2026-08-20) |
| `include_job_slots` | Count this character's PERSONAL jobs toward slot occupancy (2026-08-25: corp-feed jobs count under the corp's `count_jobs` toggle instead — the corp feed runs first and claims corp jobs in the dedup). Since v1.29 revision 6 (2026-09-28) planning never subtracts running jobs from the pools (amended 2026-10-31, ruling (a): the alchemy profit tail alone nets this cycle's still-running reaction jobs out of its capacity), so the toggle is planning-inert: it gates only the ESI update's active-job count (the flash and the dashboard). Kept, and relabelled **Count active jobs** on the ESI tab (the corp column reads **Count jobs**) |
| `count_assets` | 2026-08-25: opt this character's PERSONAL hangars into stock on hand (default 0) |
| `count_sales` | v1.27.0: pull this character's sell orders, sale transactions and contracts for the Ledger and count them (default 1; honoured at read time — a character switched off also stops carrying its corporation's wallet sales that only its own feed reports) |
| `count_buys` | v1.29 (2026-09-28): count this character's wallet buys and accepted item exchanges as purchases on the Buy tab (default 1). Honoured at READ time only (`store.buys_enabled_owners`, in `buying.assign_purchases`): the wallet and contract feeds are read while `count_sales` OR `count_buys` is on, and buys are always stored, because the transactions cursor is shared — skipping the write would move it past buys no later toggle could recover |

**`esi_corp`** — corporations reachable through the pool (ESI tab); upserted
on every ESI refresh, `count_assets` is user state and survives; rows pruned
when every member has left the pool.

| Column | Notes |
|---|---|
| `corporation_id` | PK |
| `corporation_name` | From the public corp endpoint |
| `count_assets` | Default 1; 0 = this corp's hangars don't feed stock (the assets pull is skipped) |
| `count_wallet` | Default 1; 0 = this corp's ISK leaves the buying-power line (wallets pull skipped) |
| `count_jobs` | Default 1; on = every corp-feed job counts toward in-progress stock AND the active-job count (slot netting until v1.29 revision 6; corp ESI carries installer + end date, so corp auth alone covers corp-hangar jobs); 0 = the pull is skipped (pool characters' own jobs still arrive via their character feed, then gated by `include_job_slots`) |
| `assets_via` / `jobs_via` / `wallet_via` | character_id that answered the endpoint family (NULL = no role or skipped) |
| `asset_rows` / `job_rows` | Rows returned at the last refresh (pull diagnostics) |
| `refreshed_at` | |
| `count_sales` | v1.27.0: pull this corporation's sell orders, wallet sales (7 divisions) and issued contracts for the Ledger and count them (default 1; read-time too). Its sales provenance lives in `sales_pull`, not here |
| `count_net_worth` | Schema 15 (2026-12-03): count this corporation on the Net Worth tab (default 1) — independent of every toggle above; off skips its capture pulls and, at read time, leaves its stored history out of the graph; snapshots taken while it is off carry its last stored value rows forward (hidden while off, flat once back on). The same column, with the same meaning, sits on `pool_character` |
| `count_buys` | v1.29 (2026-09-28): count this corporation's wallet buys and accepted item exchanges as purchases (default 1; read time only, as for characters). A corporation with no `esi_corp` row but buys on record counts as on |

### Settings

**`settings`** — single row. The column DEFAULTs below are the neutral
engine baseline (the tests run on them). A NEW install does not start
there: `store.FIRST_RUN_PROFILE` (2026-09-05) — the author's working
configuration — is layered onto the freshly seeded settings row, class
rows and blacklist by `ensure_schema(conn, profile=…)` exactly once, on a
database that had no settings row yet; the three app-path callers (web,
desktop preflight, ESI CLI) pass it. An existing database is never touched,
so a user's own settings survive every update. The profile: 1% stockpile
buffer and purchase margin, 800 h run window, 544 composite extra runs,
540/540 slot pools, alchemy on at 65 jobs per type, broker standings
4.82/8.09, freight in/out 900/750 ISK/m³, capital broker 1.5% / movement
25 M / SCC 0.5%; every class in a −0.5 system at index 0.14% — Sotiyo with
T2 ME/TE rigs for every manufacturing class, Tatara T2 for reactions,
the lab classes on the Sotiyo with a T2 cost rig;
Tools blacklisted.

| Column | Default |
|---|---|
| `stockpile_buffer` | 0.05 — fraction (0.001–0.1); renamed/rescaled from stockpile_buffer_percent |
| `max_run_duration_hours` | 24.0 |
| `composite_reaction_extra_runs` | 1 |
| `price_region_id` | 10000002 (The Forge) — hub quotes come from its hub station, and (since 2026-08-23) raw leaves with no hub-station order take this same region's region-wide best order (the v1.9 `npc_goods_region_id` column was merged into it and dropped) |
| `price_source` | sell — the ESI order side the hub refresh pulls; since v1.26 derived on save from `hub_price_basis` ('buy' only under max_buy) |
| `hub_price_basis` / `structure_price_basis` | ladder / ladder (v1.26) — per market: `ladder` walks the sell book for the quantity bought, `min_sell` / `max_buy` price any quantity at the best order (one unbounded synthetic rung); the structure's buy orders are cached by every structure refresh (`market_price` source 'structure_buy') |
| `manufacturing_slots` / `reaction_slots` | 10 / 10 — user-entered pools (v1.1) |
| seven industry skill levels (`skill_industry` … `skill_science`, `skill_outpost_construction`) | 5 — user-entered, feed job time only (v1.1; Outpost Construction split out of the science level in v1.9) |
| `count_fitted_stock` | 0 — ESI stock excludes assets fitted to / loaded in ships and structures (module, rig, subsystem, service, fuel, core, drone, fighter slots/bays) and assets deployed in space (singletons located in a solar system) unless on (v1.9) |
| `default_intermediate_me` / `default_intermediate_te` | 10 / 20 — blueprints without an explicit setting |
| `input_purchase_margin` | 0.05 — extra raw materials bought vs. allocated-job consumption |
| `alchemy_enabled` | 0 (v1.4) |
| `alchemy_reprocess_yield` | 0.55 — scrapmetal cap; user-asserted, fold reprocessing tax in |
| `max_alchemy_jobs_per_type` | 4 — per unrefined formula per plan, savings and for-sale jobs together (schema 14); the profit tail also counts the formula's jobs installed this cycle toward it (the savings moves are deficit-bounded and need no such count); 0 disables |
| `alchemy_for_profit` | 0 (schema 14, 2026-10-30) — with alchemy on, Phase 6.5 ends by filling the reaction slots still free with unrefined reactions whose composite sells in Jita at a profit (§7 Phase 6.5); the routes ticked in `alchemy_blacklist` never run |
| `skill_accounting` / `skill_broker_relations` | 5 / 5 — sell-side fees (v1.5) |
| `standing_broker_faction` / `standing_broker_corp` | 0.0 — NPC broker fee |
| `freight_in_isk_per_m3` / `freight_out_isk_per_m3` | 0.0 — flat courier rates: "Courier Highsec Market → Industry Hub" (bought materials in) and "Courier Industry Hub → High Sec Market" (finished products out); freight-in is the Jita leg since v1.10 |
| `structure_freight_in_isk_per_m3` | 0.0 — "Courier Null Sec Market → Industry Hub": flat ISK/m³ from the structure market (C-J6) to the industry system (v1.10); on an EXISTING database seeded once as a copy of the Jita rate when the column is added, so a configured Jita rate never makes the structure look freight-free by default |
| `freight_in_default_isk_per_m3` | 0.0 — "Default Inbound Freight" (v1.29 revision 4, user ruling 2026-09-28): flat ISK/m³ for a purchase at neither Jita 4-4 nor the structure market (venue `other`: another station or structure, a contract handed over elsewhere, no location); `Settings.freight_in_rate('other')` returns it. Blank reads 0, a negative clamps to 0, a bad number saves nothing. NOT seeded from the Jita rate on an existing database, so until it is set such purchases carry no freight (the help text says so). A save re-runs the purchase matching pass |
| `compressed_minerals_enabled`, `compressed_moon_enabled`, `compressed_gas_enabled` | 0 each — v1.25: one toggle per raw group (minerals / moon materials / gas): buy the compressed form and reprocess when cheaper landed (the author's first-run profile turns all three on). Replaced the single `compressed_sourcing_enabled` flag the same day; the migration copies it into all three, then drops it |
| `compressed_ore_yield` | 0.9063 — refinery yield for compressed ore and moon ore; user-asserted, pure yield (default was 0.75 until v1.25.1: the maintainer's refinery figure, user 2026-09-06) |
| `compressed_gas_yield` | 0.95 — decompression yield for compressed gas; user-asserted, pure yield (default was 0.60 until v1.25.1) |
| `compressed_reprocess_tax` | 0.04 (0.0 until v1.25.1) — the refinery owner's / NPC station's reprocessing tax as a fraction of every output's value (leftovers included) when refining compressed ore and moon ore; gas decompression is untaxed (2026-09-06); explicit since 2026-09-05 |
| `structure_buy_enabled` | 1 — compare inputs against the structure market's sell ladder; off = every input priced from the hub, as before v1.10 |
| `capital_market_mode` / `capital_structure_id` | cj6 / NULL (v1.6) |
| `capital_sales_tax` / `capital_broker_rate` | 0.0337 / 0.01 (v1.6) |
| `capital_movement_cost_isk` | 0.0 — replaces freight-out for capital-priced hulls |
| `capital_scc_surcharge` | 0.015 — SCC on market sales (all sales since 2026-08-20) |
| `industry_scc_surcharge` | 0.04 — SCC on job installation cost (2026-08-21) |
| `esi_client_id` / `esi_client_secret` | Vestigial since v1.21 — the client ID ships in config and the secret is wiped on upgrade |

**`tracked_system`** — `solar_system_id`. Assets outside these do not count
(an empty list means no filter — everything counts).

**`blacklist_category`** / **`blacklist_item`** — the production blacklist
(v1.3): category keys (mapped to product groups in
`config.BLACKLIST_CATEGORIES`) and individual type IDs the user has marked
*buy, don't build*.

**`alchemy_blacklist`** (schema 14, 2026-10-30) — `composite_type_id`, the
key of `refdata.alchemy_routes`: routes the alchemy pass never installs
jobs for, savings or for-sale. Unrefined stock already on hand still
credits its composite (it is stock, not a job). Saved from the Settings
form's "Never run" grid; the hidden `alchemy_blacklist_present` marker says
the grid was rendered, so a form served before the game data was
downloaded never clears the list.

**`index_run_price_set`** (user ruling 2026-12-11) — one row per run:
`index_run_id` (PK), `run_number`, `run_opened`, `priced_at`, `stamps`,
`payload`. The prices the run's DECISIONS were last made at — the whole
price side of the engine's `Snapshot` as one JSON document
(`engine.price_inputs`: `prices`, `adjusted_prices`, `buy_venue`,
`structure_units_cheaper`, `hub_prices`, `structure_prices`,
`region_wide`, both venues' `sell_ladders`, the finals' `sell_quotes`;
`v: 1`) plus `splits`, the build / buy splits decided at them
(`engine.decided_splits`: per split row, the units the market beat the
build on, the units left to build, and the units of the row already
installed this cycle). Written whenever a run is decided at today's
prices (a new run, Re-Plan @ Today's $$$, or an ▶ Update stock that
found no usable set) and read by ▶ Update stock — which ADDS to
`splits` the split of a row it splits for the first time (a line
raised, a special order added since the run was decided:
`store.add_run_price_splits`; a split on record is never replaced —
2026-12-19) — **inside the plan's
own transaction** (`plan_index_run(save_price_set=)` →
`store.write_run_price_set`, no commit of its own; review 2026-12-11:
saved after the plan, a failed save left the previous set stamped on a
run decided at today's, and the next ▶ Update stock undid the
re-plan). `priced_at` is that decision's time
(`stamps` the price caches' ages then); an ▶ Update stock that had to
take today's price for types the set never priced saves the merged set
back with `priced_at` unchanged. `run_number` + `run_opened` (the
run's `opened_at` when the set was saved) identify the run the set was
taken for: `index_run_id` is reused when the newest
run is discarded and the next planned, and a set whose stamp does not
match the run is never used (`store.run_price_set`). Only the two
newest runs keep a set (`PRICE_SETS_KEPT` — the open run and, for
Reopen, the one before it); discarding a run drops its set. Additive
(`CREATE TABLE IF NOT EXISTS`, no `_MIGRATIONS` entry): `SCHEMA_VERSION`
stays 15 and an older build ignores the table.

**`alchemy_hold`** / **`alchemy_hold_release`** (schema 14, user rulings
2026-10-31; rebuilt after the review of the same day) — one row per
(run, composite) a plan proposed for-sale alchemy jobs on, storing
ANCHORS only: `planned_qty` (the plan's proposal in composite units at
the last write before installs — a display and fallback figure),
`route_unit_cost` (with `cost_from_fills`: 1 when it came from a plan that
priced an input at a fill, so a later plan that buys nothing of the
route keeps it), `anchored_at` (the plan's snapshot time at the row's
first write — a formula job started at or before it is the chain's
whatever the record shows later, a late install of the previous run
included; one started after it belongs to this plan and FREEZES the
row), `baseline_units` (the pre-anchor installed units at the last
write; display — the reader re-derives them), `chain_units` (baseline +
the plan's savings jobs' units: of the jobs started after the anchor the
first `chain_units − baseline_units` units are the chain's, the rest the
hold's for-sale jobs) and `yield_`.
What the hold hides, whether its jobs delivered and whether it is live
are DERIVED at read time by `magoo/holds.py` from `industry_job`,
`index_run` and the release rows — nothing stored can go stale. Written
only by the plan's persist (`holds.write_plan_holds`: the row follows the
plan while the window shows no job started after its anchor, is frozen
once one does, is never deleted by a plan); `ON DELETE CASCADE` with the run,
and `web.run_delete` refuses a run whose rows show installs or releases.
A release is `qty`, `source` 'market' / 'contract' / 'manual', the sale's
`ref_id`, `unit_price` (a by-hand release's entered price, NULL for
none), `location_id`, `released_at` and `unit_cost` (the hold's route
cost at match time, so the Ledger never re-costs history); one (sale,
hold) pair is one row (partial UNIQUE index `alchemy_hold_release_sale`,
created by the migrations after a dedupe); `alchemy_releases` feeds the
Ledger's alchemy section (§7 Phase 6.5).

**`blueprint_setting`** — per-blueprint assumptions. **Explicit values always
take priority over the global intermediate ME/TE defaults**
(`default_intermediate_me`/`te`), so the user can plan against research levels
not yet achieved. Blueprint ME/TE is user-entered — never read from ESI (the
owned-blueprint step was struck 2026-08-20).

| Column | Notes |
|---|---|
| `blueprint_id` | PK |
| `me_level`, `te_level` | |

**`class_setting`** — global build settings per item class (design change
2026-08-15: replaces the earlier `facility` / `facility_rig` /
`category_facility` model). The user asserts, once per class, where that class
of items is built and what rigs the structure carries — no named facilities,
no per-rig fitting, no applicability filtering at planning time.

Item classes (classification precedence in `industry.classify_item`):
`capital_ships` (Dreadnought, Carrier, Capital Industrial, Force Auxiliary,
Lancer Dreadnought, Command Carrier, Titan, Supercarrier — note Freighters
count as T1 ships and Jump Freighters as T2 ships, per CCP's own size
filters), `t2_ships` (tech level ≥ 2), `t1_ships`, `basic_capital_components`
(group 873), `advanced_components` (groups 334, 913, 964), `structures`
(v1.9: categories 65 Upwell structures and 66 Standup rigs/modules plus
group 536 Structure Components — the Upwell/Standup/component subset of
CCP's "Structures" rig target filter 12, which additionally spans Starbase
23, Infrastructure Upgrades 39, Sovereignty Structures 40, Fuel Blocks 1136
and Skyhooks 4736, all left in `other` by decision; seeded as a copy of the
user's `other` row on existing databases),
`reactions` (classified by blueprint activity), `other` (fallback).

| Column | Notes |
|---|---|
| `item_class` | PK — one of the classes above |
| `structure_type_id` | Null = NPC station (no bonuses, no rigs) |
| `security` | Chosen as a High/Low/Null band (2026-08-20 dropdown), stored as a canonical status; determines the rig band multiplier |
| `me_rig` | none / t1 / t2 / thukker (thukker: component classes and, from v1.9, structures — the XL Thukker rig covers the Structures filter at the standard −2.0 leg) |
| `te_rig` | none / t1 / t2 / thukker |
| `system_cost_index` | |
| `tax_rate` | |

Standard rig magnitudes (verified in live data for both engineering and
reaction rigs): ME −2.0% (T1) / −2.4% (T2), TE −20% (T1) / −24% (T2), scaled
by the rig family's security band. The Thukker tier (component classes and,
since v1.9, the structures class) is ME −3.7% on capital-component groups
873/913 and −2.0% on plain components 334/964 and on structures, TE −20%,
on its own 0.1/1.9/0.1 bands.
Structure bonuses are read from the structure type's own attributes via
`industryModifierSources`.

### Index runs

**`index_run`**

| Column | Notes |
|---|---|
| `index_run_id` | PK |
| `run_number` | Sequential, UNIQUE-indexed (2026-08-20, vs the duplicate-number race) |
| `planned_start`, `actual_start`, `planned_end` | `planned_start` = when the plan was last computed: since v1.29 revision 6 (user ruling 2026-09-28) a re-plan in place (`engine.plan_index_run(…, replace_index_run_id=)`) moves it to the fetched_at of the ESI snapshot the plan read (`datetime('now')` when that reads later than now or the Snapshot carries none — review 2026-09-28, so a ▶ Plan from a stored snapshot never moves the cut past purchases that snapshot did not see) on every ESI update and ▶ Plan while the run is open; a new run (▶ Plan after Mark executed) is stamped the same way — the snapshot's fetched_at, never later than now (pre-release review 2026-09-30: stamping `datetime('now')` classed purchases made between Mark executed and ▶ Plan as stock the plan had netted, and a second ▶ Plan moved the cut backwards), so a new run's `planned_start` can sit before its `opened_at` — costing's pre-plan cut and the pages read it |
| `opened_at` | v1.29 revision 6 (an ALTER in `_MIGRATIONS` under schema 12, no version bump): when the run was first planned — the engine INSERT writes `datetime('now')`; the replace sets `opened_at = COALESCE(opened_at, planned_start)` in the SAME UPDATE that moves `planned_start` (SQLite evaluates SET against the old row, so a legacy open run keeps its original opening) and never touches it otherwise. `buying.buying_windows` opens a run's first window (no executed run before it) at `COALESCE(opened_at, planned_start)`, so re-planning never empties the cycle's window. NULL on runs planned before the column |
| `opening_buy_total_isk`, `opening_buys_unpriced` | User ruling 2026-10-24 (ALTERs in `_MIGRATIONS` under the unreleased schema 13, no bump): what the run's OPENING plan asked the user to buy — `Σ recommended_buy_qty × price_snapshot` over every persisted row (an unpriced row 0) and the count of unpriced buy rows — written by `engine.plan_index_run`'s INSERT path only; `_replace_run_row` never touches them, so the in-place re-plans that net bought stock leave the opening figure while the live sum (the run's own pages' Buy total, the wallet check) shrinks. The Index Runs list shows the opening figure; NULL on runs opened before the columns, where the list falls back to the live sum and badges the row `latest` |
| `compressed_saving_isk` | v1.25: landed ISK the compressed sourcing pass saved vs buying the covered raws direct at plan time (NULL when it changed nothing) |
| `hub_price_basis` / `structure_price_basis` | v1.26: the pricing bases the run was planned under (NULL on older runs: ladder) |
| `manufacturing_slots_available`, `reaction_slots_available` | v1.27.1 (schema 11): the slot pools the run was planned and capped against — since v1.29 revision 6 (user ruling 2026-09-28) the settings' pools unchanged (`engine.snapshot_from_state`; rows planned before hold the settings' pools less the multi-cycle jobs then running past the next run); the run page's strip denominator. NULL on older runs (the page shows the settings' pools) |
| `freight_in_isk_per_m3`, `structure_freight_in_isk_per_m3` | 2026-09-05 review: the plan-time freight-in rates (Jita leg, structure leg) the fill landed with — `costing.hull_cost` prices inbound freight at this vintage; NULL on pre-column runs falls back to live settings |
| `freight_in_default_isk_per_m3` | v1.29 revision 4 (2026-09-28): the plan-time default inbound rate (venue `other`), written by `engine.plan_index_run` (0 is stored as 0.0, not NULL) and read by `costing._run_freight_rates`, `web._run_buy_rates` and the matcher's ore conversion; NULL on runs planned before the column falls back to the live setting — the same vintage rule as its two siblings |
| `structure_market_id` | v1.29 revision 4 review (2026-09-28): the structure market (`settings.structure_market()`) the run was planned against, written by `engine.plan_index_run`; an EXECUTED run's purchases are classed hub / structure / other against it (`buying.BuyWindow.structure_market_id` → `purchase_venue`). NULL on older runs, and ignored on the open run: the live setting. The Buy and Profit tabs still NAME the structure leg by the live setting's label |
| `status` | planned / active / complete |
| `completed_at` | v1.5: stamped on "Mark executed" — lag costing walks completed runs only |
| `wallet_character_isk`, `wallet_corporation_isk` | ISK snapshot at plan time (buying-power check) |

**`index_run_item`** — one row per item, **merged across all active pipelines**.
The core output table.

| Column | Notes |
|---|---|
| `index_run_item_id` | PK |
| `index_run_id` | FK |
| `type_id` | |
| `on_hand_qty` | The stock the plan netted: ESI assets in tracked systems, plus — since v1.29 revision 6 — what hangar compressed ore reprocesses into (`on_hand_from_ore_qty` is inside it) |
| `on_hand_from_ore_qty` | v1.29 revision 6 (user ruling 2026-09-28; an ALTER in `_MIGRATIONS` under schema 12, no version bump): the part of `on_hand_qty` credited from hangar compressed ore / moon ore / gas at the asserted yields (`industry.refined_equivalents`, §7 Phase 1). 0 when nothing is credited and on compressed ore rows (they never net hangar ore); NULL on runs planned before the column, read as 0. Hangar-only stock = `on_hand_qty − on_hand_from_ore_qty` (the Buy tab's On Hand title and the Stockpile's On hand title break it out) |
| `in_progress_qty` | Output of active jobs — counts as stock |
| `target_stock_qty` | `cycle_need_qty × (1 + buffer)` since 2026-09-09 (the merged minimum × (1 + buffer) before), prorated by the feedback loop to the consumers holding jobs, plus the composite extra-runs adder |
| `deficit_qty` | `max(0, target + cycle_need − on_hand − in_progress)` (`merged_min` in that term until 2026-09-09); final products (v1.29 revision 7, 2026-09-29 — `engine._final_wave`): `wave_left + max(0, component share − free_stock)` in Phase 4 and `wave_left + max(0, other pipelines' allocated draw − free_stock)` in the feedback loop, where `wave_left` = the requested wave less what was installed this cycle and `free_stock = max(0, on_hand + in_progress − wave_credit)` (§7 Phase 4). Before revision 7: Phase 4 seeded `= target` and the loop re-sized a dual-role final to `requested + max(0, draw − on_hand − in_progress)` (review 2026-09-05, A1) |
| `installed_qty` | v1.29 revision 7 (user ruling 2026-09-29; an ALTER in `_MIGRATIONS` under schema 12, no version bump): units of this type whose jobs STARTED after the plan's cycle cut (`engine._installed_this_cycle` over `esi_snapshot.job_starts`, delivered jobs included). Written on every row, 0 when none; NULL only on rows planned before the column, read as 0. A final nets it from its wave (§7 Phase 4); on every row it also keeps the row a consumer "holding jobs" for the R7 target proration and the composite extra-runs adder; `costing.hull_cost` adds it to the executed run's PLANNED hull count and to the started figure that is the Units fallback where the `industry_job` record does not reach the run (since the 2026-10-24 ruling Units are the record's). The UI shows it for finals only (Industry Jobs' `installed N/M` badge, the deficit dialog's "already installed this cycle" row) |
| `requested_qty`, `wave_qty` | v1.29 revision 7 fix pass (2026-09-29; ALTERs under schema 12, no version bump): `requested_qty` is the pipelines' direct request (0 on non-finals); `wave_qty` is the wave `engine._final_wave` sized a final against (`engine._wave_units`: the request, or once part of it is installed the whole blueprint copies it was planned at), NULL on non-finals. The Industry Jobs badge reads `installed N/M` with M = `wave_qty` and N = `installed_qty` capped at it (8 requested on 10-run copies, one copy installed: `10/10`, not `10/8`; units installed beyond the wave are named in the title as stock), and the deficit dialog builds a final's rows from them (requested, + rest of the whole copies, − installed, + other pipelines' draw beyond free stock), naming other pipelines only when that last term is nonzero. Both NULL on rows planned before the columns: the badge falls back to `target_stock_qty` and the dialog to its target-based rows |
| `recommended_action` | buy / build / both — `both` when jobs build part and the rest is bought (a capacity loser, or since v1.26 an item the market beats on part of its quantity) |
| `blueprint_id`, `activity_id` | Activity selects the slot pool |
| `time_per_run` | ME/TE/facility adjusted |
| `portion_size` | |
| `max_runs_per_job` | `floor(window / time_per_run)`, capped by the 30-day game ceiling and runs-per-BPC (see Phase 5) |
| `total_runs_needed` | `ceil(deficit / portion_size)`, whole copies for a sub-capital ship with runs per BPC; v1.26: re-sized to the units the market did not beat (`_resize_build`, the same `_runs_for_units` rounding) |
| `jobs_needed_unconstrained` | `ceil(total_runs_needed / max_runs_per_job)` |
| `jobs_allocated` | Post-MILP |
| `runs_allocated`, `recommended_build_qty` | |
| `recommended_buy_qty` | v1.26: `market_buy_qty` + the capacity shortfall capped at `market_fallback_qty` (the whole shortfall when no ladder or quote was known; never for finals) |
| `build_savings_per_unit` | MILP objective coefficient: the landed buy price − the chain cost; v1.26: the BUILT units' saving against the dearer rungs, NULL when no dearer rung exists (ranked with the unpriced, never bought) or when the item is unpriced |
| `capacity_limited` | Allocation < need |
| `low_stock` | Won't sustain next run |
| `price_snapshot` | Cost basis at this run — the CHOSEN venue's raw best price (v1.10); since v1.25 fill pricing the blended raw fill average over the whole direct quantity (rows with `hub_buy_qty` NULL keep the single quote) |
| `price_region_wide` | v1.9: price_snapshot was a region-wide fallback quote (hub-quote provenance only) |
| `buy_venue` | v1.10: `hub` / `structure` / NULL (unpriced; NULL on pre-v1.10 rows = hub); v1.25: `split` when the fill spans both markets — plan-time venue of price_snapshot |
| `structure_units_cheaper` | v1.10, structure buys: units of the structure's sell ladder landing at or below the hub landed price; on single-quote pages (pre-v1.25 runs, the Planning tab, the Invention tab) the venue cell reads "Jita Z · C-J6 X" and Multibuy splits the same way when `recommended_buy_qty` exceeds it (v1.26.1; a *shallow* badge before) — since v1.25 the engine NULLs it on every fill-priced row |
| `depth`, `item_class`, `merged_min_qty` | Merged chain depth (display), class, one cycle's consumption as the merged BOM rounds it (the pipeline-share attribution basis) |
| `cycle_need_qty` | v1.27.1 (schema 10): one cycle's consumption at the jobs' own rounding (Phase 3.5) — the target and deficit basis; ≥ `merged_min_qty` within one pipeline, possibly below it where pipelines share a consumer (the pass merges before rounding); NULL on runs planned before it existed (the Stockpile tab then shows `merged_min_qty`) |
| `unit_install_fee` | v1.5: hypothetical per-unit install fee snapshotted for every buildable |
| `savings_unpriced_inputs` | Unpriced raw leaves in the savings chain (UI badge) |
| `unit_chain_cost` | 2026-08-23: the vertically-integrated chain cost per unit behind `build_savings_per_unit` (savings = landed buy price − this); NULL on older rows, which the run page recovers as price − savings |
| `alchemy_for_type_id` | v1.4, unrefined rows: the composite this route feeds |
| `direct_unit_cost` / `alchemy_unit_cost` | v1.4, composite rows: the route comparison |
| `alchemy_output_qty` | v1.4: composite units expected from this cycle's alchemy jobs — the savings moves' output only; for-sale jobs never count here |
| `alchemy_credit_qty` | v1.4: units credited from unrefined stock/jobs at the yield |
| `alchemy_profit_jobs` | schema 14, unrefined rows: of the row's jobs, how many were added FOR SALE by the profit tail (0 on every other row) |
| `alchemy_sale_net_unit` / `alchemy_route_unit_cost` | schema 14, unrefined rows with for-sale jobs: the net Jita proceeds per composite unit they were judged against (hub quote less sales tax, broker fee, SCC and freight-out) and the route's cost per composite unit as the profit tail priced it — stamped on the unrefined row because the composite need not be a plan row at all |
| `held_for_sale_qty` / `held_from_credit_qty` | schema 14 (user rulings 2026-10-31), composite rows: the units of this composite's stock the live for-sale holds hid from the plan — the formula's unrefined pool first (on hand + in flight at the Settings yield; only the credited part comes off In jobs), then the hangar — and the part of that figure that came out of the credit (the Stockpile tab annotates In jobs with it and On hand with the rest); NULL where no hold applied or before the columns |
| `compressed_outputs` | v1.25, compressed buy rows: json `[[material_id, units out at the yield, units used to cover demand], ...]` — what the purchase is for |
| `compressed_ladder_units`, `compressed_fill_orders` | v1.25, compressed buy rows: units on the chosen venue's ladder at plan time and orders the fill walked (the badge tooltip) |
| `compressed_wanted_qty` | 2026-09-05 review (R6), compressed buy rows: the quantity the LP wanted before the whole-batch re-fill. Since v1.26.1 the re-solve keeps it equal to `recommended_buy_qty` unless the pass cap was hit (a deliberate round-down of a partly wanted batch records the buy); rows planned before may exceed the buy; the compressed badge's tooltip states the figure whenever the two differ (no badge). NULL on pre-column rows |
| `market_buy_qty` | v1.26: units of a buildable item bought because their sell-ladder rungs land at or below its chain cost (the fill-aware rule); the jobs build the rest. 0 on pre-column rows and on whole buys |
| `market_fallback_qty` | v1.26: units the walked book could still supply beyond `market_buy_qty` — the dearer rungs, plus (review 2026-12-05) the cheap rungs a saturating reaction's whole-job clamp declined — the only purchase fallback a capacity shortfall may take; NULL when no ladder or quote was known (the single-quote rule stood) |
| `compressed_covered_qty` | v1.25, raw rows: units of this cycle's purchase covered by reprocessing compressed buys (`recommended_buy_qty` is the direct remainder) |
| `effective_unit_cost` | v1.25, raw rows: blended LANDED per-unit cost (direct share at its landed quote + allocated compressed cost) the realized costing prices the raw at; NULL when nothing was covered |
| `hub_buy_qty`, `hub_fill_price`, `hub_fill_orders` | v1.25 fill pricing: units bought at Jita (the unfilled remainder included ONLY when Jita's stored book was truncated — ruling R5 2026-09-05), their average raw fill price and the orders walked; `hub_buy_qty` NULL = a row priced before fill pricing / with no ladder anywhere (its `buy_venue` says it all) |
| `structure_buy_qty`, `structure_fill_price`, `structure_fill_orders` | v1.25: the structure market's share of the same buy |
| `unfilled_qty`, `unfilled_price` | v1.25: units no stored ladder held and the last rung walked they are priced at — the *N unsourced* badge (v1.26.1 wording; *shallow* before). Since 2026-09-05 (R5) these units are UNSOURCED unless folded into `hub_buy_qty` (truncated Jita book): `hub_buy_qty + structure_buy_qty + unfilled_qty == recommended_buy_qty`, and Multibuy lists the two venue quantities only |
| `install_runs`, `install_jobs`, `install_per_job`, `install_limited_by`, `install_priority`, `install_return` | v1.27.1 (schema 10), rows holding jobs: the runs and jobs to install now from stock on hand + in-flight output + this cycle's buys (Phase 7.6) and the runs per installed job — uniform for an intermediate (`install_per_job × install_jobs == install_runs`, the per-job count rounded up the way Phase 7 sizes it), the plan's own count for an exact-quantity ship or a saturating reaction, whose last job takes the remainder; the input that bound the figure (NULL when every planned run installs; −1 = the slot pool, `engine._LIMITED_BY_SLOTS`: the job could start but the pool has no slot for it after the Phase 6 backfill); on a pipeline final, its rank in the install order (1 = highest return on cost) and the return on cost that ranked it (`engine.final_return` on the snapshot's sell quote — `Snapshot.sell_quotes`, the run route's `ledger.final_quote` per final, so a capital hull is quoted at the structure market — against `unit_chain_cost`, which is stamped for every contender since v1.27.1 even when its own buy price is unknown; NULL = unpriced, ranked last). NULL on rows without jobs and on runs planned before the check |
| `compressed_alloc` | v1.29 (schema 12), compressed buy rows: json `{raw_type_id: share}` — the share of THIS pick's landed cost the sourcing pass allocated to each covered raw (`per_m[m] / total_value`). Persisted as the pass used it, never normalised: the shares sum to 1.0 whenever `total_value > 0` and are all 0.0 in the degenerate case the pass allocates nothing. Keys are JSON text — decode with `int(k)` |
| `compressed_landed_isk`, `compressed_tax_isk` | v1.29, compressed buy rows: the pick's landed cost (order ISK + freight + reprocessing tax) and the tax term of it. The tax is 0.0 (never NULL) on a compressed-gas row, which is untaxed, and stays the plan's figure when purchases re-price the ore — it is a function of the outputs, not of the ore price |
| `direct_landed_isk` | v1.29, covered raw rows: the landed ISK of the direct remainder at plan time (`direct_cost(r, direct)`); 0.0 on a fully covered raw. Identity on a v1.29 plan: `effective_unit_cost × (recommended_buy_qty + compressed_covered_qty) == direct_landed_isk + Σ_c compressed_landed_isk_c × compressed_alloc_c[r]` — the three columns above exist so the realized re-blend is the engine's own arithmetic rather than a reconstruction of it. All four are NULL on runs planned before v1.29 (the re-blend then approximates and badges *approx.*) |
| `install_draw_qty`, `install_short_qty` | v1.27.1, consumed rows: what every planned job of the row's consumers draws this cycle (per-job rounding, `_draw_calculator` — the same walk `_planned_consumption` sums) and the units that exceeds `on_hand + in_progress + recommended_buy_qty − unfilled_qty + compressed_covered_qty` by (0 = not short; a buy's unsourced units are not there to install with). NULL when nothing planned consumes the row |

**`index_run_item_pipeline`** — attributes shared demand back to pipelines.

| Column | Notes |
|---|---|
| `index_run_item_id`, `pipeline_id` | Composite PK |
| `qty_attributable` | This pipeline's share |
| `depth` | 2026-08-20: the item's depth within THIS pipeline's own chain — the depth lag costing prices from; NULL on pre-fix rows falls back to the merged depth |

**`run_purchase_refine`** (v1.29 revision 4 review, 2026-09-28, schema 12
unshipped: plain `CREATE TABLE IF NOT EXISTS`) — an EXECUTED run's frozen
unplanned-ore conversions, one row per refined line: (`index_run_id`,
`esi_kind`, `esi_id`, `via_type_id`, `type_id`) → `quantity`,
`unit_price` (landed) and the `contract_k` they were written under.
`buying._assign` stores each executed run's conversions here (only the
groups that changed), `buying._RunOres` reads them beside the run's via
lines (the lines win where both exist), and every run that is not an
executed window has its rows cleared (`store.clear_refine_freeze`), so a
reopen re-derives; so is a group whose record left the run's window (a
moved bound — `store.drop_refine_groups`). A group stays while its record
is in the window, costed or not. The point is the gap the lines alone left: a pass
that stops costing a record (Count buys off, a character removed) drops
its lines, and the freeze used to go with them. `store.refine_freeze` /
`save_refine_freeze` (replaces the named groups, keeps the rest);
`store.delete_run_purchases` clears a run's rows (they reference
`index_run`).

**`run_purchase`** (v1.29, schema 12) — what was actually PAID for this
run's inputs, one row per purchase LINE: a wallet buy is one line, a bought
contract one line per received item record. These are not the dormant
FIFO lots `engine.record_purchase` writes; the two vocabularies stay
apart. Realized costing lets them override the run's price snapshot, so
the plan's own columns are never rewritten and a run with no rows here
costs bit-identically to before v1.29. Deleted with the run
(`store.delete_run_purchases`, before the `index_run` row — connections
open with `PRAGMA foreign_keys = ON`). Since revision 3 (user rulings
2026-09-28) the lines are DERIVED from ESI, never entered on a page:
`buying.assign_purchases` replaces a run's rows that carry an `esi_kind`
wholesale (`store.replace_derived_purchases`, which validates every line
before it deletes anything, stores `source` NULL and never commits — the
whole pass over every run is one `BEGIN IMMEDIATE … COMMIT`), leaves a run
whose lines did not change untouched (so `purchase_id`s stay stable), and
clears every run that fell out of every buying window, so each
`(esi_kind, esi_id, type_id)` is on at most one run. A row whose
`esi_kind` is NULL was recorded by hand in an unshipped revision 1–2 dev
build; the pass never touches it and costing prices it like any other.
`store.add_purchase` / `update_purchase` / `delete_purchase` remain as the
CRUD seam, on no UI path. The six ESI columns and their index were added
to the unshipped schema 12 in place through `_MIGRATIONS` (ALTER ADD
COLUMN, then `CREATE INDEX IF NOT EXISTS run_purchase_esi`), not in
`STATE_SCHEMA`, whose `CREATE TABLE IF NOT EXISTS run_purchase` runs first
and would meet a table without the columns; revision 2's `run_buy_choice`
table is dropped (`DROP TABLE IF EXISTS`), because a leftover choice row
would otherwise make `run_delete` fail under the foreign keys.
Revision 4 (2026-09-28) adds `via_type_id` the same way (an ALTER before
the index) and widens the venue CHECK to `other`. SQLite enforces a
table CHECK on every INSERT, so widening only the Python validation would
roll back every matching pass on a database already at 12; `STATE_SCHEMA`
carries the new CHECK for fresh databases and the 11 → 12 upgrade, and
`store._rebuild_run_purchase_for_other_venue` rebuilds an existing table
once, after the `_MIGRATIONS` loop (skipped when the stored SQL already
names `'other'`): one `BEGIN IMMEDIATE … COMMIT`, a `run_purchase_new`
with every column and constraint spelled out, an explicit-column copy
that keeps `purchase_id`, drops orphan lines (their run gone — logged;
the foreign keys are on), drops the old table, renames the new one and recreates BOTH indexes
after the old table is gone (an index keeps its name through a rename,
so creating it earlier is silently skipped and the drop removes it).
`SCHEMA_VERSION` stays 12, so no pre-upgrade backup is taken for it —
accepted: the schema is unshipped and derived lines regenerate.

| Column | Notes |
|---|---|
| `purchase_id` | PK |
| `index_run_id` | FK — the run whose buying cycle the purchase's date falls in (feature 20), never a superseded plan |
| `type_id` | Any type: a line for a type the run does not hold, or for a buildable row (`blueprint_id` set, bought or built), is stored too (over-buying is stock, R3) — the Buy tab counts it *outside the plan* and costing touches no row for it, EXCEPT on a buildable row a special order buys on, or one the pipelines buy beside an order's hull (`order_std_bought`): those lines are in Purchased and price the order's units — on a row the pipelines buy, the pipelines' units (2026-12-19/20). No FK, so an SDE re-import can neither orphan nor block a row |
| `venue` | `hub` / `structure` / `delivered` / `other` (CHECK; `store.PURCHASE_VENUES`). ~~An ESI line is `hub` or `structure` by where it was bought (`costing.sale_venue`: NPC station → hub, Upwell structure → structure, no location → hub)~~ Since revision 4 (user ruling 2026-09-28) `buying.purchase_venue`: the price region's hub station (Jita 4-4 where the region has no configured station) → `hub`, the configured structure market → `structure`, any other location or none → `other` (`store.BUY_VENUE_OTHER`), hauled at the default inbound rate. `delivered` is a purchase venue only, never a plan venue; its `unit_price` is ALREADY landed, so costing adds no freight and never resolves a freight rate or price basis for it (`Settings.freight_in_rate` / `price_basis` still hand back the HUB leg for it, so callers guard). The one ESI line that uses it is a raw refined from an unplanned ore (`via_type_id`). `other` is never a plan venue either (the plan buys only at the two markets), and never counts as Null Sec Market spend (`CostLine.structure_share`), even at another null-sec structure |
| `source` | `sell` / `split` / `buy` (CHECK) or NULL — a hand-entry label from revisions 1–2; every ESI line stores NULL. Advisory only; costing prices the line at `unit_price` |
| `quantity`, `unit_price` | CHECKed `> 0` and `>= 0`. The order price, except for `delivered` (landed); a contract line's is its frozen `k × p_i` |
| `note`, `created_at` | Free text (blank normalises to NULL) and the stamp |
| `esi_kind`, `esi_id` | v1.29 revision 3: `transaction` (`esi_id` = the wallet `transaction_id`) / `contract` (`contract_id`; two records of one type give two lines with the same id) / NULL (hand-entered). Index `run_purchase_esi (index_run_id, esi_kind, esi_id)` |
| `contract_k` | A contract line's k, copied from `buy_contract.k`; NULL on a transaction |
| `date` | The ESI date the window matched (`…Z`) |
| `owner_kind`, `owner_id` | The buyer (`character` / `corporation`, CHECK) |
| `via_type_id` | v1.29 revision 4 (2026-09-28): the unplanned compressed ore this raw line was refined from (feature 20); NULL = a direct purchase line. Validated as a whole-number type id and allowed only on venue `delivered` (`store._validate_via_type_id`); the matcher's no-change check and its executed-run freeze key on it. Dated like any other line: since v1.29 revision 6 (hangar compressed ore counts as its raws) `costing._pre_plan` is a pure date test (revision 4 had made a via line always post-plan) |

**`job_link`** — RESERVED, UNIMPLEMENTED: schema only; no code reads or
writes it. The intended plan-vs-reality reconciliation was superseded by the
v1.5 "mark executed" truth model ("the plan is advisory; ESI is the ledger"
survives as a principle, not as this table).

| Column | Notes |
|---|---|
| `job_id` | PK — ESI industry job ID |
| `index_run_id`, `type_id` | |
| `matched_to_recommendation` | False for off-plan jobs |
| `status` | observed / complete / reconciled |

### Cost lots (FIFO vintage costing)

> **Dormant since v1.5** — lag-based costing (`costing.py`) supersedes lot
> genealogy as the realized-cost model; these tables and the Phase-8
> primitives remain but nothing in the app writes them (tests only).

**`cost_lot`**

| Column | Notes |
|---|---|
| `lot_id` | PK |
| `type_id` | |
| `created_index_run_id` | The run this lot entered the pipeline |
| `quantity_original`, `quantity_remaining` | |
| `unit_cost` | Snapshot price, or blended input cost + job fees |
| `source_type` | purchased / manufactured |

**`lot_consumption`** — genealogy edges, FIFO ordered:
`output_lot_id`, `input_lot_id`, `qty_consumed`.

**`finished_batch`**

| Column | Notes |
|---|---|
| `pipeline_id`, `index_run_id` | |
| `output_lot_id` | FK |
| `quantity` | |
| `total_cost_basis` | Walked back through `lot_consumption` |
| `market_value_at_completion`, `profit` | |

### ESI-side state

**`esi_token`** — OAuth refresh/access tokens per character.
**`location_system`** — resolved asset locations (station/structure →
solar system); only definitive answers are cached (2026-08-21), transient
resolve failures retry next refresh.
**`market_price`** — cached prices per (type, region/structure, source),
plus `hub` (v1.9): 1 = the configured quote (hub station where the region
has one), 0 = region-wide fallback for a raw leaf with no hub-station order;
structure-market and adjusted rows are always 1. `index_run_item.price_region_wide`
carries the same flag per planned item (plan-time provenance of
`price_snapshot`). Since v1.29 the sell-side refresh of a ladder type also
stores the **hub's best buy order** as a sidecar row under source
`buy` (`market.HUB_BUY_SOURCE`, `hub = 1`, the same `fetched_at`) —
pulled with `order_type=all` in one paged call, the sell ladder derived
from the sell side of the same book. It was written for revision 2's Jita
buy and split cells; since revision 3 (2026-09-28) the Buy tab quotes
nothing live, so the sidecar and `market.cached_hub_best_buy` have no
reader. They are left in place (their tests pin them) until a cleanup
removes them.
NULL price = pulled, nobody bidding; no row = never pulled for that type. A
hub-priced ladder type with no row at all is refetched regardless of price
age (the rule the sell ladder already has), so the first refresh after the
upgrade pulls every hub-priced ladder type once.
The Max Buy Order basis writes its plan quote under the same source (only
one basis is active at a time, so the two writers never race) and may
stamp a v1.9 region-wide fallback `hub = 0`, which the Industry Jobs tab
labels "region price". Because the two share a row, a
type eligible for the v1.9 fallback whose buy row carries no price is
refetched regardless of age under that basis: the sidecar is station
filtered and never re-pulls region-wide, so its NULL means "no hub bid",
not "no bid in the region", and treating it as a current plan quote left
such a type unpriced for the cache window after a basis switch.
The `adjusted` rows cover the plan's demand set plus, since revision 3,
every type ever received on a bought contract (`SELECT DISTINCT type_id
FROM buy_contract_item`, from the same CCP response), because they are the
fallback reference price of a contract's allocation (feature 20).
**`structure_sell_order`** (v1.10) — the structure market's SELL ladder per
wanted type: (structure_id, type_id, price, volume_remain), ascending by
price, replaced wholesale on every structure refresh (same authed pull as the
best-price rows; orders with no remaining volume are dropped from both). The
buy-venue comparison reads it cache-only at plan time.

**`hub_sell_order`** (v1.25) — the Jita hub station's SELL ladder for
EVERY market input the plan may buy (since fill pricing, 2026-09-05 — not
the compressed candidates only): (region_id, type_id, price,
volume_remain, min_volume), ascending, the cheapest `HUB_LADDER_MAX_RUNGS`
(300) orders, replaced per type on every price refresh (the same paged pull
that sets the best price; a type with a fresh price but no ladder rows is
refetched). `min_volume` (review 2026-09-05) is the order's minimum fill —
a rung the walk would take fewer units from is skipped; `structure_sell_order`
carries the same column. The sourcing pass walks both ladders at plan
time for a fill cost. A book shorter than 300 rungs is the WHOLE book
(so a remainder beyond it is unsourced); exactly 300 means truncated.
**`esi_snapshot`** — the persisted ESI pull that decouples planning from the
network: fetched_at, on_hand / in_progress / active_jobs JSON, wallet ISK,
and `job_ends` (2026-08-20: active-job end dates per activity, for
multi-cycle slot netting — still stored, read by no planning step since
v1.29 revision 6), and `job_starts` (v1.29 revision 7, 2026-09-29:
`{product type_id: [[start_date, units], …]}` — one pair per
manufacturing / reaction job, `start_date` ESI's `…Z` text verbatim,
`units = runs × portion` as the in_progress credit computes it, through
the same tracked-system filter and corp-first job_id dedup; lab jobs
never recorded. Jobs `delivered` in the last 90 days (the job feeds ask
for `include_completed=true`) are recorded here ONLY — never in
in_progress, active_jobs or job_ends; their entry is `[start_date,
units, 1]`, the 1 marking the job delivered (2026-12-19: the special
orders' schedule sets aside only jobs still in flight) — so a wave that finished and was
delivered still counts as installed; cancelled / reverted jobs record
nothing. Engine Phase 4 reads it against the cycle cut, parsing both
sides. NULL = a snapshot saved without it; revision 6's scalar format
(`{type_id: latest start}`, dev databases only) reads as NULL through
`store.latest_esi_snapshot` — either way the plan sizes the full
wave). Pruned to the most recent five rows.

**`industry_job`** (user ruling 2026-10-24, schema 13) — the durable
record of every manufacturing / reaction job ESI has reported, one row
per `job_id`: `type_id` (the product), `activity_id`
(`config.ACTIVITY_MANUFACTURING` / `ACTIVITY_REACTION` — ESI's reaction
activity ids normalised, as the planner reasons), `start_date` (UTC
`YYYY-MM-DD HH:MM:SS`, ESI's `…Z` text normalised by `store.utc_text` at
write time so a window test is a plain text compare against
`index_run.completed_at`), `runs`, `units` (`runs × portion`, as the
in_progress credit and `job_starts` count them), `status` (as ESI last
reported it — active / paused / ready / delivered / cancelled /
reverted), `seen_at` (the update that last reported it) and, since the
2026-10-31 rulings (schema 14), `end_date` (the job's timer end) and
`completed_date` (its delivery to the hangar), both ESI's and normalised
the same way, NULL on rows recorded before the columns.
`esi.refresh_state` upserts it (`store.save_industry_jobs`) through the
same tracked-system filter and corp-first `job_id` dedup as
`job_starts`, every status included (so a job an earlier update saw
active stops counting once cancelled), lab jobs never, a job without a
start never (it belongs to no cycle); rows ESI no longer reports stay —
that is the point: ESI's job history is 90 days, the record is for
good. Readers: `store.installed_units` (units of a type whose jobs
started in `(lo, hi]` with a status in `store.JOB_STATUSES_INSTALLED`)
and `store.jobs_covered` (do the logged pulls cover the window — see
`industry_job_pull` below), both for `costing.hull_cost`'s Units on an
executed run (feature 19); `store.jobs_in_window` (the formula's jobs,
every status, with their dates — `magoo/holds.py` reads the for-sale
hold's installs and delivery from them), `running_jobs_started_after`
(the profit tail's capacity) and `installed_jobs_started_after` (its
cap). No run FK:
the buying window decides which run a job belongs to, as it does for
purchases; `run_delete` leaves it alone. Index `industry_job_type_start`
on (`type_id`, `start_date`). Fresh databases and the 12 → 13 upgrade
alike get it from `STATE_SCHEMA`'s `CREATE TABLE IF NOT EXISTS` (no
`_MIGRATIONS` entry); the stamp moves to 13, so the pre-upgrade backup
is taken once the release is version-stamped (§6 above: stamp before the
build runs against the real data dir).

**`industry_job_pull`** (same ruling, review 2026-10-24) — one row
(`pull_id`, `pulled_at` UTC text) per ESI update that refreshed
`industry_job`, logged by `store.save_industry_jobs` whether or not the
pull saw a job. It answers *which eras the record can speak for*: a pull
at P reports every manufacturing / reaction job started in [P −
`store.ESI_JOB_HISTORY_DAYS` (90), P] — one started in that span either
still runs at P or completed after its start, inside ESI's history — so
`store.jobs_covered(lo, hi)` is true when the pulls' intervals, chained
without a gap, run from the window's open to its close. Judging coverage
by "any job on file at or before Mark executed" (the first cut) read a
cycle that straddled the first pull's horizon as whole and undercounted
it under ESI wording; the pull log makes the straddle, the idle gap and
the not-yet-pulled tail all fall back to the plan's figure instead.
`store.last_job_pull` is the "as of" the Profit tab shows. Coverage is
about ESI's horizon over the feeds the pool can read: a pull is logged
whenever the update completes, so jobs installed by a character outside
the pool in a corporation whose jobs feed no pool character can read
(no Factory Manager, or *Count jobs* off) are not on file and never
count — the same blind spot `job_starts` and the in-progress credit have
(pre-release review 2026-10-25, accepted).

### Sales ledger (v1.27.0)

Schema 9. Sell-side history persisted by the second step of the ESI
refresh (`ledger.pull_sales`), keyed by ESI's global ids so the same row
reached through two feeds lands once. ESI timestamps are stored verbatim
(`…Z`) and Magoo's own stamps use the same shape (`ledger._now_iso`), so
text comparison is exact. ESI enums (order state, contract type / status)
carry no CHECK — a value CCP adds must never abort a pull. Nothing here is
ever deleted; `count_sales` toggles are honoured at read time.

**Owner normalisation** — `owner_kind` / `owner_id` name whose sale it is:
a character-feed order flagged `is_corporation`, or a transaction with
`is_personal = false`, is stored under the character's CURRENT corporation
(the documented limit: a character who changed corps inside the stored
window credits today's corp); a contract is exact (`issuer_corporation_id`
when `for_corporation`, else the issuing character; acceptor / assignee
rows never enter `sale_contract` — since v1.29 an accepted item exchange
goes to `buy_contract` instead, below); corp feeds store their own
corporation with the wallet division. The upsert rule is **corp beats character**: a row the corp feed
sees re-owns itself (`source_feed`, owner columns, division) whatever a
character feed stored first.

**`sale_transaction`** (`transaction_id` PK) — sell-side wallet transactions:
owner columns, `division` (corp 1–7 / NULL), `source_feed`, `type_id`,
`quantity`, `unit_price`, `date`, `location_id`, `client_id` (the buyer —
internal when it is one of ours), `journal_ref_id` (journal-based fees: a
follow-up), `fetched_at`. Indexes `(type_id, date)`, `(owner, id)`.

**`sale_order`** (`order_id` PK) — SELL orders, open or closed within ESI's
90 days: owner columns, `issued_by`, `price` / `volume_remain` (last seen),
`volume_total`, `location_id`, `duration`, `issued` (EVE re-issues on a
price edit), `state` (`open`, or the history feed's state verbatim —
`cancelled` / `expired`; a filled order arrives as `expired` with nothing
remaining, to be verified live), `first_seen_at`, `last_seen_at`,
`history_seen_at` (first sighting in the history feed, stamped
`min(now, issued + duration)` — ESI reports no close time), `missing_since`
(an open row absent from both feeds of an ok pull: the *unconfirmed*
badge, cache skew). Review 2026-12-05: an open row past `issued +
duration` (duration > 0) is no longer read as a listing — Unrealized,
Open orders and the alchemy hold's listed lots skip it
(`ledger._order_lapsed`) — and an ok pull that finds such a row in
neither feed closes it as `expired`. The open feed can update a row only `WHERE state =
'open'`, so a stale 1200 s listing never reopens a closed order.

**`sale_contract`** (`contract_id` PK) — contracts ISSUED by the owner,
every type and status: owner columns, `issuer_id`, `issuer_corporation_id`,
`for_corporation`, `acceptor_id`, `assignee_id`, `availability`, `type`,
`status`, `price` (nullable — ESI omits it on some), `title`, the four
dates, `start_location_id`, `via_character_id` (provenance only, NULLed on
character delete), `first_seen_at`, `last_seen_at`, `items_fetched_at`,
`items_status` (`ok` / `missing` — gone from ESI, or three failed attempts /
`unavailable` — every candidate token was refused), `items_attempts`; ESI
trouble while fetching (429, 420, 5xx, transport) charges no attempt, the
contract simply waits for the next refresh. Items are fetched
for item exchanges that are outstanding, in progress or finished, finished
first then newest, at most `LEDGER_CONTRACT_ITEMS_PER_REFRESH` per refresh,
with the token chosen AT FETCH TIME (the character, or the member that
answered the corp listing, then any member with the scope; a 403 tries
the next), so a removed character never wedges the backlog.

**`sale_contract_item`** (PK `(contract_id, record_id)`) — `type_id`,
`quantity`, `raw_quantity` (−1 singleton, −2 BPC), `is_included` (1 = the
issuer gives it: sold; 0 = asked back: a swap), `is_singleton`.

**`sales_pull`** (PK `(owner_kind, owner_id, family, division)`; family ∈
orders / transactions / contracts; division 1–7 for corp transactions,
else 0) — provenance and cursor: `status` ∈ `ok` / `partial` / `off` /
`no_scope` / `no_role` / `error` / `skipped`, `message`, `via_character_id`,
`rows` / `rows_new` / `calls` (diagnostics), `pulled_at`, and for
transactions the cursor `oldest_id` / `newest_id` / `backfilled`. A non-ok
write never clobbers the cursor (`COALESCE` / `MAX`).

**The transactions cursor** is ONE contiguous covered id range per owner
and division, buys included (until v1.28.1 they were read for the cursor
and thrown away; since v1.29 they are stored in `buy_transaction`, and the
open that creates that table resets every transactions cursor once —
`store._rewalk_wallets_for_buys`, before `STATE_SCHEMA` runs, so a crash
can only repeat the reset — so the next pulls re-walk the wallets and
recover the buys already behind the cursor; the sell upserts are
idempotent and the feeds read `partial` meanwhile). Pass A walks the newest page downward until it meets the stored
range — uncapped once a range exists, so a burst larger than a page is
walked to the join and `newest_id` moves only when the join happened; on a
first pull it IS the backfill and is capped at
`LEDGER_TX_PAGES_PER_REFRESH` pages. Pass B, the only pass that may set
`backfilled`, back-fills below `oldest_id` the same number of pages per
refresh and resumes next time (`partial` — "older history still loading").
End of history is `not page or min(ids) >= from_id`, so an inclusive or
exclusive `from_id` both terminate; a boundary-only page is the end.

**Pull mechanics.** Corporations first (every corp Magoo knows, so an
outage still stamps their rows), then characters; per owner × family:
toggle off → `off` with no call (orders follow `count_sales`; since
v1.29 transactions and contracts are read while `count_sales` OR
`count_buys` is on, sells and sale contracts written only under
`count_sales`, buys and bought contracts always — `mark_skipped` follows
the same rule); ESI down → `skipped`; a dead refresh token
→ that character's own families `error` with the re-auth message and corp
families fall through to the next member; corporation membership unknown
this pull (the public `/characters/{id}/` call failed) → orders and
transactions `error` with **no fetch**, so the cursor cannot skip the
corp-flagged rows; scope pre-check before any call (a 403 costs error
budget) → `no_scope`; then the fetch phase over candidate tokens with no
transaction open, then one short `BEGIN IMMEDIATE` write (the lock never
spans a network call). A corp fetcher's 403 → next candidate → all 403 =
`no_role` naming the roles; 420 / 5xx / transport error → ESI down for the
rest of the pull; 429 → that rate group stops (`Retry-After`); the four
rate groups (char-wallet 150, corp-wallet 300, char- / corp-contract 600
tokens per 15 min) each get `LEDGER_RATE_BUDGET_FRACTION` (40 %) of their
budget per refresh, read app-wide until verified (§8); the ledger's
fetchers ask `esi_request` NOT to sleep-and-retry a 429 (`retry_429=False`)
since a 15-minute bucket cannot recover in a minute — the group is stopped
instead. Listing calls are charged once each (a paged listing's extra
pages are not counted; item fetches are charged per request). A corp
wallet whose division 1 finds no role holder stamps divisions 2..7
`no_role` without probing (the role is corp-wide). Open-order
reconciliation (`missing_since`) runs only for an owner whose own two
order calls answered.

### Net worth (schema 15, 2026-12-03)

Written by `networth.capture` only (feature 21); nothing in planning or
costing reads them, and `run_delete` and the SDE import leave them alone.
Fresh databases and the 14 → 15 upgrade alike get the tables from
`STATE_SCHEMA` and the two `count_net_worth` columns from `_MIGRATIONS`.

**`net_worth_snapshot`** — one row per completed capture: `captured_at`
(UTC `YYYY-MM-DD HH:MM:SS`), `source` (NULL = Magoo's own capture,
`jeveassets` = imported from jEveAssets' tracker — feature 21),
`unpriced_types` (held types valued 0 for
want of a quote) and `gaps` (json `[[owner_kind, owner_id, family], …]`,
family ∈ wallet / assets / jobs / orders / contracts — feeds a counted
owner could not read). History: never pruned.

**`net_worth_value`** — (`snapshot_id`, `owner_kind`, `owner_id`,
`component`) → `isk`, frozen at the capture's prices; `component` is one
of `networth.COMPONENTS` (no CHECK, so a later component needs no
rebuild); zero values are not stored. Per owner so the toggle can be
honoured at read time.

**`net_worth_holding`** — the LATEST capture's detail only, replaced
wholesale: (`owner_kind`, `owner_id`, `component`, `type_id`) →
`quantity`, `price` (NULL = unpriced), `price_source` (`jita` /
`structure` / `refined`). The page's largest-holdings and unpriced lists.

**`market_price`** gains two sources for it: `jita_sell` under The Forge
(Jita 4-4's cheapest sell per held type) and `nw_structure` under the
structure market's id (the fallback where Jita has no order). Both are
last-known caches — upserted when quoted, never blanked — read back only
while `fetched_at` is within 7 days of the capture
(`networth.PRICE_MAX_AGE`, review 2026-12-05; an older row stays on file
and is ignored), and neither is read by planning; `refresh_structure_prices` deletes only its own two
sources, so they survive it.

### Purchases from ESI (v1.29 revision 3, 2026-09-28)

Buy-side history for the Buy tab (feature 20), written by the same
`ledger.pull_sales` step as the sales tables, through the same fetches,
owner resolution and cursor, and never mixed into them: every `sale_*`
table and every Ledger query is byte-identical with the buy side present.
Kept whatever `count_buys` says (read time only, §6 `pool_character`);
nothing is ever deleted. `buying.assign_purchases` reads these tables to
derive `run_purchase`. The pull's summary line adds "; N buys, M bought
contracts" only when either is non-zero (`PullSummary.new_buys` /
`bought_contracts`, appended after `skipped`).

**`buy_transaction`** (`transaction_id` PK) — wallet transactions with
`is_buy`: the same columns as `sale_transaction` (owner columns, CHECKed;
`division`; `source_feed`; `type_id`, `quantity`, `unit_price`, `date`,
`location_id`, `journal_ref_id`, `fetched_at`), `client_id` being the
SELLER — a seller in `ledger.internal_ids` makes the buy an internal
transfer, listed and never costed. Upserted with the same corp-beats-
character re-own rule. Indexes `(date)`, `(owner, id)`.

**`buy_contract`** (`contract_id` PK) — item exchanges the pool ACCEPTED
(`type = 'item_exchange'` only — a courier our pilot hauled also names us
as acceptor): character feed, `acceptor_id` = the character → owned by
the character, `acceptor_id` = its corporation → by the corporation; corp
feed, `acceptor_id` = the corporation. ESI has no acceptor-side
`for_corporation` flag (to verify live, §11). `ledger._contract_owner`
(the issuer side) is unchanged; `_contract_buyer` is the acceptor side.
Columns: owner columns (the buyer), `issuer_id`, `issuer_corporation_id`,
`for_corporation` (ESI's flag, 0/1, an ALTER since review 2026-09-28 —
the issuer's corporation is on EVERY contract, so only a contract issued
on a corporation's behalf may be internal by its corporation; the upsert
overwrites it on every pull), `acceptor_id`, `type`, `status`, `price` (nullable, counts as 0),
`reward` (the acceptor pays `price` and RECEIVES `reward`: P = price −
reward), `title`, `date_issued` / `date_accepted` / `date_completed`,
`start_location_id` (the venue), `via_character_id` (provenance, NULLed
on character delete), `first_seen_at`, `last_seen_at`, the
`items_fetched_at` / `items_status` / `items_attempts` bookkeeping of
`sale_contract` (the settled set and backlog are read per side, one item
budget is shared, items routed by the list the contract came from), and
the allocation, frozen per CONTRACT, not per run: `k` (P / Σ p_i q_i;
NULL until priced), `unpriced_items`, `priced_at` (set once every received
item that can be priced has a reference price, then never recomputed — a
reopen that moves the contract to another run keeps its prices; while
such an item is unpriced it is re-derived on every pass, so a later cache
fill fixes it; a blueprint copy never can be priced and counts as 0 for
the freeze, review 2026-09-28), and
`excluded` (CHECK `internal` — the issuer is ours, or the contract was
issued for one of our corporations (`for_corporation` and
`issuer_corporation_id` ours) /
`swap` — an `is_included = 0` row or P ≤ 0 / `no_price` — no received
item priced, k NULL / NULL = costed). A contract is matched to a window by
`date_completed`, else `date_accepted`, once `finished` with its items
read. Index `(type, status, date_completed)`.

**`buy_contract_item`** (PK `(contract_id, record_id)`) — `type_id`,
`quantity`, `raw_quantity` (−1 singleton, −2 blueprint copy: never priced,
its adjusted price being the original's), `is_included` (1 = received,
0 = the pool GAVE it — a swap), `is_singleton`, `unit_price` (the frozen
`k × p_i`; 0 for an unpriced item). Index `(type_id)`.

---

### Special orders (schema 16, 2026-12-17)

**`special_order`** — `order_id`, `name`, `nickname` (the tag on the run
lists; NULL = the name — `store.ORDER_TAG_SQL`), `target_run_number` (the
ORDER's target index, user ruling 2026-12-17: the index run its hull jobs
are to START in, shared by every line; required to open an order in the
app, NULL only on a table an earlier development build of schema 16
created), `note`, `status` (`open` /
`delivered` / `cancelled`), `created_at`, `modified_at`. Open orders
are planned; a closed one keeps its history and commits nothing — with
one exception (review 2026-12-17): a DELIVERED order whose lines the
still-open run already carries stays in that run's plans until it is
executed (`engine.order_plan_lines`), so the run never loses its record
of the order. A cancelled order is released at the next re-plan.

**`special_order_line`**

| Column | Notes |
|---|---|
| `line_id`, `order_id` | PK; FK, ON DELETE CASCADE |
| `type_id`, `quantity` | The hull and the EXACT quantity ordered |
| `target_run_number` | The ORDER's target index, copied onto the line by the store and never set per line (`add_special_order_line` takes it from the order; `update_special_order` moves every line with it): the index run (`index_run.run_number`) the final hull job is to START in. A target that has passed leaves the line scheduled in the run being planned, flagged late |
| `sale_price_isk` | Per unit; NULL = the market sell quote at read time (`ledger.final_quote`) |
| `blueprint_mode` | `bpo` / `bpc` / `invented`; NULL = read from the game data (`orders.blueprint_mode`: invented where an invention source exists, an original where the blueprint is NPC-seeded, else bought copies). Written by the row's Pipelines-style controls, never picked as such (user ruling 2026-12-17): a decryptor (or none) under Invention = `invented`; Invention Off = `bpc` where a BPC cost is entered, else `bpo` for an invention-capable hull and NULL (the game data decides) for any other |
| `bpc_cost_isk`, `runs_per_bpc` | The Pipelines page's two figures: the all-in ISK for ONE bought copy and the licensed runs on it. The cost per run is `bpc_cost_isk ÷ runs_per_bpc` (1 where blank — the usual faction copy); `runs_per_bpc` also caps the runs one job may hold, on a bought copy (1 where blank) and on an original where one is entered (blank = uncapped). NULL cost on a bought-copy hull = not entered (the line warns); 0 is a figure. The last figures entered per hull type are kept in `special_order_bpc_default`. (A development build of schema 16 stored a cost per run, `bpc_cost_per_run_isk`: `_MIGRATIONS` carries it over × the runs and drops the column) |
| `decryptor_type_id`, `invention_source_blueprint_id` | The line's own invention choice (`engine.order_invention_choice`), whatever a pipeline of the same hull is set to (user ruling 2026-12-18). The invented ME / TE and runs are derived from it at read time (`engine.order_me_te`, `order_bpc_runs`) and written nowhere |
| `me`, `te` | The ME / TE the line's hull jobs run at where it is not invented — the line's own (user ruling 2026-12-18), set by the row's inputs. Written when the hull is added (`engine.order_default_me_te`: the blueprint's `blueprint_setting` where it has one, else 0 / 0 for a bought copy — faction copies come unresearched — else the intermediate defaults for a hull one of the pipelines' chains builds as a stage — the figure that chain builds it at — else 0 / 0: user ruling 2026-12-20, as a ship pasted on the Pipelines page starts; until then every original with nothing on record started at the intermediate defaults); a new line of a hull one of the pipelines makes also copies that pipeline's Runs / BPC and BPC cost, or its invention choice — ONCE (`web._order_blueprint_setup`). NULL (a line of an earlier development build) = that default, read live. An order never writes `blueprint_setting`: an explicit setting beats the intermediate defaults for every plan, so a pin written from an order changed the standard runs and outlived the order (review 2026-12-17) |
| `invention_vintage` | JSON, the `index_run_invention` figures as of the plan of the run the hull job is due in — the line's realized blueprint cost never follows today's prices |
| `earliest_run_number`, `scheduled_run_number`, `warnings`, `scheduled_at` | Written by the scheduler only: the earliest index needing nothing bought to make the date, the index the hull job is scheduled in now, the warnings (JSON `[[code, text], …]` — `tight`, `late`, `unpriced`, `slots`, `early`, `stock`) and when |
| `created_at` | When the hull was added to the order. Load-bearing: hull jobs started early are credited to the line only from that moment on (`engine._order_hull_settlement`) |

**`special_order_commitment`** — the forward ledger: one row per stage of
every open line, for the run being planned and every run after it
(`line_id`, `run_number`, `type_id`, `role`, `need_run`, `qty`,
`cost_qty`, `runs`, `jobs`, `activity_id`, `depth`, `forced` — 1 on a
`buy` any part of which the target date forced, 0 on one that is wholly
units the market beats building and on every other role — and
`started_qty`: of `qty`, the units already inside hull jobs of the line
that started this cycle; on the hull stage, the hull units in build).
Rewritten whole by
every persisted plan, every order save and ↻ Recalculate
(`engine.write_order_ledger`). Roles: `hull` (the final job), `build` (an
intermediate built for the line, held until `need_run`), `own` (units an
executed run built for the line, used now), `spare` (stock no standard
line needs, claimed within the line's reach and held), `stock` (working stock a tight date
forces), `buy` (an intermediate bought — the date, or the market beats
building it), `raw` (a raw input of the line's jobs). `cost_qty` is the
share of `qty` the LINE consumes — lower only by a job's rounding (a
reaction's full window is the plan row's rounding, never a stage's:
review 2026-12-18). The scheduler's `Stage` also carries, unstored,
`forced_qty` (the part of a `buy` the date forced — the rest is the
market's cheap units). The plan acts on `qty − started_qty`; the record
and the cost are the whole stage's.

**`special_order_prebuild`** — ONE row (`id` = 1, `computed_at`, `plan`):
the build-ahead list as a JSON document, worked out by
`engine._order_prebuild` with every schedule and rewritten with the
forward ledger (`engine.write_order_ledger`); no row where the open
orders are short of nothing and nothing of the list is in build.
`plan`: `run_number` (the index being
planned); `short` — per (`need_run`, `type_id`) the units all lines need
(`qty`), the split `lines` {line_id: units}, `buy_isk` (the order books
walked for the quantity, landed — the landed quote where no book is on
record), `beyond_book` (units no order on the books covers) and
`build_isk` (chain cost × units) at the plan's prices, `ready_hours`;
`jobs` — per built item for all short items together: `units`, `runs`,
`jobs` × `runs_per_job` (the planner's window), `made`, `hours_per_run`,
`job_hours`, `step` (1 = no built input) and `ready_hours`; `buys` — what
the jobs draw that is not built (`kind`: `raw`, `market` — the market
beats building it — or `bought` — the plan never builds it), `qty`,
`isk`; the totals `steps`, `hours`, `buy_isk`, `build_isk`,
`unpriced`; and `in_build` — [{`type_id`, `qty`}]: of the short items,
the units a job started this cycle is already bringing (off `short`,
named under the list — check of 2026-12-20).

**`index_run_item_order`** — the same stages as each run's plan recorded
them, one row per stage against the `index_run_item` row of its type
(`index_run_item_id`, `line_id`, `role`, `need_run`, `qty`, `cost_qty`,
`runs`, `jobs`, `depth`, `forced`): the tag on the run's lists and the line's
realized-cost basis. Deleted and rewritten with the run's items by an
in-place re-plan (before the items — foreign keys), deleted with a
discarded run. An EXECUTED run's rows are history the next plan reads:
`build` less `own` is what the line still owns (`engine.order_own_stock`),
and its `hull` rows are what `engine.order_started` settles against the
job record. One role exists only here: `held` — spare stock the line
claimed for a LATER index (`need_run`) and this run kept for it. It is a
record, never a cost: the next plan reads the claims of the newest
executed run back (`engine.order_claims`).

**`index_run_item`** gains `order_hold_qty` (units the open orders need
the row to still hold after this run's installs — INSIDE
`target_stock_qty`, so the deficit identity the run page inverts is
unchanged) and `order_qty` (on a hull row: the units of this run's wave
that are an order's, beside the pipelines' `requested_qty`) and
`order_std_bought` (1 where the pipelines BUY the type and the row is
buildable only for an order's hull: `costing.hull_cost` prices the
pipelines' units as bought — review 2026-12-18) and `order_ready_qty`
(user ruling 2026-12-20: the units the plan counts on from the orders'
build-ahead list — beside `recommended_buy_qty`, never inside it) with
`order_ready_hub_qty` / `order_ready_structure_qty` /
`order_ready_unfilled_qty`, that part of the row's fill (`hub_buy_qty`,
`structure_buy_qty` and `unfilled_qty` stay the fill of EVERYTHING
arriving, which the order's cost reads; the Buy tab's venue lists take
these off) and `order_ships_qty` (second check 2026-12-20: on a hull's
row, the open orders' own ships standing in its stock —
`engine.PlanItem.order_ships_qty` — which the row's deficit is sized
without; the deficit dialog names them). All NULL on every row
no order touches. **`special_order`** gains `target_options` (JSON
`[{target, own, all, stock, stock_all}]`: what the schedule would force
with the order's hulls at each index it could be moved to — written
with the schedule, NULL where none covers the order; user ruling
2026-12-20). **`index_run`** gains `orders_removed` (1 while the run
still lists an order or a hull deleted after it was planned — set by the
delete on every run that carries it, cleared by the run's next persisted
plan),
`orders_since` (the `planned_start` of the first plan of the run that
carried an order's share: only what the run's purchase record shows
bought SINCE counts toward the orders' purchases; NULL while it carries
none) and `orders_stock` (JSON `{type_id: [highest stock, growth,
inferred]}` per buildable type the orders' schedule looks at: the
highest the stock AS THE CYCLE FOUND IT — on hand and in flight, with
what this cycle's jobs drew and without what they make — has stood at
the run's plans, how far it has grown since `orders_since`, and the
purchases inferred from hull jobs in build; second and third check
2026-12-19). `index_run_item_order` carries `started_qty` like the
ledger. **`settings`** gains `orders_schedule_dirty` (1 while a change
to the orders could not be worked into the stored schedule — set by a
refresh that failed, cleared by the next schedule written).
**`run_opening`** (`run_number` PK, `first_planned_at`; sixth round 2026-12-20)
keeps when each run NUMBER was first planned — `index_run.opened_at`,
where a Discard cannot reach it: the run row is deleted, and the run
planned again takes a new `opened_at`. Every persisted plan writes it
(`engine._keep_run_opening`: the earlier of the row's own opening and
the one kept, the kept one only while it is not older than the last
Mark executed before the run — a number planned, discarded and planned
again in a later cycle starts afresh), and the numbers below the newest
executed run's are dropped. It is the moment the special orders' cycle
begins (§7). Created on first start like `index_run_price_set`: no
`_MIGRATIONS` entry, no version bump.
**`run_stage_built`** (`index_run_item_id` PK → `index_run_item`, ON
DELETE CASCADE; `units`; second check of ruling I's build, 2026-12-21)
keeps what an executed run's row built as an order line's STAGE — a
hull that is another hull's input (§7, Cost). Written at Mark executed
(`store.stamp_run_stages`, with the status change), once per plan row
and for positive figures only. The figure is worked out from the
orders' shares on the row, and those go with the line when an order or
a line is deleted; kept here, it outlives them. It goes with the ROW: a
run planned again has new rows and no record, a discarded run none; a
run reopened and executed again as it stands keeps it. Read by
`costing.hull_cost` (the row's own record) and
`store.order_stage_built` (the settlement, the hint); a row with no
record — every run executed before the table — is read from its shares
as before. Created on first start, as the table above.

## 7. Run Planning Calculation

**Create or re-plan in place** (v1.29 revision 6, user ruling 2026-09-28:
one run per buying cycle, kept live). `engine.plan_index_run(…,
replace_index_run_id=None)` creates a run as it always has — its INSERT
now also writes `opened_at = datetime('now')`. With
`replace_index_run_id` (the open run, `buying.collecting_run_id`;
▶ Plan / ▶ Re-plan passes it while a run is open — the ESI update did
too until the user's ruling of 2026-12-04) it re-plans
that run under the same `index_run_id` and `run_number`. A read-only
check refuses before planning a run that is missing, executed or not the
newest, and `persist=False` with a replace (ValueError). At persist
time, inside ONE transaction: a guarded UPDATE first (`WHERE
index_run_id = ? AND status != 'complete' AND index_run_id = (SELECT
MAX(index_run_id) FROM index_run)` — a Mark executed or a newer run
landing during the ~1.6 s plan is caught here; no row updated →
rollback + ValueError) that moves `planned_start` to the snapshot's
fetched_at (never later than `datetime('now')`; review 2026-09-28),
sets `opened_at = COALESCE(opened_at, planned_start)` and rewrites every
per-run column the INSERT writes (wallets, `compressed_saving_isk`, the
three freight rates, both price bases, both slot pools,
`structure_market_id` — one shared value set, so the two cannot drift),
never run_number, status, actual_start, planned_end or completed_at;
then the run's `index_run_item_pipeline`, `index_run_item` and
`index_run_invention` rows are deleted in that FK order and the usual
INSERTs write the new plan; one commit. `run_purchase` and
`run_purchase_refine` rows stay. Any exception in the persist step (create
or replace) rolls back and re-raises — `ledger._begin` does not open a
transaction when one is already open, so the matcher that runs next would
otherwise commit a half-deleted run.

**Decision prices and fill prices (user ruling 2026-12-11).** Every
price a plan reads arrives on the `Snapshot` — the engine never reads a
market table — so the prices a plan DECIDES at are an input, not the
clock. `POST /run` has two modes for the open run:

- `mode=stock` (▶ Update stock): the live snapshot (stock, jobs, pools,
  today's prices) is the FILL snapshot; the DECISION snapshot is the
  same stock with its price side replaced by the run's saved set
  (`engine.with_price_inputs`) — per type, never per field: a type the
  set priced (it has a `prices` entry) takes every price field from the
  set, absent where the set has none; a type the set never priced (a
  pipeline added since, an input with no quote then) takes every field
  from today's, is counted in the flash, and joins the saved set. Two
  fields go by their own keys so nothing recorded floats: the finals'
  sell quotes and CCP's adjusted prices (recorded for types with no
  market quote too).
  `plan_index_run(…, fill_snapshot=)` hands the fill snapshot to Phase
  7.5 alone — the sourcing pass walks today's ladders, so what is left
  to buy is priced, split between the venues and compressed-sourced at
  today's book — and the decision snapshot to everything else: Phases
  4-7 and the feedback loop (build or buy, the market split, the slot
  allocation, the alchemy savings moves and the profit tail), the route
  re-stamp's Phase 1 fallback and the install check's ranking.
  **Split rows keep their decided build** (review 2026-12-11): the
  saved ladders still hold the cheap rungs this cycle's own purchases
  took, and the fill-aware rule (`_market_split`) walking them again
  over the smaller deficit bought them a second time — 14,760 of 44,280
  bought and landed, 14,760 "more" listed and the jobs halved; that
  bought too, the row flipped to buy outright at a fill far above its
  build cost. With a decided split on record the bought share is capped
  at what the deficit leaves beyond the decided build — `build` less the
  units installed of it since (`installed_qty` − the decision's) — and
  the cheap units past the cap, the ones already bought, are skipped so
  the walk continues on the rungs behind them (`_skip_cheapest`). So a
  purchase that landed comes off the bought share first and the jobs
  stand; a purchase still in transit is relisted, never built for; with
  the jobs installed only the purchase is left. A row the market beat
  outright, or built outright, records no split — walked again it
  decides the same. With the
  prices held, the buy list moves only with the stock: replaying the
  five ESI snapshots of 2026-11-16…30 on production data at one price
  set, the 137 B list fell to 9.5 B as purchases landed and no line
  grew beyond 0.19 B in total (isotopes burned as fuel; three for-sale
  jobs that fitted once slots freed).
- `mode=prices`, and the route's default (Re-Plan @ Today's $$$): one
  snapshot for both, as before the ruling; the set is saved again.

A run with no usable set (planned before the table; a set stamped for
another run; an unreadable document) is decided at today's prices on
its first ▶ Update stock, which says so and saves them. Settings are
never frozen: a changed pool, pipeline, blacklist or rate reshapes the
plan on either button. `GET /run/preview` — the pop-up — plans the
open run at today's prices with `persist=False`, settles and writes
nothing, and diffs the result against the run's persisted rows
(`web._replan_diff`): a raw at its whole purchase (direct units + the
units a compressed buy covers; the ore itself never a line — a change
of SOURCING alone, ore against direct or one ore against another, is
counted in `resourced` and said in a note, since ▶ Update stock
re-sources what is left at today's book as well), action
flips among build / buy / both with the re-plan's own saving per unit,
and the profit tail's jobs per route valued at
`Plan.alchemy_sale_candidates` — what one job of each route the tail
could price is worth at the plan's prices (transient; recorded by the
alchemy pass, read by no decision).

### Phase 1 — Snapshot inputs

- ESI **corporation** assets (2026-08-20; per-corp opt-out via
  `esi_corp.count_assets` since 2026-08-25 — an opted-out corp skips the
  assets pull), plus PERSONAL hangars only for characters with
  `pool_character.count_assets` on (default off), filtered to tracked
  systems → `on_hand_qty`. Assets inside
  containers count; each corp endpoint family (assets / jobs / wallets) is
  retried across pool characters until one holds the role. Unless
  `count_fitted_stock` is on (v1.9), assets fitted to or loaded in ships and
  structures (module / rig / subsystem / service / fuel / core / drone /
  fighter slots and bays) and assets deployed in space (singletons whose own
  location is a solar system — anchored Upwell structures, sov hubs, POCOs,
  starbases) are skipped; items stored INSIDE an excluded structure still
  count.
- **Hangar compressed ore counts as its raws** (v1.29 revision 6, user
  ruling 2026-09-28). At the top of `plan_index_run`,
  `engine._with_hangar_ore` credits every raw with what the snapshot's
  compressed ore / moon ore / gas reprocesses into
  (`industry.refined_equivalents`, pure over the injected Refdata, the
  yields passed in): per compressed type whose source converts — its
  kind's yield (`compressed_ore_yield` for ore and moon ore,
  `compressed_gas_yield` for gas) is above 0 and at least one output is
  in `config.COMPRESSED_SOURCE_GROUPS`, the same predicate as the
  matcher's `buying._OrePass.convertible`, which is what excludes ICE
  (its outputs are Ice Products only) — `batches = units //
  portion_size` (a short stack credits nothing) and every output gains
  `CompressedSource.batch_output(batches, m, yield)`, one floor per
  material over the hangar total. The Settings compressed toggles do not
  gate it (they pick what the plan may BUY), and no reprocessing tax
  applies to units. The plan runs against a copy of the snapshot whose
  `on_hand` includes the credit (the caller's is not mutated), so Phase
  4, the alchemy pass's added raw rows, the allocation and final
  availability, the backfill and the install check all read one stock
  figure — the install check treats the credit as startable input,
  true once the ore is reprocessed. The credit is persisted per row as
  `index_run_item.on_hand_from_ore_qty` (inside `on_hand_qty`);
  compressed ore rows net no hangar ore, so nothing counts twice. The
  matcher keeps its own copy of the arithmetic for purchase lines (a
  test pins the two agree; the hangar total can exceed the sum of the
  per-record floors by under one batch per record). Known limit: an ore
  bought earlier in the cycle that the re-plan chooses again keeps its
  ore lines (the run chose it), and its credited raws' stock slice stays
  at the plan's effective cost in realized costing.
- Active industry jobs (corp AND personal) → `in_progress_qty` per item as
  `Σ(runs × portion_size)`, filtered by DELIVERY location to tracked systems
  (unresolvable locations keep the credit). **In-flight production counts as
  stock**, preventing duplicate recommendations for work already underway.
- Capacity per pool: the user-entered slot totals, as they are (v1.29
  revision 6, user ruling 2026-09-28 — `snapshot_from_state` subtracts no
  running jobs; the 2026-08-20 multi-cycle netting and
  `_multi_cycle_overhang` are gone). Jobs installed this cycle drop out
  through stock, so a mid-cycle re-plan assumes every configured line
  is free.
- Price snapshot per configured source — since v1.10 one quote per type from
  `market.buy_quotes`: the hub cache (with its v1.9 region-wide fallback)
  against the structure market's cached sell ladder, the cheaper LANDED
  venue winning (`costing.choose_buy_venue`: price + that venue's flat
  freight-in × packaged m³; tie → hub; finals excluded → hub). The
  `Snapshot` carries the chosen raw price plus `buy_venue` and
  `structure_units_cheaper` per type; cache-only, no network.

The app does not read these skills — slot totals are user-entered — but as
player guidance for choosing the numbers, each pool gives 1 line plus one
per level of:

| Pool | Skills |
|---|---|
| Manufacturing | Mass Production (3387), Advanced Mass Production (24625) |
| Reaction | Mass Reactions (45748), Advanced Mass Reactions (45749) |

### Phase 2 — Expand demand per pipeline

Expand each active pipeline's final product at `output_qty_per_run`
**topologically** (revised 2026-08-20): demand for an item is merged across
ALL of its consumers before its run count is derived — ceil once per item,
not once per demand edge, matching the single merged job set the engine
installs. At each material, decide whether it is buildable (has a blueprint)
or raw; self-consuming legacy blueprints stay cycle-safe. ME and facility
bonuses are applied at every level, so quantities reflect what a
job actually consumes. Settings resolve as: explicit `blueprint_setting` → global intermediate
default (the ESI owned-blueprint step was never wired and was struck
2026-08-20 along with its scopes).

Cycle-safe: a material that transitively requires itself is treated as raw.

**Production blacklist (v1.3).** The user can mark categories (checkboxes
over product groups: fuel blocks, R.A.M. tools, T1 hulls-as-components, the
component and reaction families) and individual items as *buy, don't build*.
Blacklisted buildables are treated as raw during expansion — bought
just-in-time, their sub-chains never expanded. Never applies to a pipeline's
final product. Tables: `blacklist_category`, `blacklist_item`.

### Phase 3 — Merge into unified demand

Sum each item's requirement across every pipeline that needs it. Populate
`index_run_item_pipeline` with each pipeline's share.

### Phase 3.5 — Cycle need at the jobs' own rounding (v1.27.1, user ruling 2026-09-09)

`bom.expand`'s `merged_min` rounds each item's cycle as ONE merged job
(ceil once per item). The jobs Phase 7 installs round PER JOB — six
one-run Thanatos jobs each round their capital engines up separately, a
saturating reaction runs a full window per job, an intermediate rounds
its runs up to uniform jobs, a sub-capital final builds whole copies —
so a stage stocked to the merged figure started every cycle a few
percent short of what its consumers' jobs draw. The 11-run execution
simulation of 2026-09-09 (a copy of the installed data, the install
check's jobs executed each cycle) showed exactly that: nothing short
from the fourth run, then a 1–3 % shortfall alternating every other
cycle on the capital components, the fullerene reactions and the FTL
interlink communicators, holding back up to 8 of 745 job rows, and a
4 % buffer only shrank it. The user ruled to size the target at the
jobs' rounding instead.

`_cycle_need` walks the merged chain top-down in depth order (every
consumer sits shallower than its material, so each item's cycle is
complete before it is packed), starting from the finals' requested
output, and propagates each item's cycle quantity through the packing
Phases 5–7 will give it: whole runs by `_runs_for_units` (whole copies
for a sub-capital final), jobs at its window (`_job_windower`, the
helper `_size_jobs` now shares), then `_steady_packing` — an
exact-quantity ship as Phase 7's divmod split, a saturating reaction as
full windows per job, everything else as uniform jobs rounded up. The
result is `cycle_need_qty` on every item (persisted; the Stockpile tab's
*Cycle need* and the deficit dialog read it, falling back to
`merged_min_qty` on older runs) and the per-consumer shares the feedback
loop prorates by (`_steady_shares` is now this pass). Within one pipeline `cycle_need_qty ≥
merged_min_qty` (a sum of per-job ceilings is never below the one
ceiling); across pipelines that share a consumer it can be LOWER, since
`merged_min` sums each pipeline's separately rounded runs while the
pass merges the demand before rounding (review 2026-09-09).
`merged_min_qty` stays the BOM figure and the pipeline-share
attribution basis. A line stocked at these targets installs every
planned job — what the install check verifies — given slots for every
stage: a stage denied slots leaves its inputs' targets prorated down
(ruling R7), so the re-plan that grants them slots finds those inputs
short. The composite extra-runs adder still
applies on top — with the saturation overshoot now inside the target,
it is a pure additional buffer the user may lower.

### Phase 4 — Targets and deficits

```
target_stock_qty = cycle_need × (1 + stockpile_buffer)             [intermediates/raw]
                 = requested output qty                            [final products]

deficit_qty      = wave_left + max(0, component share − free_stock)  [final products, Phase 4]
                 = wave_left + max(0, consumers' draw − free_stock)  [final products, feedback loop]
                 = max(0, target + cycle_need − on_hand − in_progress)  [others]

  wave_credit = min(wave, installed_qty)      installed_qty: units started after the cycle cut
  wave_left   = wave − wave_credit            wave: requested (whole-copy units once part is installed)
  free_stock  = max(0, on_hand + in_progress − wave_credit)
```

**This cycle's installed finals (v1.29 revision 7, user ruling
2026-09-29).** Final jobs started inside the current buying cycle are
this cycle's wave; the plan sizes the rest (`engine._final_wave`, one
rule for Phase 4 and the feedback loop's final branch).
`plan_index_run(…, cycle_cut=)` takes the moment the cycle opened (web's
`_cycle_cut`, from `buying.buying_windows`: the open run's window's
lower bound; with no open run, the last Mark executed; with no run,
None) and `_installed_this_cycle` sums the units of every
`Snapshot.job_starts` pair whose start is STRICTLY after it — both sides
parsed with `costing._when`, never compared as text (on the same day
SQLite's `2026-09-25 10:00:00` sorts before ESI's
`2026-09-25T09:30:00Z`); a job started in the cut's own second is the
previous wave's, like the windows' `(lo, hi]`. No cut or no record → the
full wave. `installed_qty` is stamped on every merged row (before
`_apply_targets`, again before persisting) and persisted.
- `free_stock` nets the wave's installed units out of the stock a
  dual-role final's component share draws on — in-flight output (or,
  delivered, the hangar) already holds them, so netting the share
  against the raw stock would credit them twice (requested 8, another
  pipeline drawing 4, 8 installed: the share still builds 4). A wave
  delivered and sold since is still netted out, so the share errs toward
  building.
- A sub-capital final built in whole copies counts its wave in the
  whole-copy units it was planned at once part of it is installed
  (`_runs_for_units(requested) × portion`), and sizes the remainder in
  exact runs (`_runs_for_units(…, whole_copies=False)`): 8 requested on
  10-run copies is a wave of 10, and 5 installed leave 5, not 3
  re-rounded to a fresh copy. With nothing installed the wave is the
  request, sized as before.
- The `_cycle_need` seed (Phase 3.5) stays the FULL wave: it is every
  stage's target basis, the R7 proration's shares and the realized-cost
  basis, none of which may shrink as the wave installs. And a consumer
  counts as holding jobs this cycle for R7 when `runs_allocated > 0` OR
  `installed_qty > 0` (feedback loop and the composite adder), so a fully
  installed wave plans 0 runs of the final and leaves every intermediate
  unchanged — the components built now are the next wave's stock.
- The low-stock projection's stock term for a final is `wave_credit +
  free_stock` (= `max(on_hand + in_progress, wave_credit)`), so a wave
  installed, delivered and sold before the next update is not flagged.
- Known limits (unlikely, not impossible): the cut is a PC-clock click
  (`completed_at` / `opened_at`, SQLite `datetime('now')`), the start
  dates CCP's server clock — finals of the executed cycle installed
  after Mark executed, or within the clock skew of it, count as the new
  cycle's wave, which under-plans by that many (the Industry Jobs badge
  shows it); on the first cycle, finals installed before the first
  ▶ Plan are planned again. ~~and the Profit tab counts those hulls on
  both executed runs~~ — since the user's ruling of 2026-10-24 the
  Profit tab counts a hull on the one run whose buying window holds its
  job's start (`costing.hull_cost` over the `industry_job` record,
  feature 19), so a late install counts once, on the new run.
- Known limit (review 2026-09-29; the planning side stands, see §11
  "Busy lines after the installs"): the slot pools stay the configured
  pools (ruling R2, 2026-09-28), so after the installs fill every line a
  re-plan still lists a slot-limited final's (or reaction's) rest as
  jobs to run now — Hulk ×8 on 6 manufacturing slots, 6 installed: 2
  more listed — and its inputs replace the fallback purchases on the Buy
  tab. ~~and `costing.hull_cost`'s started count counts them as started
  (8, not 6)~~ — the Profit tab now counts what ESI shows installed (6),
  the plan's started figure (8) surviving only as the fallback where the
  job record does not reach the run (user ruling 2026-10-24). Netting
  this cycle's still-running jobs out of the pool the re-plan sees would
  fix the relisting, but reopens R2; it is not built.

(`cycle_need` — Phase 3.5, one cycle's consumption at the jobs' own
rounding — replaced `merged_min` in every target and deficit formula on
2026-09-09; the text below predates that and reads `merged_min` for the
one-cycle term.)

> **Corrected 2026-08-16.** The original deficit (`target − stock`) drained
> the pipeline: a fully-stocked stage planned zero jobs, this cycle's
> consumers emptied it, and the line oscillated full/empty one cycle out of
> phase. The deficit now includes one cycle's consumption (`merged_min`),
> so a stage always ends the cycle back at target. Steady state: every
> stage builds exactly one cycle's worth every cycle. From empty stock it
> orders target + one cycle's worth (priming the pipe while feeding this
> cycle's jobs).

Composite reaction **inputs** receive an additional
`composite_reaction_extra_runs` runs' worth of material on top of the target.

**Unrefined credits (v1.4).** With alchemy enabled, unrefined items on hand
or in flight count as their reprocess outputs — composite AND recovered
inputs — at `floor(qty × base_output × yield)`, credited to
`in_progress_qty` (not on-hand: a manual reprocess still stands between
them and usable stock) before deficits are computed. Once the user actually
reprocesses, the next ESI snapshot replaces the credit with real items; if
they never reprocess, the credit persists and nothing double-orders either
way. Planning uses the yield *setting*; Phase 8 records the *actual*
reprocess results.

### Phase 5 — Buy vs. build sizing

> **Revised 2026-08-16 — raw inputs are just-in-time.** Raw materials are no
> longer bought to a stockpile target. After slot allocation (Phase 7), each
> raw input is bought to cover exactly what this cycle's **allocated** jobs
> will consume, × (1 + `input_purchase_margin`, global setting, default
> 0.05), net of on-hand and in-progress. Zero allocated consumers → zero
> purchase. Because reaction jobs saturate their full window, their input
> overshoot is captured exactly — superseding the composite-extra-runs
> approximation for raws. The stockpile buffer now applies to buildable
> intermediates only, and `low_stock` no longer fires for raws (near-empty
> raw stock is by design).

Buildable items → capacity math:

```
max_runs_per_job          = floor(max_run_duration_hours / time_per_run)
                            … capped at runs_per_bpc (pipeline finals) and,
                            for BOTH activities, at the in-game per-job
                            ceiling: ceil(30 days / MODIFIED time_per_run) —
                            the last run may overhang, and a single run over
                            30 days still installs as 1 run (user-verified
                            2026-08-21; see §5). ~~Reaction formulas
                            additionally clamp to their maxProductionLimit
                            where lower.~~ Struck 2026-09-05 (ruling R2,
                            client-verified: the client accepts more runs
                            than a formula's maxProductionLimit) — the
                            30-day rule is the ONLY reaction ceiling.
total_runs_needed         = ceil(deficit_qty / portion_size)
jobs_needed_unconstrained = ceil(total_runs_needed / max_runs_per_job)
```

**One job per slot for the full cycle.** Jobs are installed simultaneously and
cannot be restarted mid-cycle, so a slot is never reused within a run.
`max_runs_per_job` describes how much work packs into one job;
`jobs_needed_unconstrained` describes how many *parallel slots* are required.

Where `time_per_run > max_run_duration_hours`, the job spans multiple cycles. It
occupies its slot until complete and is excluded from new recommendations by the
active-job check in Phase 1.

### Phase 6 — Slot allocation under contention

Grouped by pool (manufacturing, reaction). First, INTERMEDIATES whose build
savings are zero or negative never get slots regardless of contention —
building above the LANDED market price (raw + the venue's courier rate × m³,
2026-08-23) wastes ISK, so Phase 7 buys their deficit instead
(2026-08-20). Since v1.26 that judgement is **fill-aware**
(`_market_split`): the item's cycle quantity (`total_runs_needed ×
portion`) walks its merged Jita + structure ladder (`_LadderLookup`,
`costing.rungs_taken`) rung by rung against the chain cost — the units
at or below it are bought (`market_buy_qty`), the rest is built with the
jobs re-sized to that part (`_resize_build` through the same
`_runs_for_units` rounding), and the dearer rungs become the only
purchase fallback a capacity shortfall may take (`market_fallback_qty`;
beyond them the shortfall is unmet) — together with, for a saturating
reaction, the cheap rungs its whole-job clamp declined to buy (review
2026-12-05: they are still on the market, so a row denied its job may
buy them). The MILP weight of the built part
is its saving against those dearer rungs; with none, the built units
have no fallback and rank with the unpriced contenders. Every unit
cheaper on the market still flips the item to a whole buy; no rung
anywhere (no ladder and no quote, e.g. the steady-state plan) leaves the
single-quote figure in force. The chain cost's own INPUTS stay at their
Phase 1 quotes. Pipeline finals are exempt (2026-08-21): they are built to
sell, and their negative paper margin surfaces as a badge, not a buy order.
Among the remaining contenders, if demand fits capacity everyone gets what
they need. Otherwise pipeline FINALS take their slots first, then unpriced
items (neither has a purchase fallback — finals by decision 2026-08-21,
unpriced items by necessity), and the remaining slots are optimized as a
MILP via `scipy.optimize.milp`:

- **Objective:** maximize total build savings, where savings per unit =
  the item's **landed buy price** (its venue's raw price + that venue's
  courier rate × packaged m³ — 2026-08-23; the item's own inbound freight
  was missing before, which biased bulky intermediates toward "buy") − the
  **vertically-integrated chain cost** (2026-08-21): each
  stage costs its install fee plus its inputs, every buildable input priced
  at min(buy at market + inbound freight, build from its own chain);
  bought units carry inbound freight on packaged volume at THEIR venue's
  rate (v1.10: Jita or structure leg); finals add their
  pipeline's per-hull BPC amortization; unpriced raw leaves cost 0 and are
  counted for a UI badge (`savings_unpriced_inputs`). Savings stay GROSS of
  sell-side fees (build-vs-buy avoids a purchase, not a sale).
- **Variables:** each non-saturating item's LAST job is a separate integer
  variable weighted at only the residual runs Phase 7 will grant it (a
  full-window weight favored nearly-empty jobs); saturating reactions keep
  one full-weight variable.
- **Constraint:** slots available per pool. Solver failure raises loudly
  rather than silently flipping the pool to buys.
- **Fallback:** priced INTERMEDIATE losers are not left unfulfilled — their
  shortfall becomes `recommended_buy_qty` (lowest-margin items are the ones
  bought) — capped, since v1.26, at the units the dearer rungs hold
  (`market_fallback_qty`); the rest is unmet ('+unmet' on the Stockpile tab,
  the Industry Jobs tab's Unmet count). A final's shortfall is never bought: it
  stays a `capacity_limited` unmet build.

Items with no snapshot price on record (no orders at the hub, or never
fetched) are never flipped to buy — their shortfall remains an unmet deficit
flagged `capacity_limited` rather than producing a fictional purchase order.

**Stock-aware backfill (v1.27.1, user ruling 2026-09-09).** A job stock
cannot feed this cycle holds no slot in practice. After the MILP, the
install check's rationing core (`_ration`, §7 Phase 7.6) runs at
ALLOCATION-time availability (`_allocation_availability`): raws,
market-beaten intermediates and priced built fuel blocks unlimited
(Phase 7 buys them just in time; fuel since 2026-09-12),
every other buildable at stock on hand + in-flight output + the units
the market already beat (`market_buy_qty`) + the fallback buy its
uncovered need will get in Phase 7 (`_fallback_buy_of`: the need its
allocated jobs — sized as Phase 7 will size them, `_sized_runs` — and
the alchemy output not credited to its market-beaten share leave, capped at the dearer rungs — a capacity
loser's units are bought, so they ARE there for its consumers). Per pool, the slots of the allocated jobs
that cannot start are `freed`, and go — finals first, then unpriced
contenders, then priced ones by savings per job — to the contenders
still short of their unconstrained need, each for as many extra jobs
as the LEFTOVER stock feeds (`feedable`: a binary search on the extra
jobs' draw against what the startable jobs left — the jobs sized as
Phase 7 will size the row once it holds them, `_sized_runs`: a
saturating reaction at full windows, a final or an exact-quantity ship
at the runs it still needs, anything else re-split uniform and rounded
UP across ALL its jobs, so the round-up of the existing jobs counts as
extra draw over the allocation-time model the rationing charged —
review 2026-09-10). One
guard: a priced intermediate's extra jobs replace part of its own
fallback buy with output that lands at the END of the cycle, and its
consumers' startable jobs were counted on that buy — so the backfill
may only convert the part of the buy no startable consumer draws (the
exact Phase 7 sizing before and after the extra jobs, against what is
left of the item itself); otherwise a lower-savings loser would
un-start the higher-savings consumers that beat it. The starved jobs
keep their allocation — they wait for stock and keep their suppliers
sized — so a pool's PLANNED jobs may now exceed it (`backfilled_jobs`
counts the extras per row; the slots stat shows "· plan N"); its
STARTABLE jobs never do (Phase 7.6 caps them). The backfill runs
inside the sizing loop, so the extra jobs' raw draw is bought like any
other. The steady-state planner passes `backfill=False`: a what-if has
no stock to backfill from and allocates within its pool (review
2026-09-10).

### Phase 6.5 — Alchemy substitution (v1.4)

Runs after slot allocation, only when `alchemy_enabled` and the reaction
pool has slots that no STARTABLE direct job holds (v1.27.1, user ruling
2026-09-09: `spare = slots − startable direct jobs`, the same
allocation-time rationing Phase 6's backfill uses). Direct reactions are
~10× more slot-efficient, so alchemy never takes a slot a startable
direct job holds: the free slots are the pool less the startable direct
jobs — the unstartable jobs' slots, of any item, included — and each
swap drops the composite's own unstartable direct job where it has one
(it held no slot, so the alchemy jobs cost their full count) or else a
startable one (its slot is reused, `jobs − 1` net, its inputs back in
the pot); the alchemy jobs must themselves be startable — their fuel
block is checked against the leftover stock (a priced fuel block is
never short: a built one's shortfall is bought just in time, Phase 7,
2026-09-12, and a blacklisted one is a raw); only inputs that are plan
rows are tested, since goo no direct formula demands is not a plan row
until the pass adds it and is bought just in time (review 2026-09-10).
Ranking is by savings as ever (user: alchemy "follows the original
rules"). Until 2026-09-12 this applied only to a pool full on paper; a
pool even a few jobs short of full counted `slots − allocated` with no
startability test, which hid every unstartable job's slot (run 19: 523
of 540 planned, 444 startable — the pass saw 17 spare, 96 were free,
and 79 reaction slots stood idle while cheaper routes were turned away).

**Replacing a purchase** (user rulings 2026-09-11 and 2026-09-12). Beside
the swap, alchemy may supply units the plan BUYS, judged against the
landed market price instead of the direct build: a composite bought
outright (its whole uncovered need), and the market-beaten share
(`market_buy_qty`) of a split row that also builds — Ferrofluid in run
19 built 4 jobs and bought 903,200 at 30.1k against a 17.3k route, and
the share never reached the pass while the row held jobs. Both moves
compete in one ranking (ISK saved on the units supplied, per net slot);
a buy move frees no slot, so its jobs cost their full count, and it
takes partial bites. Output aimed at the market-beaten share is
`alchemy_buy_qty` and is credited against that purchase only — Phase 7's
build shortfall and `_fallback_buy_of` subtract the rest of the output,
never both. **Timing guard:** a purchase arrives now, alchemy output at
the end of the cycle after a reprocess, and the install check counts the
purchase but never the output — so a move may shrink an item's purchase
only while it still covers what this cycle's startable consumers draw
beyond stock (on hand + in flight); the slot backfill's rule for replaced
buys. In steady state stock covers the draw and the whole purchase is
replaceable; the guard binds while stockpiles fill.

Routes are derived from data, no hardcoded pairs: a reaction formula whose
product's reprocess outputs contain another reaction formula's product is
an alchemy route for that composite (17 exist). For each routed composite
that holds direct jobs, buys a market-beaten share, or is bought outright:

```
direct_unit  = (Σ inputs @ landed + install) / 200
               (each route costed at its own job scale — runs =
               max_runs_per_job — so once-per-job material rounding
               amortizes as installed, 2026-08-21)
alchemy_unit = (Σ inputs @ landed + install − recovered @ landed × yield)
               / (base_composite_output × yield)
```

Inputs and the recovered credit price LANDED — venue price plus that
venue's courier rate on packaged m³, the same leg every other buy decision
uses (2026-08-24; raw prices before that). Freight does not cancel between
the routes: at 55% yield the unrefined route hauls ~1.8× the volume per
composite unit, so the raw comparison overstated alchemy by ~500–1,250
ISK/unit at 900 ISK/m³ and flipped marginal routes (run 49: Hexite +1,304
raw, −130 landed).

Both recorded on the composite row; alchemy is a candidate only when
strictly cheaper. Then a greedy swap loop: drop one direct job, add however
many alchemy jobs cover the RESIDUAL deficit that job was covering
(`needed − (jobs−1) × out_per_direct_job − alchemy output so far`). The
last direct job of an item is mostly overshoot, so the first swap is cheap
— often one alchemy job at zero net slot cost; wholesale replacement only
happens when spare slots and `max_alchemy_jobs_per_type` genuinely allow
it. Moves are ranked by ISK saved on the units their jobs supply per net
slot consumed. Coverage never drops below the deficit, and displaced direct
jobs are not a capacity shortfall (Phase 7 credits `alchemy_output_qty −
alchemy_buy_qty` against the build shortfall, `alchemy_buy_qty` against
the market-beaten purchase).

Alchemy jobs are ordinary reaction installs of the unrefined formula: they
saturate the cycle window, occupy reaction slots, and their inputs join the
Phase 7 just-in-time purchase pass (inputs the chain doesn't otherwise
demand, e.g. Cadmium, are added as raw plan items). The plan's Alchemy
section lists the installs plus the manual step: "Reprocess N Unrefined X →
~M X (+R goo back)".

**Alchemy blacklist (schema 14, 2026-10-30).** A route whose composite is
in `alchemy_blacklist` (the Settings page's "Never run" grid) is skipped
before the candidate loop — no savings move, no for-sale job, no
comparison stamped on its composite, and `_add_alchemy_ids` prices nothing
of its own. Unrefined stock on hand still credits the composite in
`_apply_targets`: that is stock the user holds, not a job the plan asks
for.

**Alchemy for profit (schema 14, user request 2026-10-30).** With
`alchemy_for_profit` on (and alchemy enabled), the pass ends with a profit
tail over the `spare` the savings moves left: every unblocked route whose
unrefined product is no plan row and whose composite is a saturating
reaction (the same guards as above) is costed for SALE —

```
net_unit   = net_proceeds_per_hull(Jita hub quote of the composite)
             — the Profit tab's / Ledger's sell reference (user ruling
             2026-10-30: the hub quote at the configured basis, not the
             best buy order), less sales tax, broker fee, the SCC
             surcharge and freight-out on packaged m³; the structure
             venue's price never stands in; no quote → not a candidate
route_unit = (Σ inputs @ landed + install − Σ recovered × yield × value)
             / (base_composite_output × yield)
             value = landed buy price where the chain BUYS that goo (a
             plan row with merged_min_qty > 0 — it offsets a purchase),
             else its own net Jita proceeds (it would have to be sold)
```

Candidates with `net_unit > route_unit` are ranked by **profit per slot**
(`(net_unit − route_unit) × out_per_job`, one slot per job) and placed
greedily: the best route takes `min(cap − its jobs so far, spare_tail, the
jobs the fuel block left in stock can start)` — the per-type cap is the
one `max_alchemy_jobs_per_type`, shared with the savings jobs of the same
formula AND with the formula's jobs already started this cycle (the
`industry_job` record after the cycle cut: an installed for-sale job is
never listed again), and the fuel test is the savings moves' (`fuel_need`
/ `fed`, route-only goo bought just in time). **Capacity (ruling (a),
2026-10-31):** `spare_tail = spare − the reaction jobs started this cycle
that still hold a line` (active / paused / ready, started after the cut;
no cut yet → every running job counts). For-sale jobs have no deficit to
drop out through once installed, so R2's configured pools — right for
every deficit-bounded consumer — would list them into busy lines on each
mid-cycle re-plan; the savings moves keep `spare` as R2 gives it. The
guards: the alchemy blacklist, the overwrite guard, the non-saturating
groups, any pipeline's final, active or not (sold as a final, never
twice — the Ledger's finals set; the settle likewise never releases a
hold on a final) and
**the Production Blacklist (ruling (h))** — a route whose unrefined
product or composite the per-item list or a blacklisted category rejects
gets no for-sale job. The jobs land on the same unrefined row as any
savings jobs of that formula, counted in `alchemy_profit_jobs` (NEW jobs
to run now) with `alchemy_sale_net_unit` / `alchemy_route_unit_cost`
stamped; the composite row — where the chain has one — is **never
touched**: no `alchemy_output_qty`, no purchase shrunk, no direct job
displaced, no low-stock effect. The output is the user's to sell. Phase 7
buys the for-sale jobs' goo just in time like any alchemy input. A route
with an input the plan would have to BUY unpriced is skipped (a cost
that counted it at 0 would invent a profit; an input the chain builds,
a fuel block with a build row, is exempt and counts 0 unquoted as it
always has) until a price refresh prices it (review 2026-12-05: the
same test now also drops the route from the SAVINGS candidates, where
an unpriced goo had been costed at 0 — `engine._route_has_unpriced_buy`)
— the settings
save says so when Alchemy for Profit is switched on or a route leaves
Never run — and the price set keeps every composite a hold still values
(live, or with units released without an attributable price) whatever
the flags say, so "today's quote" is today's.
**Ruling (f):** once Phase 7.5 has fill-priced the purchases,
`engine._restamp_route_costs` re-stamps each for-sale row's
`alchemy_route_unit_cost` with every input the plan BUYS outright priced
at its row's fill-priced landed average (what the plan pays — a row the
compressed ore covers exactly counts as bought at its effective cost; a
built fuel block keeps its Phase 1 landed quote), recovered goo credited
the same way where the chain buys it — the choice and ranking stood at
the Phase 1 quote; the hold keeps a fill-priced cost across a later
re-plan that buys nothing of the route (the goods already landed), so
the buy → update → install turn freezes what was paid. **Ruling (g):** the install check rations an alchemy row's
for-sale runs in a third pass over what the chain's consumers left, and
the pool-overflow trim cuts for-sale jobs first (lowest profit per slot
first), so a cut always hits the for-sale share. The feedback loop's
extra-runs adder skips a row whose jobs are all for sale (its output is
sold, not stocked). `_add_alchemy_ids` prices every unblocked route's
composite, unrefined product, inputs and recovered outputs when the flag
is on, so an off-chain composite has a Jita quote to be judged by. The
Industry Jobs tab badges the rows `for sale`, folds the expected profit
into the Savings column ("Savings / profit"), lists the sell share in the
reprocess checklist, adds a **Sell in Jita** panel (per composite: Sell
qty — the hold's installed figure plus the row's new jobs' output after
the reprocess and the install cut — Released, Held, Expected profit, a
status, and Mark sold; net / unit and route / unit on hover, user wording
2026-10-30) and a **For sale** stat.

**The for-sale hold (user rulings 2026-10-31; rebuilt after the review of
the same day).** The plan has no other memory that those units are for
sale: ESI shows the unrefined jobs in flight and, once reprocessed, the
composite in the hangar, and both count as stock. The hold
(`alchemy_hold`, §6) is **anchored to the job record, never to the
plan's proposal**: a row stores `planned_qty` (the proposal, a display
and fallback figure), `route_unit_cost` (kept across a re-plan that buys
nothing of the route once a plan priced it at a fill — `cost_from_fills`),
and the anchors — `anchored_at` (the plan's snapshot time at the row's
first write), `baseline_units` (the pre-anchor installed units then),
`chain_units` (baseline + the plan's savings jobs' units) and `yield_`.
`magoo/holds.py` derives everything else at read time from
`industry_job` (every job's status as last seen, its `end_date` and
`completed_date`): of the window's installed units (active / paused /
ready / delivered — a cancelled job simply leaves the hold; a running
job the latest pull no longer reports, past its timer end, counts as
delivered at that end) those started at or before the anchor are the
chain's (a late install of the previous run), and of those started
after it the FIRST `chain_units − baseline_units` are the chain's, the
rest are the hold's for-sale jobs (`alchemy_sale_split`'s "savings
first"); `for_sale_qty` = their units ×
composite_qty × yield is the composite units ESI vouches for, so an open
run's hold is **0 until its jobs are installed** — it never hides a
proposal and never feeds back into its own re-plan — and exactly its
in-flight output after; `delivered_at` once no for-sale job is in flight
(`completed_date`, the hangar delivery; `end_date` for records pulled
before the column); `remaining = for_sale_qty − releases`. The plan's
persist (`holds.write_plan_holds`, the only writer) follows the plan
(proposal, savings share, route cost, yield) while the window shows no
job started after the anchor and FREEZES the row once one does — the plan the
user installed from is the last one written before the installs
appeared: installs become visible only through an ESI update's job
pull, and the row freezes at the first ▶ Re-plan after it — an update
alone never rewrites the row (it does not plan, user ruling 2026-12-04;
an open run's stored `planned_qty`, chain units and route cost move only
at ▶ Plan / ▶ Re-plan); a composite the plan drops keeps its row
with `planned_qty 0`; rows go only with their run. An executed run whose
window the pull log does not cover yet (`store.jobs_covered`; the usual
state between Mark executed and the next update) is read from the
record where that already shows for-sale jobs of the window — a job
installed after the last pull is missing until the next update, a
transient the next update's pull clears (the figures are derived from
the job record at read time; an executed run is never re-planned) — and falls back to
`planned_qty`, badged "plan figure", only while the record shows none
AND no pull reaches into the window at all (a pull inside it that
covers it up to the latest pull speaks: nothing was installed before
it, as the next update would show, so the usual Update → Mark executed
→ Plan turn never hides a declined proposal): evidence beats the proposal,
where hulls' Units wait for a covering pull because their plan figure is
complete by construction (verification 2026-10-31, a refinement of the
plan's D1). An open run never falls back: uncovered or not installed,
it holds nothing.

Planning (`_apply_targets`, after the unrefined credits) hides per
composite `Σ remaining over the LIVE holds − listed`, where `listed` =
the composite's units on Count-sales owners' open sell orders and in
outstanding item-exchange or courier contracts we issued
(`ledger.listed_lots`: units that have left ESI assets), each lot
attributed by its ISSUE date to the delivered holds whose life — first
delivery to expiry — contains it, oldest first, up to their delivered
unreleased units: an expired pile listed while it lived keeps its own
listing, so it does not shrink a live pile's hide, and a lot issued
after that hold ended is the live pile's (or chain surplus, when no life
contains it). The
pile cannot be told from the chain's own units, so the hide comes first
out of the formula's **unrefined pool** (on hand + in flight at the
Settings yield — the credit's own conversion; only the CREDITED part
reduces the row, so with alchemy off the unrefined pile bites nothing
that is counted) and then out of the **hangar**; never the recovered goo,
which does go to the chain; never more than is there. The hidden figure
is stamped `held_for_sale_qty` (and `held_from_credit_qty` for the part
out of the credit) and the Stockpile tab marks the row. Known limit:
listed chain surplus of a held composite is read as the pile while a pile
is in the hangar.

A hold **lives while its for-sale jobs are in flight and for one full
run after they deliver** (ruling (b): the user's cadence lands a run's
pile 2–4 days before the next run is marked executed, so a run-number
rule expired it as the pile reached the hangar): once `delivered_at` is
set, live while at most ONE executed run completed at or after it — a
count over `index_run`, so a delivery between runs needs no special case
and Reopen of the ending run revives the hold; `expires_after` names the
run whose Mark executed ends it; a hold the record shows nothing
installed for holds nothing and is never live — except an executed run's
plan-figure stand-in (a window no pull reaches into), which lives by the
old own-run-plus-next bound and hides its `planned_qty` until a covering
update. A
superseded run's hold is expired, which is why Reopen now refuses while a
newer planned run exists ("discard run N+1 first").

It **shrinks as sales are observed** (ruling (e): delivered holds only):
`ledger.settle_alchemy_holds` (BEGIN IMMEDIATE; run after the ESI
update's sales pull, before a plan, before Mark executed and before Mark
sold — the pages themselves never write) matches wallet sells and
finished item-exchange contracts of the composite — the Ledger's own
rules: Count-sales owners, no internal buyer, a price above 0 (a 0-ISK
hand-over is marked sold by hand), courier never — to the holds whose
for-sale jobs have delivered, live OR expired (an expired hold while the
run after the one that ended it is the newest executed; once a further
run is executed its history is closed and the scan of the composite's
sales stops growing; a hold on any pipeline's final never — its sales
are the finals' Ledger's), the sales taken in the order the units LEFT
the hangar (a contract by its issue date, a wallet sell by its fill) so
a contract issued early never finds its only eligible hold filled by a
later sale, oldest run first, each
hold taking only sales dated from its first delivery to its expiry (a
contract by `date_issued`: the items leave the hangar at issue) and only
up to its delivered, not-yet-observed room; units beyond that stay
unassigned — ordinary chain-stock sales. Each match is one
`alchemy_hold_release` row per (sale, hold) with the sale's id, price,
location and the hold's `unit_cost`; a second application of the same
sale to the same hold adds to its row; a contract is attributed over
every held composite and the finals at their quotes; an observed sale
REPLACES a by-hand mark of the same units (the hold's manual rows shrink
by the overshoot) rather than spilling onto the next run. **Mark sold**
(ruling (d)) applies its quantity oldest-first over the composite's
delivered live holds whichever run's page posted it, with an optional
price (ISK per unit received): priced, the units book realized revenue
with no fee or freight term; blank, they leave the hold with neither
revenue nor cost; each by-hand row has an undo.

The Ledger gains an **Alchemy sales** section (matched sales with net by
venue — a priced by-hand row at its entered price — cost at the
release's `unit_cost`, profit; cost only on rows that add net, so Net −
Route cost = Net income; the holds still held with their status and
expiry; apart from the finals' totals, charts and Top 10s); an executed
run's Profit tab an **Alchemy for sale** table per hold — Planned
(`for_sale_qty`), Sold (observed), by hand (priced / unpriced), Still
held, Realized net, Est. net (units sold in contracts with no
attributable price at today's quote, plus the live remainder at today's
quote; **ruling (c):** an expired remainder earns 0, keeps its route
cost and is badged "returned to stock"), Cost = (planned − by-hand
unpriced) × route cost with a live no-quote remainder's cost left out
and badged, Profit = Realized + Est − Cost — whose line
`costing.cycle_totals(cards, alchemy)` folds into the cycle's Profit /
Cost / Net proceeds ("incl. X alchemy" beneath, an "N alchemy unpriced"
badge apart from the hulls' unquoted count) and so into the Index Runs
list's Revenue / Profit; the open run's estimate adds its own hold at
today's quote, independent of the hull what-if. Planning → Profit's
what-if stays hulls-only. The hold's end is worded in three states:
"until run M+1 is marked executed" once delivered, "until the run after
the one its jobs deliver in is marked executed — jobs end <date>" in
flight, "not installed yet" before. Mark executed and Reopen say which
holds they end or revive; a hold standing at the plan's figure is worded
apart ("plan-figure hold ended" / "withdrawn" for the reopened run's
own stand-in: "count as stock again", never "unsold"), since nothing of
it was a pile.

### Phase 7 — Finalize recommendations and flags

```
runs_allocated         = min(total_runs_needed, jobs_allocated × max_runs_per_job)
                         … then rounded UP so every job of an INTERMEDIATE
                         runs the SAME count (v1.2: no short last job; the
                         slight overbuild lands in stock and nets off next
                         cycle). Pipeline finals and exact-quantity ship
                         groups are exempt (2026-08-20) — their last job
                         runs short, keeping requested/batch-rounded totals
                         exact (finals ignore stock, so overbuild would
                         never net off).
recommended_build_qty  = runs_allocated × portion_size
```

| Category | Rule |
|---|---|
| Subcapital ships | Round up to whole BPCs (`runs_per_bpc` — pasted, or materialised from the invention choice) when set; exact quantity otherwise (the global `ship_batch_multiple` was removed 2026-09-05, schema 6). **Capacity wins:** where rounding exceeds allocated slots, build what fits and set `capacity_limited`. |
| Capitals, Freighters, Jump Freighters | Exact quantities — never batch-rounded (`EXACT_QTY_SHIP_GROUPS`). |
| Reactions | A slot allocated to a reaction runs `max_runs_per_job` — the full cycle window — even if that overshoots the deficit. **Exception (v1.3):** Hybrid Polymers (974) and Molecular-Forged Materials (4096) size to the deficit like manufactured items (`NON_SATURATING_REACTION_GROUPS`). |
| Composite reaction inputs | Carry the extra runs buffer (applied in Phase 4; largely superseded for raws by just-in-time purchasing). |
| Built fuel blocks (2026-09-12) | A fuel block the chain BUILDS (not blacklisted) and a market prices buys the shortfall of this cycle's draw just in time: `allocated jobs' draw − on hand − in flight − what the row already buys` (no purchase margin, so a stockpile at target buys nothing), on top of its build (`_fuel_block_bought`, `config.FUEL_BLOCK_GROUPS`). Its own jobs deliver next cycle, and a reaction without fuel cannot start — direct reactions and alchemy alike. At allocation time its supply is therefore unlimited, like a raw's, so fuel never idles a slot. The build still refills the stockpile, so a cycle that bought a shortfall ends that much above target and the next cycle's deficit nets it off. An unpriced fuel block stays stock-limited. |

`low_stock` is set by projecting stock forward — current + allocated
replenishment − consumption by *allocated* downstream builds — and testing
against next run's expected minimum. Buildables only (raw inputs are
just-in-time by design). Suppressed until a pipeline has at least one EXECUTED run behind it
(re-keyed 2026-08-20 — the finished-batch signal died with the v1.5 move to
lag costing), since every stage legitimately reads low while priming.

### Consumption feedback loop (2026-08-21; iterated to convergence 2026-08-28)

Phase 4 estimates each stage's cycle draw as the steady-state `cycle_need` (the merged `merged_min` until 2026-09-09),
but the allocation's ACTUAL draw differs: catch-up consumers build more
than one cycle's worth, saturating reactions overshoot, and the game rounds
materials per job. After the draft Phase 7, supplier deficits are re-sized
against the allocation's actual planned consumption and Phases 5–7
(including the alchemy pass) re-run, repeating until the deficits stop
moving. A correction propagates one BOM tier per pass (`bom.expand` layers
depth strictly — every consumer of a material sits shallower than it), so
the loop caps at max buildable depth + 1 passes; the cap is also the guard
for the no-fixed-point case where tiers trade the last contended slots back
and forth forever (the final allocation stands, and its flags tell the
truth). Finals keep their wave rule (Phase 4 — since v1.29 revision 7
the loop's final branch re-sizes to `wave_left + max(0, draw −
free_stock)`, the same remainder Phase 4 uses, or the loop would put the
installed wave back), and `low_stock` /
`capacity_limited` evaluate the FINAL allocation — with the loop converged,
a surviving flag is a genuinely uncoverable shortfall. (Until 2026-08-28
the pass ran once on the first-order-error-dominates assumption; run 59
showed heavy multi-tier catch-up breaking it — six processed-material
low-stock flags, and capacity-starved buy flips sized off the stale draft
draw.) Review 2026-09-05: a dual-role final's re-sized deficit is its
REQUESTED quantity plus `max(0, component draw − stock)` (revision 7: the
wave left plus `max(0, draw − free_stock)`) — the component
share is netted against stock, the sale share never is (the 2026-08-27
rule, which the loop had been overriding); and an intermediate's stockpile
target is PRORATED each pass by the share of its one-cycle steady draw
(`_steady_shares`) that comes from consumers holding runs this cycle
(revision 7: runs allocated, or jobs already installed this cycle —
`installed_qty > 0`) — a
stage whose consumers all flipped to buy (or are over-stocked with no
jobs) has target 0 and is neither bought nor built, no floor kept (ruling
R7); the composite extra-runs adder applies only to composites holding
jobs, and `low_stock` judges a stage against `min(cycle_need, target)` (`merged_min` until 2026-09-09) so
an idle stage never reads as low. Note the consequence: an over-stocked
consumer (deficit 0, no jobs) counts as inactive that cycle, so its
suppliers are not stocked for it until it builds again.

### Phase 7.5 — Sourcing pass: fill pricing + compressed (v1.25)

After the loop converges and before the invention vintage, `_sourcing_pass`
prices every purchase by walking its Jita and structure sell ladders (§5 Buy
fill pricing — a buy may split across the markets, the remainder beyond the
stored ladders costs the last rung walked) and re-sources the raw minerals /
moon materials / gas from compressed purchases where the ladders make that
cheaper landed (§5 Compressed sourcing mechanics). Raw sizing never feeds job sizing, so the pass runs ONCE outside
the loop (whose passes delete non-buildable rows and would only churn the
injected ones). It reduces covered raws' direct buys, stamps their blended
`effective_unit_cost`, injects one synthetic buy row per chosen compressed
type (`recommended_action = 'buy'`, the fill average as `price_snapshot`,
its venue, the outputs tuple and ladder depth), and reports the landed
saving on the run. The steady-state planner never runs it (like alchemy):
the Slot Planner buys raws direct. Hangar compressed stock is not
re-sourced: since v1.29 revision 6 it reaches the pass already credited
as the raws it reprocesses into (Phase 1), so it lowers the raws'
deficits the pass sources, and its own ore rows net no hangar ore. The
pass's cost model is unchanged — it prices only ore the plan BUYS.

Since v1.29 the pass also persists the arithmetic it did, so realized
costing can re-do it against real prices instead of reconstructing it: per
chosen ore its landed cost, the reprocessing-tax term of that cost and the
allocation shares it gave each covered raw (`compressed_alloc`,
`compressed_landed_isk`, `compressed_tax_isk`), and per covered raw the
landed ISK of the direct remainder (`direct_landed_isk`). §6 states the
identity those four satisfy.

**Realized costing takes the purchase lines over the snapshot (v1.29).**
`costing.hull_cost` walks the lagged runs and loads each through
`_run_snapshot`, which — given the refdata and that run's persisted freight
rates — lets the run's `run_purchase` lines (derived from ESI since
revision 3, feature 20) win over its `price_snapshot`. A direct buy blends
its lines with the unbought remainder (`blend_purchases`): the result is a
raw unit cost plus every venue share, hub, structure and (since revision 4) other hauling at the
run's own rates and the delivered share hauling nothing. A
compressed-covered raw is re-blended instead, from the realized landed cost
of the ores covering it at the shares the pass recorded, the tax term left
at the plan's. Runs planned before v1.29 carry neither shares nor landed
totals, so those are approximated and the line is badged *approx.* What the
approximation cannot touch: an ore nobody bought contributes exactly its
plan cost, and neither does the part of a bought row's cost nobody moved —
a pre-v1.29 row prices its direct remainder from its OWN plan side (never
by backing it out of the persisted identity, which buried the ore's
unknowable refining tax in the one term a raw purchase replaces, so buying
a covered raw at the plan's own fill silently moved it by the tax) and
carries whatever the identity cannot explain through as a residual. A
v1.29 row's direct term moves by the lines' blend MINUS the no-line blend
of the same units, on top of `direct_landed_isk` (pre-release review
2026-09-30): the engine lands a remainder's unsourced units at the hub
rate (`fill_merged`), `blend_purchases` splits the whole remainder by the
filled units' venue share, and swapping one figure for the other moved a
thin-book raw by the whole freight gap on its first purchased unit. The
gap now stays put, like the residual, even once every direct unit is
bought. What IS
approximate is the SPLIT of a purchase's delta between the raws an ore
covers, which is what the badge means; and under the displacement rule the TOTAL across those
raws is not conserved at all, deliberately — see the ruling below. With
`ref` absent, or with no purchase lines on the run, `_run_snapshot` returns
the rows it returned before v1.29 by an early return — that, not
arithmetic, is what guarantees a run with no purchases costs bit-identically
(reconstructing the plan's own split from `hub_buy_qty` /
`structure_buy_qty` would understate an unsourced row, whose
`price_snapshot` averages in the unfilled units at the marginal price while
the per-venue quantities exclude them). One line anywhere on the run arms
the pass for every row; a row with no lines, and a covered raw whose
cluster nothing moved, keep their exact plan floats.

**A fourth venue and a third freight leg (revision 4, user ruling
2026-09-28).** A line bought elsewhere (venue `other`, feature 20) is its
own bucket in `blend_purchases` (keyword `other_rate`; `PurchaseBlend`
gains `other_fraction` / `other_fill_price`, and its `venue` may read
`other`) and in `bought_cell` (`other_qty`; hub + structure + delivered +
other = `post_plan_qty`). It hauls at `index_run.freight_in_default_isk_per_m3`
(`_run_freight_rates` key `other`, the live setting on older runs) —
in `_purchase_math`'s `venue_rate` too, so a PLAN-CHOSEN ore bought
elsewhere and a pre-plan stock fill land at the default rate. A
purchase-priced `CostLine` states its `other_fraction` explicitly (0.0
when nothing was bought elsewhere; None on a plan-priced line), and
`_freight_in_lines` adds a third leg, **"Inbound freight (other
locations)"** (`costing.OTHER_FREIGHT_LINE_NAME`), not emitted while the
rate or the volume is 0. With nothing bought elsewhere every added term is
exactly 0, so a run with no such line costs bit-identically.
**Raws refined from an unplanned ore** reach costing as ordinary
`delivered` lines (landed, no freight), so the blend, the displacement
order and the stock slice take them unchanged. Since v1.29 revision 6
there is no exception: `costing._pre_plan` (shared by `bought_cell` and
`_prefill_split`) is a pure date test — a line is pre-plan when its date
parses and falls at or before the cut — because hangar compressed ore
is stock at its yields (Phase 1), so an ore bought before the plan WAS
netted. Revision 4 had made a `via_type_id` line post-plan whatever its
date, when the plan still ignored hangar compressed stock.

**The purchase basis is what the cycle consumes (revision 3, user ruling
2026-09-28).** Purchases belong to a buying cycle, not to the plan's buy
list, so a row's blend is sized to `costing.purchase_basis(row) =
max(cycle_need_qty or merged_min_qty, recommended_buy_qty +
compressed_covered_qty)` (NULLs read as 0; `_run_snapshot` reads both need
columns tolerantly): `min(bought, basis)` units at the lines' pro-rata
average across lines and venues (not FIFO), the rest of the basis — the
stock the cycle draws besides what the plan bought — at `price_snapshot`
with the plan's own venue split. Units bought beyond the basis are stock
for the next plan (R3) and cost this run nothing. Since revision 6 (R1:
the open run is re-planned after every ESI pull) `recommended_buy_qty` is
what is STILL to buy and drops to 0 once the purchases land, so the
second term only holds until the next re-plan (and on an executed or
legacy run); after an update has re-planned, the basis is the
consumption alone and the purchase margin's units read as next cycle's
stock (review 2026-09-28). Revision 2's skip of a
row the plan does not buy (`recommended_buy_qty <= 0`) is gone — a
re-planned run can carry lines on a row it no longer buys, and those units
are consumed and priced like any other; only an empty basis (nothing
consumed, nothing bought) keeps its plan price. A compressed ore has no
pipeline attribution (`merged_min_qty` 0), so its basis is its own buy and
its lines reach a hull only through the re-blend. On rows that carry no
need column the basis is revision 2's direct + covered exactly. **Known
limit, documented not fixed:** a purchase of an item the plan BUILDS is
recorded and repriced, but `hull_cost`'s install branch wins, so realized
costing still expands the build and the purchase moves no hull; an
alchemy-route row and a buildable partly or wholly flipped to buy (costed
as BUILT — `blueprint_id` is set whatever the build-vs-buy verdict) are
the same shape. A stage whose lagged row carries NO install fee (run 1
bought its fuel blocks on rows with no blueprint) takes the fee of the
nearest later run that has one, up to the run being costed
(`_fee_filled`, both walks; user ruling 2026-12-20): at 0 it badged
every hull drawing that stock "unpriced" for good. Pricing bought stock
at what was paid instead was explored the same day and dropped — the
plan's own fields are re-planned away once the purchases land, and
ESI's purchases cannot be assigned to the cycle they fed (the
restatement of two runs swung from +3B to −35B on that one choice).

**Buying a compressed-covered raw direct displaces the ore (2026-09-24,
revision 3 order 2026-09-28).** A covered raw's row is its whole demand,
so its lines can be for more units than the plan buys direct, and the
extra units mean "I bought these myself instead of reprocessing them". So,
per raw r: `f_r = clamp((bought_r − direct_r) / covered_r, 0, 1)` — bought
units displace the DIRECT remainder first, then the covered ones. Each
ore's share for r is scaled by `(1 − f_r)` and then **re-normalised over
the raws that stayed on its route**, back to the total the shares carried
before: the ore is still bought whole, so its cost falls on whoever is
left. Only when every covered raw of an ore reaches `f = 1` does the ore
contribute nothing to anybody — a ruling about the buy list (nobody
reprocesses it any more), not an arithmetic identity, and it is why ISK is
deliberately NOT conserved across an ore's raws: a sibling raw leaving the
route makes the raws that stayed dearer. r's realized landed cost over its
demand is then the direct part (its lines' landed average over
`min(bought, direct)` units plus the unbought direct remainder at the
plan's price, the over-buy pro-rata cap included — this blend stays sized
to the DIRECT buy) + the spill part (`f_r × covered_r` at those same
lines' landed price) + Σ over its ores of `share' × the ore's realized
landed cost` + the residual carry-through, which is what keeps a pre-v1.29
row moving by exactly what the purchase changed instead of snapping to a
reconstruction. Since revision 3 a covered raw may also carry a **stock
slice** — `basis − direct − covered`, units the cycle consumes from stock —
priced at the plan's `effective_unit_cost` (LANDED: `hull_cost` adds no
freight to an effective line, so `price_snapshot` there would drop the
slice's freight) and displaced LAST: only units bought beyond the whole
demand reach it, at the lines' landed average, capped at the basis.
**Pre-plan lines fill the slice first (review 2026-09-28).** A buying
window can open before its run was planned — the newest plan's opens at
the last execution (or its `opened_at`), and since v1.29 revision 6 every
re-plan in place moves `planned_start` to the fetched_at of the snapshot
it read — the ESI update that re-planned it, or the stored snapshot a
▶ Plan read — so after an update nearly every line of the cycle is
pre-plan — and the plan buys raws just in time, net of on-hand stock, so
units bought then sit inside the slice. Lines dated at or before the
run's `planned_start` (compared parsed, like the windows) therefore fill
the slice first, oldest first and capped at `stock_qty`, at their own
landed price, and never count toward `f_r`; only the rest (lines after
the plan, a pre-plan surplus past the slice, a hand-entered line with no
date) follow direct → covered → stock. Without it a raw whose pre-plan
units reached `f = 1` left an ore the plan still bought whole, the ore
re-normalised onto its sibling raws, and the slice still charged its own
share at `effective_unit_cost`: the ore counted twice (8,400 ISK of cost
for 6,400 spent in the review's two-raw case). `CoveredRawCost.prefilled_qty`
reports those units (they are in `stock_displaced_qty` too).
Guards: when no raw of an ore has `f > 0` the persisted shares are used
verbatim with no division at all (so float sums an ulp short of 1.0, and
the degenerate pick whose shares are all 0.0, are never rescaled), and
`compressed_covered_qty` of 0 means `f = 0`. With nothing bought, `f = 0`
everywhere and an untouched raw's realized figure IS its plan figure — the
same float, not a reconstruction of it.
`costing.covered_raw_costs(rows, purchases, ref, rates, settings, planned_start)` exports
this as `{type_id: CoveredRawCost}` — plan and realized landed over the
demand, the displaced fraction, the stock slice (`basis`, `stock_qty`,
`stock_displaced_qty`, plan and realized slice ISK), whether anything
feeding the row moved, and `unit_cost` = realized total / basis. It takes
the whole run, not one row: the re-normalisation needs every raw an ore
covers. The Buy tab does NOT read it: its Purchased / Ladder / Δ cells are
per-unit figures of the lines themselves (`costing.bought_cell`,
`ladder_landed_unit`; feature 20), which is why its Δ is not the Profit
tab's change.

### Phase 7.6 — Install check (v1.27.1, 2026-09-09)

After the sourcing pass (every buy is final) and before the invention
vintage, `_install_check` asks the question the earlier phases never did:
can the jobs the plan just sized actually be installed from what is
there? Every row holding runs is a consumer; each of its inputs is
**available** at

```
available = on_hand + in_progress + recommended_buy_qty − unfilled_qty
            + compressed_covered_qty
```

— the Buy list is bought before the installs, less the units no stored
sell order held (`unfilled_qty`, the *N unsourced* badge: no market can
supply them, so they are not there to install with — review 2026-09-09;
a truncated Jita book folds them into the hub share and zeroes the
figure); this cycle's own build
output is NOT available (a stage's jobs feed NEXT cycle's consumers —
the one-cycle lag is the pipeline) and neither is the alchemy route's
composite (a reprocess stands between the job and the units). The
planned draw of every consumer, at the game's per-job rounding, comes
from `_draw_calculator` — the walk `_planned_consumption` now sums, so
the two figures can never disagree — and an input whose total planned
draw exceeds its availability is **short** (`install_draw_qty`,
`install_short_qty` on its row). Then the installs are rationed:

1. **Finals first, by return on cost.** `final_return` = (net proceeds
   per unit after sell-side fees − the vertically-integrated chain cost)
   ÷ chain cost — the Profit views' margin as a rate — from the final's
   SELL reference (`Snapshot.sell_quotes`: the run route passes
   `ledger.final_quote`'s price per active final — the hub quote for a
   sub-capital, the capital structure's sell quote for a capital-class
   hull, which Jita never quotes; a final absent there falls back to its
   own `price_snapshot`) and `unit_chain_cost`, which
   `_build_savings_per_unit` now stamps for every contender even when
   the item's own buy price is unknown. Unpriced finals rank last;
   before them, finals whose chain cost is understated by inputs priced
   at 0 (`savings_unpriced_inputs` > 0, the row's *N unpriced* badge —
   their return reads high; review 2026-09-09) rank after every fully
   priced final, whatever their figure; ties
   by depth then name. In that order each final takes the most runs its
   REMAINING inputs feed (a binary search — a job's draw is monotonic in
   its runs at a fixed per-job split) and subtracts its draw.
   `install_priority` records the rank and `install_return` the figure,
   so the page restates exactly what the order was built on.
2. **Intermediates in proportion** (alchemy SAVINGS installs included; an
   alchemy row's for-sale runs wait for step 3 — ruling (g), 2026-10-31).
   Progressive filling: one fraction of planned runs rises for every
   still-active consumer together until some input runs out
   (`room / active draw` is smallest); that input's consumers freeze at
   that fraction and the rest carry on — max-min fair, so the consumers
   of a scarce input all install the same share of their plan, a
   consumer bound tighter by another input leaves its unused share to
   its siblings, and no consumer is cut for an input it never uses. The
   fractions floor to whole runs, the exact per-job draw is re-summed
   and one run trimmed from the largest drawer wherever an input still
   overshoots, then runs are handed back (most-cut consumer first) while
   they still fit, so the figure is maximal as well as safe.
3. **For-sale alchemy runs last** (ruling (g), 2026-10-31): the same
   progressive filling over the for-sale runs alone, against what the
   chain's consumers left — they are optional, so a short input cuts
   them before any chain job. A row's chain part and for-sale part add up
   on the row (`install_per_job` stays the formula's runs per job), and
   `alchemy_sale_split` reads any cut as the for-sale share first. The
   pool-overflow trim below cuts for-sale jobs first too, lowest profit
   per slot first.

`install_runs` / `install_jobs` / `install_per_job` — packed the way
Phase 7 sizes that item (user ruling 2026-09-09): an INTERMEDIATE
(everything Phase 7 rounds uniform) as `_uniform_jobs` — the jobs its
plan's runs per job (`ceil(runs_allocated / jobs_allocated)`) needs,
every job the same length, the per-job count rounded UP, so the total
may exceed the runs the fractions granted by up to jobs − 1; the
feasibility tests judge THAT draw, so where the round-up does not fit
the stock the loops settle on the largest uniform count that does
("round up when stock allows"); an exact-quantity ship (final, capital,
freighter, JF) or a SATURATING reaction as `_packed_draw` — full jobs
at the plan's runs per job plus ONE last job with the remainder, the
whole-copy rounding overruled; the full plan draws as Phase 7 split it.
`install_draw_of` recomputes a row's draw from those three figures
(uniform when `install_per_job × install_jobs == install_runs`) — and
`install_limited_by` (the
input that stops the next run — the one most over — or the one that
froze the fraction / forced the trim; NULL when every planned run
installs) land on each consumer. The run page's job tables, section
stats and slot stats show THESE as the jobs to run (`web._jobs_to_run`);
the plan's figures stay in the tooltips and on the Stockpile tab. The pool
is a hard limit on what can START whatever the plan lists (v1.27.1):
Phase 6's backfill hands the slots of unstartable jobs to others, and a
job can become startable after the allocation (a loser's fallback buy
sized in Phase 7 differs a little from the allocation-time estimate),
so where a pool's startable jobs exceed it the check trims — backfilled
jobs first, then the lowest savings per job, finals last, one job at a
time, the item's last (shortest) job first — and stamps
`install_limited_by = −1` (`_LIMITED_BY_SLOTS`, "the slot pool — no
free slot this cycle"); such a row's badge reads `no slot`, its
tooltips name the pool, and the short-on-stock panel does not list it
as held back by an input. The pool the run was planned against — since
v1.29 revision 6 (user ruling 2026-09-28) always the settings' pools, no
running jobs subtracted (`snapshot_from_state`; the multi-cycle overhang
until then) — is persisted on the run (`manufacturing_slots_available`,
`reaction_slots_available`, schema 11) and is the strip's denominator;
a run planned before it was recorded shows the settings' figure (review
2026-09-10). Jobs already installed this cycle drop out through stock
(in-progress output), so after part of the cycle is installed a re-plan
still offers every configured line: "jobs to run now" assumes all lines
free — intended, and the Industry Jobs caption says so. Hangar compressed
ore credited in Phase 1 is available here too (startable once
reprocessed). Advisory:
nothing decided in Phases 4–7.5 changes — the sizing, the slots and the
buys stand, and the raw buys still cover the full planned jobs (the
surplus nets off next cycle). Runs on the
steady-state planner too, but the Slot Planner renders none of it — a
what-if has no stock.

Note what the check exposed on the neutral defaults BEFORE Phase 3.5:
with intermediates stocked at the merged BOM figure while saturating
reactions ran the full window, a reaction's inputs were short every
cycle because its draw exceeded that target. Phase 3.5 now packs the
full-window draw into `cycle_need_qty`, so a line stocked at target
installs every planned job and the composite extra-runs adder (544 runs
on the author's profile) is a pure additional buffer the user may lower
rather than the term that made the arithmetic work.

### Invention pass (v1.22; vintage-only since v1.23)

After the loop converges (and before persistence), `_invention_pass`
persists each invention-enabled pipeline's invention VINTAGE into
`index_run_invention` — the skill-applied probability, invented stats,
per-attempt input prices and fees, and cost_per_run — for lag costing and
the run's profit view. Since v1.23 it adds NOTHING to the plan items:
sizing, purchasing and copy jobs live on the live Invention tab
(`engine.invention_stockpile`, §5), which targets the BPC stockpile from
CURRENT stock rather than any index run. The invention cost per licensed
run still replaces the `bpc_cost_isk` adder on the final inside
`_chain_coster` (same constant per-unit term, so the MILP objective's
shape is unchanged).

### Special orders (schema 16, user rulings 2026-12-17)

`orders.py` schedules (pure math); `engine.py` feeds it and applies the
stages due in the run it plans. With no open order line still owed a hull
none of it runs and the plan is the standard plan, field for field — a
golden file captured from the commit before the feature
(`tests/golden/standard_plans.json`, ten scenarios, persisted rows
included) is replayed by `test_special_orders_regression.py`.

**The run being planned** is N: the open run's number, or the next
number when none is open (`engine.planning_run_number`). A line's hull
job is scheduled in `max(target, N)`.

**What a line is still owed** (`engine.order_started`). A line's hull
job is due in one run, whose plan records the units it owed
(`index_run_item_order`, role `hull`). Once that run is executed, what
started is read as the Profit tab reads Units: the final jobs ESI shows
started inside the run's buying window where the logged pulls cover it,
else the plan's figure. Installs go to the orders first, in priority
order (ruling 3); a line short of its quantity stays owed the rest and
is scheduled in the open run, flagged late. Derived on every read, so a
reopened or discarded run takes its units back.

**Hull jobs started early** (review 2026-12-17,
`engine._order_hull_settlement`). A hull job started in a buying cycle
BEFORE the run that owes it is in no run's own window. It still counts —
in the run that owes the hull, ahead of that run's own installs — when
ESI shows it started (a) after the line was created, (b) inside the
buying window of an executed run the logged pulls cover, and (c) in a
run whose plan held no standard demand for that type (where a pipeline's
chain built or bought it, a job cannot be told from the pipeline's own).
Every take comes off one pool per (run, type), so a job is never handed
out twice. For a line whose hull is due in N the plan adds those units
to the row's installed count (nothing is listed or bought for them
again); a line not yet due gets the warning `early` — set its target to
N to settle them.

**The lines a run plans for** (`engine.order_plan_lines`): every line of
an open order, plus the lines of a delivered order the open run already
carries (above). The price sets cover the same lines.

**Scheduling** (`orders.schedule`, per line in priority order — earlier
target, then older order). The chain is `bom.expand` at the quantity
still owed; each item becomes an `orders.Node` carrying the planner's
own job math (`_job_windower`, `_draw_calculator`: the window, the
per-job rounding, the rounding class). From the hull down, a stage whose
output is consumed in run r starts in run r − lead (lead = 1; more only
where ONE run of the job outlasts the window). Per demand of a buildable
item, in this order:

1. **own** — units an executed run built for the line (`build` rows less
   `own` rows of executed runs). Only the lines being planned own
   anything: a cancelled order's built stock, and what a finished line
   built and never used, are released (review 2026-12-17);
2. **spare** — stock no standard line needs: everything for a type
   outside every standard chain, the excess over target plus what this
   run's standard jobs are set to draw inside one (`_standard_draw` —
   one cycle's draw, or more where the rows above are catching up;
   review 2026-12-18: measured against one cycle alone, a claim held
   for a far-off order made the row rebuild "spare" units at once),
   never a pipeline's finished hulls; claimed and HELD
   until the run it is used in — and claimed only **within the line's
   reach** (user ruling 2026-12-20, question H; `orders.in_reach`): from
   the last plan in which building the item instead would have to
   start, `need_run − lead − the depth of the item's own chain ≤ N` —
   the build-late rule applied to stock. Claimed at any distance, the
   hold (a raised target) made the pipelines re-make the stock from the
   next run on, for an order that needed it many runs later; out of
   reach the demand is planned as a late build, and a far-off order
   leaves the pipelines' plan exactly as it is without it. A type
   outside every standard chain is in reach at any distance — no
   pipeline row re-makes it (`Pools.outside`). A claim is REMEMBERED
   (review 2026-12-17): the hold stops the row rebuilding those units,
   so one run later they no longer show as an excess — each run that
   holds a claim records it (`held`), and the next plan hands it back
   to the line first (`Pools.claimed`), outside the free and spare
   pools; a remembered claim the line's own walk leaves UNUSED — its
   need has moved out of reach (the order was moved later), is covered
   by the line's own built stock, or is gone — LAPSES: the schedule is
   worked out again with it back in the stock every line shares
   (`_order_plan`, `_claims_left`; the what-if rows settle the claims
   the same way). The reach test reads the chain's shape and cannot see
   a build the scheduler pulls a run earlier because the orders' own
   jobs fill a slot pool; so where the rule turns stock away a line is
   walked once more without it and keeps the rule's plan unless the
   other is better for it — inputs nothing can buy, forced ISK, working
   stock taken, the units the date forces, slot warnings, in that order
   (`orders._plan_line`, `_burden`): judged against the stock and the
   slots that line meets, the rule never costs it more than taking the
   stock would — by that order, in which the units the date forces come
   before the slot warnings, so the walk kept can leave more over-filled
   slot pools than the other. Across lines nothing is promised — see
   §11 (30);
3. the rest is **built as late as possible** — less the units the
   market beats building (ruling 2, the v1.26 fill-aware rule: as many
   as the order books hold at or below the chain cost — `Pools.cheap`,
   taken to be there again for every run and shared by the lines in
   priority order; a type with no book on record is judged on its
   quote, for any quantity), which are **bought** in the run they are
   needed (review 2026-12-18: judged at the best quote, a whole demand
   was "bought" from a book holding a fraction of it at that price);
4. where the start would fall before N (the date forces it): **working
   stock** first (the order wins it), then **bought** (`forced` on the
   stage). ONLY there: a stage that can still start in N or later is
   built, whatever buying it would cost (user ruling 2026-12-18) — so a
   date-forced purchase is always an input of a job that can no longer
   wait, dated in N (a later run only where one run of an item outlasts
   the window). Until that ruling the cut sat where the purchases cost
   least over building, which could buy a finished item in a later run
   in place of its missing inputs now.

**The build-ahead list** (`engine._order_prebuild`, user rulings
2026-12-18). The date-forced purchases of ALL lines, summed by index and
item, are what has to be on hand that the index runs cannot make. Under
them the engine walks the chain once for all of them: each item's level
is its longest distance from a short item, so in level order an item has
its whole demand — the short quantity, plus what the jobs above it draw
(`_draw_calculator`, the blueprint's own ME) — before its jobs are
sized: exact runs for the units wanted (never a reaction's full window),
in the jobs the planning window packs them into (`_job_windower`). An
input the market beats (`landed buy ≤ chain cost`) or the plan never
builds is not walked — it is bought, with the raws. `step` and
`ready_hours` run bottom up: a job starts when the last of its built
inputs is done. Stock is not counted below the short items, and nothing
here changes a plan: it is what the user would have to build, or buy,
outside the index runs. The cost to buy is the order books walked for
the quantity (`fill_cost`), starting behind the units of the type
bought ahead of it in that run; of the run being planned, what was
bought and has landed is off the list (the market's units first, the
date-forced ones last, the lines in priority order).

A hull is exact (never whole copies); an intermediate rounds as the
planner rounds it; a saturating reaction is asked for the runs the LINE
needs — the plan's row runs its slots' full windows as it always does,
and that surplus is standard work, sized once for everything that needs
the item (review 2026-12-18: sized at a full window per line, two lines
sharing a reaction each took — and on a tight date force-bought — the
inputs of windows no job would run). A reaction ONLY an order needs
runs no full window at all (`_saturating_reaction`) and its slots are
counted line by line, like a manufacturing stage's; lines whose runs
share a window of a reaction the PIPELINES also run share its slot
(`_LinePlanner._slots`, `Pools.merged_runs` — second check 2026-12-19).

**The stock a schedule is worked out against** (`_order_plan.stock_of`,
second and third check 2026-12-19) is the hangar AS THE CYCLE FOUND IT —
what is on hand and in flight,

* plus what THIS CYCLE'S JOBS DREW: every job still IN FLIGHT that
  started since the cycle began (`_jobs_this_cycle(…, in_flight=True)`
  — the pipelines' as much as the orders'), each at its own
  once-per-job rounding. Those units were in the hangar when the
  sitting began. A job ESI shows DELIVERED is history — its output is
  in the hangar and what it drew is gone (an item built ahead in the
  cycle is stock once delivered; its entry in
  `esi_snapshot.job_starts` carries a third element, 1). The cycle
  begins when the run was FIRST PLANNED (`_order_cycle_cut`: the
  earlier of the run row's `opened_at` and the opening kept for the
  run's number in `run_opening`, §6 — never before the last Mark
  executed), and while no plan of the run has been made no job is
  "this cycle's". Not at the last Mark executed, which the wave counts
  from: a run marked executed BEFORE its jobs went in has its sitting
  after it; those jobs were running when the next run was first
  planned, and set aside as "this cycle's" the stages the executed run
  built for the lines came off the stock twice. And not at the run
  row's own `opened_at` alone: a Discard deletes the row, and a run
  planned again after its sitting was "first planned" after every job
  of it — the number's first plan is kept apart for that. The hull
  jobs of due lines are counted as the
  schedule packs them (`_order_started`: installs count to the orders
  first, the earliest line's first; `orders.Line.started`): the line is
  scheduled WHOLE, in the jobs it really is — the ones in build and the
  rest, each with its own rounding — and the part inside the jobs is
  marked on the stages (`Stage.started_qty`: raw materials, own stock,
  spare and working stock first, bought units last). The credit comes
  out of the wave's count (delivered hulls included), so it is taken
  first from the hull jobs the list above leaves out, and only what is
  left of it stands for a job in that list;
* less what those jobs (the ones still in flight) MAKE: it is delivered
  at the next sitting, so it is no stock of the run being planned — a stage the schedule builds in
  this run for a later one IS that output. The units an alchemy formula
  started this cycle is credited as (its reprocess outputs, counted as
  in progress) are this cycle's output too — less what the OPEN run's
  for-sale hold hides of formulas still in flight, which is off the row
  already (`_cycle_credit`, `holds.Bite.open_in_flight`; a PILE's hide
  — an older hold's, or the open run's own once its formula is
  delivered — is no formula of this cycle, wherever `_apply_targets`
  took it from). What the formula's jobs drew
  is added back like any other job's: the formula's row is added after
  the pass the orders are scheduled against, so the draw is worked out
  from the route's own blueprint;
* EXCEPT what a job is bringing of an item the date forces and that is
  still to be had — the build-ahead list's units: before the sitting,
  an outside job building the item ahead. Those units count against
  the list (below), so what they DREW is gone like a delivered job's
  and is not added back (`_order_plan.drew`). Second check 2026-12-20:
  added back, an outside job's inputs read as still in the hangar while
  its output already counted; where they are list items themselves
  (Genetic Safeguard Filter is built from three of them) they dropped
  off the list, their rows set out to build the orders' share in-cycle,
  and the Buy list stood 30B higher until the job was delivered. Which
  units those are is the schedule's own answer, so it is worked out
  again without their draw until the answer stands still — it can
  only grow, and no type counts for more than is in flight of it (one
  working on every plan with nothing built ahead in flight, two for one
  outside job, three for an item and its input together; a backstop of
  `_AHEAD_PASSES` = 12 logs a warning). A job only partly ahead (it makes more than
  the list asks for) keeps the rest of its draw: the whole job's, less
  what a job of the ahead runs alone would have drawn;
* less the purchases that have LANDED: what the run's purchase record
  holds of the type bought since the run first carried an order
  (`store.run_purchased_units`, `index_run.orders_since`), as far as the
  stock itself has grown since — past the highest it stood at any plan
  of the run (`index_run.orders_stock`), so units that leave and come
  back are no purchase arriving. A unit inside a hull job in build that
  the run's record has the line BUY counts as bought whether or not
  ESI's wallet shows the purchase, and that figure is kept on the run
  while the jobs are in build.

The pass the orders are scheduled against is the pipelines' plan as the
cycle found the hangar too — nothing of this cycle installed — and the
draw it expects of each stage (`_standard_draw`: what is spare is what
the hangar holds beyond target and that draw) is measured against the
same stock. So the schedule — each line's record, and its cost — is the
same before the purchases land, after them, and after the sitting; the
plan's ROWS work out from the hangar as it stands what is still to buy
and to install (a stage installed is in flight, and the row plans none
of it again). Derived from the hangar as it stands instead, a line's
"bought" turned into "taken from stock" the moment the purchase landed
— its cost fell by the whole premium of a date-forced purchase (116B of
981B on the user's three orders after buying the Buy list) — spare stock
appeared out of the purchases, and after the sitting the stages just
installed were scheduled, and their inputs bought, a second time: their
output read as stock an earlier need could take, the inputs they drew as
missing (the Buy list of the user's three orders went from 4.3B to
54.7B, 509 shares moved, and the build-ahead list came back for the
index just installed).
Where the orders alone fill a pool in a run, a later line's stage goes a
run earlier and its output is held the extra run. The **earliest
feasible index** is the smallest target whose schedule buys nothing the
date forces (probed against the same pools — one LINE at a time, at
its turn: an order moved there can still force purchases, on its own
lines or on another order's. What an index would force for the ORDER is
`engine._order_target_options`: `orders.premiums` over the whole
schedule with that order's lines at each index from the run being
planned to one past its longest chain — user ruling 2026-12-20). An
order never claims finished hulls for its own: its hulls are always
built. As an INPUT of another hull a pipeline's finished hull is working
stock like any other (the line is warned `hulls`); the hulls executed
runs started for the lines of orders still OPEN, and those credited to
due lines this cycle, are the orders' ships — off `free` and `spare`
(`_OrderContext.ships`) and off what the run's jobs may draw
(`PlanItem.order_ships_qty`, `_job_stock`; user ruling 2026-12-20). So
are the hulls started early for a line NOT YET DUE (the run cannot
settle them, the line says so). And they are no chain stock of the row
that holds them: a stage's deficit and its low-stock test are sized
without them (`_chain_stock`), a dual-role final's free stock likewise
(`_final_wave`) — check of 2026-12-20: kept from every job but still
counted as the row's stock, a pipeline whose chain draws that hull
neither used them nor re-made what they stood in for. With no line
owed a hull any more there is no order context, and the orders still
OPEN keep their ships on the rows all the same (`_idle_order_ships`,
stamped before Phase 4 — second check 2026-12-20: the reservation
ended with the last hull job, and a pipeline built from that hull
planned to draw the order's finished ones until they were handed
over). A stage the PIPELINES also make is packed in the schedule as
their row installs it — the row's Runs / BPC on the schedule's probe
(second check: an Archon stage sized at the time window alone was 3
jobs of 6 where the row installs 18 of 1; with the game's once-per-job
rounding the run built 195 Capital Drone Bays for 198, and an order's
own hull started a run late for want of them). That reaches a stage
on a PIPELINE's row only: where no pipeline builds the type, the stage
is packed by the window (§11 limit (44)).
What an executed run built of a hull type as a line's STAGE is off the
pool its hull jobs are credited from (`_order_hull_settlement`): with
no pipeline building the type those units were handed to a later line
of that hull as its early hull jobs — its "ships" — and the line the
stage was built for could not start (same check).

**In the plan** (`plan_index_run`): `_order_context` reads the lines the
run plans for before anything expands; the order hulls due in N join the finals
for every "is this a final?" that decides a purchase (`_final_types` —
never bought, never rounded up, the order's runs first in the install
check) while the
stockpile arithmetic keeps the pipelines' finals alone. The production
blacklist is ignored for such a hull by the ORDER's own expansion and by
its own chain cost only: the pipelines' expansion still buys a type the
blacklist names, with nothing under it in their chains (the row is made
buildable for the order's units by `_apply_order_plan` —
`order_std_bought`, below).
After the standard Phase 4 (its targets tell spare stock from working
stock) `_order_plan` schedules and `_apply_order_plan` stamps the rows,
adding the whole chain of every line with a stage in N or units held
through it (so every stage has a price and a fee on record in each run
the line is live in); Phase 4 then runs again with:

- `order_hold_qty` — **a reservation is a raised target**: ESI cannot
  tell units apart, so the units the orders need on hand after N's
  installs (built for a line and not yet used, its own stock, its spare
  claim) sit on top of the row's target and the deficit follows — on a
  pipeline's FINAL too, where the hold joins the component share
  (`wave left + max(0, component share + hold − free stock)`; a final's
  deficit never read its target). Working stock is never held ahead;
- `order_qty` — the order's part of a hull row's wave: exact, on top of
  the pipelines' request, sized in exact runs beside the pipelines'
  whole copies (`_size_jobs`); installs credit it first (`_order_wave`).
  On a row that is no pipeline's final the installed part comes off the
  stock only as far as the stock goes — hulls installed, delivered and
  handed over are in neither figure, and must not read as a deficit;
- `order_runs` — the runs the orders need started on the row in N: in a
  contended pool their jobs take slots before finals, unpriced
  contenders and the MILP, and the install check serves those RUNS in
  its first pass, ahead of the pipelines' finals — the row's standard
  runs with the pipelines' own, a final's by its return and an
  intermediate's in proportion (`_ration`, review 2026-12-18: served
  whole, a shared row's pipeline runs took the stock bought for another
  order line). On a row carrying an order's hull jobs, a job holds the
  runs its line packed into it (`_runs_in_jobs`), whatever the row's
  window;
- `order_drawn` / `order_buy_qty` — a buildable an order's job draws in
  N, and of that draw the units the schedule says are BOUGHT for the
  order (a tight date forces the item and the stock does not cover it
  — `order_forced_qty` — or the market beats building it —
  `order_market_qty`). The date-forced part is the build-ahead list's
  and is NOT bought by the plan (user ruling 2026-12-20): it is
  `order_ready_qty` (`_order_ready`), counted on wherever the plan asks
  what will be there — the slots (`_allocation_availability`), the
  feedback loop, the install check (`_final_availability`), the
  low-stock test — and priced in the row's fill, with its own part of
  the venue split kept apart (Phase 7.5): the plan, the order's cost
  and the thin-book flags are what they were with the units on the Buy
  list (taken off and nothing else, a row only the list brings kept its
  best quote and the orders' cost read 32.5B low; netted out of the
  plan, the order's jobs could not start). Also of a pipeline's final
  and of a type with no market, which nothing can buy — a final's own
  deficit nets them as a stage's does (check of 2026-12-20: counted on
  and built again by its row). ALL of the list's units are counted on,
  the part the order books do not hold included: the list is to be
  bought or BUILT ahead. What jobs started THIS CYCLE are bringing of
  the type — out of the stock the schedule is worked out against, in
  the row's stock (`order_in_flight_qty`; the due lines' own hull jobs
  apart: they are ships) — counts against the date-forced units, like a
  purchase that has landed: before the sitting that is an outside job
  building the item ahead, and it is off the build-ahead list too
  (`_order_prebuild`'s `in_build`, named on the page). Counted as stock
  on the row AND as list units still to come, the row built less, the
  install check read jobs installable the hangar could not feed, and
  the Buy list jumped the day the job was delivered. Phase 7 buys the
  market's part, just in time — less what has been bought
  of the type and has landed: ANY purchase of it since the run first
  carried an order counts to the orders first, as the install check
  serves them first (`order_buy_total_qty` − `order_landed_qty`: second
  check 2026-12-19 — counted against the stock alone, a landed purchase
  was bought again as the pipelines' gap)
  and never more than this cycle's draw exceeds the stock by
  (`_order_bought`) — ON TOP of what the row
  buys toward its own target, whose build-or-buy split walks the rungs
  behind the order's cheap units (review 2026-12-18: netted against the
  row's own purchase, the row ended the cycle below target by it). What the order takes from the
  stock leaves the standard jobs that much short, and **nothing is
  bought for them** (user ruling 2026-12-17, "treat it like spinning
  up"; the first build bought that gap too): the install check hands
  the stock to the order's jobs first and rations the rest, and the row
  re-makes what was taken by the plain rule (`target + draw − bought −
  stock`), so the line catches up over the following runs. The schedule
  flags such a line `stock` ("takes pipeline stock");
- `order_std_bought` — a type the production blacklist has the pipelines
  BUY, in the run an order's hull keeps its row buildable: the order's
  units are built and what the standard jobs draw is bought just in
  time, by the raw-input rule (draw × (1 + margin) − stock), as on every
  other run. Without the flag the row built the pipelines' units too —
  this cycle, so the jobs drawing them had none to install from.

The composite extra-runs adder skips a composite only an order makes;
`plan_steady_state` plans with `special_orders=False`. A persisted plan
writes the run's order shares, the forward ledger and the lines'
summaries in its own transaction (`_persist_order_plan`).

**Cost** (`costing.order_line_cost`): each stage is priced in the run it
happens in — `raw` / `buy` at what the run paid (its purchase lines
where recorded, else the plan's price), `hull` / `build` at the install
fee per unit its plan stamped, `stock` / `spare` at their lag vintage
(the item's fee from the run before the draw, its inputs from the run
before that, and so on), `own` at nothing (costed when built), `held` at
nothing (a claim's record — the stock is costed in the run that uses
it). A purchase is blended against the row's purchase basis, which
counts what the orders buy on the row (`order_buy_qty`: their `raw` and
`buy` shares) beside the cycle need — a row only an order needs has no
cycle need, and its purchases were skipped once ▶ Update stock saw them
land (review 2026-12-17). A stage a run's plan carries is an ACTUAL
once the run is executed and PLANNED while it is open. A stage no plan
carries yet — a run still ahead, the open run before it has taken the
line in, a run executed without it — is an ESTIMATE: its purchases at
today's order books, walked for what a plan of that run will buy of the
type — the open orders' units on top of the row's own: the open run's
planned purchase, or one cycle of the pipelines' need of a raw input in
a run not planned yet (`order_estimate_totals`; `thin` = the units the
books do not hold, priced at the last order walked — raised for a stage
the open run carries too, where its row was left with unsourced units),
its fees at today's (review 2026-12-18, second check 2026-12-19). On a
row the pipelines BUILD the orders' purchases are blended over the
orders' units alone (`purchase_basis`) — over the pipelines' cycle need
as well, a date-forced purchase read cheaper once it had landed. The blueprint: the expected invention cost
per licensed run (at `invention_vintage` once the hull's run is
planned), or a bought copy's cost ÷ its runs; an owned original carries
none. `costing.hull_cost` nets a row's `order_qty` out of the
pipeline's installed, planned and ESI counts, order first — as far as
the order's lines still exist (a line that is deleted leaves the
row's figure, and its hulls are the pipeline's again — whenever it is
deleted, also once the run is executed and the order delivered; the
delete questions say so) — and
with it what the row BUILT of the pipeline's final as an order line's
STAGE (a hull that is another hull's input: the row's `build` shares),
which is no hull the pipeline sells (seventh check 2026-12-20: on the
user's run 5 the 18 Archons built for an order's Salvations were
counted as the Archon pipeline's Units — a pipeline that had started
none of its own). Built, not dated: the schedule dates a stage on a
pipeline's final whether or not stock covers it, and the row nets it
against its free stock — unsold hulls of an earlier wave, a closed
order's hulls — and builds only the rest. The units netted are
`store.stage_built`, read from the figures the row was saved at —
`installed_qty + deficit_qty − wave_qty` (what went in and what is
still to build, less the pipelines' wave and the orders' hull units;
it stands as the jobs go in), capped at the share — so a stage the
hangar covered takes nothing off, and a row short of slots or a
sitting left short still counts the stage first (independent check of
ruling I's build, 2026-12-20: the share taken whole, twelve unsold
Archons in the hangar took the pipeline's own six off its Units — six
hulls and 3.2B missing from run 5). Whatever else went in past the
wave is the stage's too, up to the share (jobs the user added; the
rest of a whole blueprint copy once a press after the sitting has
re-rounded the wave — §11 Special orders (9)). Mark executed RECORDS
the figure with the run's row (`run_stage_built`, §6): the shares it is
worked out from go with the line when an order or a line is deleted,
and read back from them alone the Salvation line removed after its
jobs had drawn the 18 Archons put those 18 back on the Archon pipeline
(943 hulls / 46.5B on run 5, where 925 / 36.9B is right).
`engine._order_hull_settlement` and the Special Orders hint take the
same figure off the jobs they read (`store.order_stage_built`; a due
hull line's own jobs were otherwise credited to a stage nobody built —
and after such a delete, to a later line as hulls started early). The
HULL lines of a CANCELLED order are left out of the
netting (user ruling 2026-12-20, question I, "books only"): the hulls
a run started for it are the pipeline's on the Profit tab and the
Index Runs list — they stand in the hangar and are sold as its output
— while `engine.order_started` goes on crediting them to the line, so
no plan moves (an order that is not open reserves nothing: ruling E
had released them to the plan already). Delivered keeps them on the
order; reopened, the order nets them again. What a run built as a
cancelled order's STAGE stays netted: it may already be inside the
order's own hull jobs (the same check — released with the hulls, 28
consumed Archons and Thanatos and 14.4B of profit appeared on the
user's run 5 at the cancel). So does a DELETED order's, once its run
is executed — by the run's record; an order deleted while the open
run still lists it leaves no record, and what that run then builds of
its stage is the pipeline's, as its hulls are.

**The Invention tab** (`engine.invention_stockpile`): an invented open
line's copies — the runs still to START ÷ runs per copy, rounded up, no
buffer; a hull job ESI shows started (this cycle's, order first, and the
early ones) has used its copy —
join the target of the pipeline section that invents the hull the SAME
way (source and decryptor), else a section of the line's own at the
line's choice (review 2026-12-18); `orders` lists the demand lines and flags one
too close (the hull is due in N and the copies on hand do not cover it —
lab time and lab slots are not modelled).

### Phase 8 — Cost lot bookkeeping

> **Dormant since v1.5.** Lag-based costing (§10, v1.5 row) is the
> realized-cost model; these primitives exist (and are exercised by tests)
> but nothing wires ESI or the web app to them. `job_link` was never
> implemented at all.

- Purchases → new `cost_lot` at snapshot price, source `purchased`.
- Jobs observed in ESI → recorded in `job_link`, input lots FIFO-reserved
  (never wired).
- Completed jobs → new `cost_lot` with `unit_cost` blended from consumed input
  lots plus job installation cost, source `manufactured`.
- Finished output → `finished_batch`, with `total_cost_basis` walked back
  through the lot graph to the original purchase runs.

- Alchemy reprocess (v1.4) → `reprocess_unrefined`: unrefined lots consumed
  FIFO become a composite lot plus recovered-input lots. Recovered outputs
  enter at their market credit price; the composite lot carries the residual,
  so total cost is conserved through the genealogy. Quantities are the REAL
  reprocess results, not the planning estimate.

**Per-pipeline profit attribution** (in the live lag model) comes from
`index_run_item_pipeline` shares and per-pipeline depths; the dormant lot
graph would have resolved it by construction had it been wired.

---

## 8. ESI Integration

OAuth2 with PKCE against EVE SSO as a **public client**. Magoo ships one
registered application's client ID (`config.ESI_CLIENT_ID`) and sends no
client secret at all — CCP documents the client ID as public and PKCE as the
flow that lets a native app ship without a secret. Users register nothing;
`MAGOO_ESI_CLIENT_ID` overrides the shipped ID for development.

The redirect URI is the fixed `config.CALLBACK_URL`
(`http://localhost:8765/sso/callback`), which must match the registration
byte for byte — which is why the port cannot float (v1.21).

Login runs in the user's **own browser**, never in the app window: RFC 8252
forbids embedded user-agents for authorization, and the visible address bar
is what lets a player confirm they are on `login.eveonline.com`. Because the
window and the browser are separate cookie jars, the PKCE verifier lives in
`web.LoginBroker` server-side rather than the Flask session, and the window
learns the outcome by polling `/sso/status`.

### Scopes

| Scope | Used for |
|---|---|
| `esi-assets.read_assets.v1` | Personal hangars -> stock when the character's count_assets toggle is on (per-character opt-in, default off — 2026-08-25) |
| `esi-industry.read_character_jobs.v1` | Personal jobs → in-progress stock, the active-job count and (v1.29) each manufacturing / reaction job's start, completed jobs of the last 90 days included (`include_completed`) — this cycle's installed wave; no new scope |
| `esi-assets.read_corporation_assets.v1` | Corp assets → stock on hand (the only stock source) |
| `esi-industry.read_corporation_jobs.v1` | Corp jobs → in-progress stock, the active-job count and (v1.29) each manufacturing / reaction job's start, completed jobs of the last 90 days included (`include_completed`) — this cycle's installed wave; no new scope |
| `esi-wallet.read_character_wallet.v1` | Character ISK (buying-power check); v1.27.0 Ledger wallet transactions; v1.29 Buy tab: the character's wallet BUY transactions |
| `esi-wallet.read_corporation_wallets.v1` | Corp ISK (buying-power check); v1.27.0 Ledger wallet transactions; v1.29 Buy tab: the corporation's wallet BUY transactions |
| `esi-universe.read_structures.v1` | Structure → solar-system resolution |
| `esi-markets.structure_markets.v1` | v1.6 capital sell quotes from the structure market |
| `esi-markets.read_character_orders.v1` | v1.27.0 Ledger: the character's own sell orders (open + 90-day history) |
| `esi-markets.read_corporation_orders.v1` | v1.27.0 Ledger: corporation sell orders (Accountant or Trader) |
| `esi-contracts.read_character_contracts.v1` | v1.27.0 Ledger: contracts the character issued, with items; v1.29 Buy tab: item exchanges the character (or its corporation on its behalf) ACCEPTED, with items — the same listing |
| `esi-contracts.read_corporation_contracts.v1` | v1.27.0 Ledger: contracts issued for the corporation, with items (no role documented — verify); v1.29 Buy tab: item exchanges the corporation accepted |

The Net Worth capture (feature 21, schema 15) needs **no new scope**:
it reads the same assets, jobs, wallet, orders (now the buy side's
`escrow` too) and contracts (couriers included) feeds. Its Jita prices
come from the public region order book — one paged
`/markets/10000002/orders/?order_type=sell` pull per capture, a few
hundred requests at 2 tokens each against the market group's 12,000 per
15 minutes.

The two wallet scopes also cover the Ledger's wallet transactions
(character; corporation per division with Accountant or Junior
Accountant), and since v1.29 the Buy tab's wallet buys from the same
pages — the buy side needs no scope of its own (feature 20). The four v1.27.0 scopes must be enabled on the app
registration at developers.eveonline.com BEFORE any character re-logs —
SSO answers `invalid_scope` otherwise — and every existing token needs
that re-login: `_store_tokens` records the JWT's `scp` claim on every
login and refresh, a refresh never widens it, and the ESI tab badges each
character still lacking any requested scope (*re-login needed*,
`esi.missing_scopes`). Rate-limit groups the Ledger respects per refresh:
char-wallet 150, corp-wallet 300, char-contract 600, corp-contract 600
tokens per 15 minutes, 40 % of each per pull (`LEDGER_RATE_BUDGET_FRACTION`),
counted app-wide — whether the group is per token or per application is
unverified.

Tokens are stored in the local SQLite database. Refresh handled
transparently. ETag/Expires response caching is NOT yet implemented — a
confirmed open item (2026-08-20).

---

## 9. Build Status

| Component | State |
|---|---|
> **2026-08-15 — rebuild from spec.** The sandbox-built code was not carried
> over; Magoo is being rebuilt on the user's Windows machine from this spec.
> Status below reflects the rebuild. Unlike the sandbox, this environment has
> full internet: the SDE importer runs against the real CCP export, so the
> development fixture is no longer needed, and ESI is testable locally.

| Component | State |
|---|---|
| Environment | Done — Python 3.13.15, venv with Flask/SciPy/httpx/PyJWT |
| Scaffold, `config.py` constants | Done |
| SDE auto-pull and import | **Done — verified against live CCP data, build 3466501** |
| Reference data read layer | Done (`refdata.py`, cached, real SDE) |
| ME/TE/facility/rig math | Done — Hulk worked example passes; per-class build-settings model |
| Multi-stage BOM expansion | Done — **reproduces prior anchor exactly: Hulk → 78 items, depth 5** |
| Own schema (`store.py`) | Done — full state schema, seeded defaults |
| Engine Phases 2–8 | Done — planning + MILP allocation; the Phase-8 FIFO lot primitives are DORMANT (dead code kept for a future receipts model — nothing in the app writes them, tests only); Phase 1 snapshot arrives via `Snapshot` from esi/market |
| ESI integration | **Done — live end-to-end incl. corporation data** (SSO login; corp assets→systems for stock — corp-scope since 2026-08-20; char + corp industry jobs deduped with delivery-location filtering; user-entered slot pools (used as entered since v1.29 revision 6 — running jobs are not subtracted; job end dates are still stored); char + corp wallets). Live test: 1,020 types on hand, 129 products in progress, 11.06B corp ISK. Full snapshot ~80s (corp asset pagination dominates) |
| Market prices | Done — public ESI adjusted prices + cached regional orders + the structure market's best prices and sell ladders (`market.py`) |
| Web UI | **Done** — dashboard, pipelines (bulk Excel paste incl. per-ship ME/TE), settings (globals + per-class build settings + tracked systems), characters (in-app SSO), index runs with buy/build/reaction lists, Multibuy export, wallet-vs-buy-total check, per-run Profit tab (lagged, on executed runs) + current-prices Profit page (v1.5) |
| ESI guideline compliance | Done — central `esi_request`: descriptive User-Agent, error-limit backoff (X-ESI-Error-Limit / 420 / Retry-After), 5xx retry. Per-endpoint cache-expiry honoring deferred (snapshot volume is one pull per cycle) |
| Test suite | 1915 tests passing (industry, classification, BOM, engine, cost lots, blacklist, job ceilings, JIT purchasing, alchemy, price cache + region-wide fallback, lag + current costing, capital pricing, structure pricing/freight exemption, Thukker rigs, chain-cost savings, consumption feedback, ESI refresh scoping + fitted/deployed stock, structure planning, two-venue buying (venue chooser, ladders, buy quotes, venue persistence, per-venue freight), run-tab template renders, compressed sourcing, buy fill pricing + venue splitting, invention comparison, review regressions, game-data re-import after an update, fill-aware build-vs-buy + pricing basis, compressed re-solve + partly wanted batches, SDE import atomicity, schema/settings integrity, the sales ledger — pull idempotency, the contiguous transactions cursor, owner normalisation, role/scope/token/rate-group degrade, contract attribution, venue-aware net income, unrealized profit, Top 10s, calendar windows, SVG charts, page and ESI-tab renders, the three-step ESI update, schema 9 migration, the install check — rationing, packing, finals by return, per-job cycle need, the stock-aware slot backfill and the startable-jobs cap, alchemy under contention, per-sale-date cost vintages, schema 10 and 11 migrations, alchemy in stuck jobs' slots, split-row buy moves and the timing guard, built fuel bought just in time, unrealized revenue, the Buy tab — ESI-recorded purchases (wallet buys, accepted item exchanges, contract scaling, unplanned-ore conversion, buying-cycle windows, per-owner Count buys, the default inbound freight venue), realized cost from purchase lines (the blend, the covered-raw re-blend, freight by purchase location, the zero-purchase identity), the live run (re-plan in place, pools always the settings', hangar ore as minerals, this cycle's installed finals), schema 12 migrations and the upgrade replay, the four-column Buy tab, Multibuy All and the per-group lists, the Industry Jobs / Stockpile renames, the ESI job record — recording and status flips, the pull log's coverage, the executed run's installed hulls, the Profit tab's wording — and the Index Runs list — the frozen opening Buy total, revenue and profit per run, the estimate, the dashes and the failure guard — and alchemy for profit: the Never-run grid, the profit tail, its shared cap and the running-jobs netting, the route cost at fills and compressed cover, the for-sale hold's anchors, derivation from the job record, life, bites and plan-figure fallback, the settle (issue-date order, room, the closing bound, split contracts), Mark sold / undo under the write lock, the guards on Mark executed, Reopen and Discard, the Sell in Jita panel and the For sale stat, the Stockpile annotations, the Profit tab's and the Ledger's alchemy tables, the Index Runs estimate and its failure badge, the schema 14 migration, special orders — the pure scheduler, the engine glue, costing and the books, the tab and the run-page tags, the rulings and every review round's regressions, the standard plans held field for field against a golden file while no order is open, and the confirmation dialog's guard run in node) |

First live index run (2026-08-15, Hulk ×8 pipeline): 78 items, 68 already
covered by stock + 129 in-progress corp jobs, 0 builds (all slots occupied —
correct), 10 buys totaling 588M ISK, all moon materials.

### v1.1 (2026-08-15, same day)

- **Slot pools are user-entered** (`manufacturing_slots` / `reaction_slots`
  in settings, default 10/10) — no longer derived from ESI skills. Active
  jobs do NOT reduce the pools (revised 2026-08-17): an index run is
  planned for the moment the previous cycle's jobs have all delivered, so
  full capacity is assumed; in-flight output still counts as stock.
- **Skill levels are user-entered** (settings, all default V) and now feed
  job time (they were previously ignored): Industry −4%/lvl and Advanced
  Industry −3%/lvl on all manufacturing; Reactions −4%/lvl on reactions;
  Advanced Ship Construction / racial Starship Engineering / T2 science
  −1%/lvl (per-skill `manufactureTimePerLevel` from dogma) applied only to
  blueprints requiring the skill — requirements imported into the new
  `ref_blueprint_skill` table (9,276 rows). All values verified from dogma.
  Skills endpoint dropped from ESI entirely.
- **ESI refresh decoupled from planning.** "Update from ESI" persists an
  `esi_snapshot` row (assets, in-progress, active-job counts, wallets);
  "Plan Index Run" reads the stored snapshot + cached prices — ~2.5s, so
  settings changes replan instantly. Dashboard shows snapshot age.
- Pipelines page accepts bulk paste from Excel — columns: **ship · qty/run ·
  runs per BPC · ME · TE** (trailing columns optional). Re-pasting an
  existing ship updates it in place; per-row delete and a two-click Clear
  All exist (no JS-confirm dependence — blocked dialogs silently killed the
  original delete). The paste writes the ship's `blueprint_setting`; the
  separate Blueprints tab was removed. Intermediates take their ME/TE from
  the global settings `default_intermediate_me`/`default_intermediate_te`
  (10/20 default), applied to any blueprint without an explicit setting.
- Verified live: refresh 22s, plan 2.5s. Hulk with all-V skills:
  240,000 × 0.8 (TE20) × 0.7 (Sotiyo) × 0.6137 (skills) ≈ 22.9h — now
  inside a 24h cycle window.
- **Stockpile buffer is a fraction, 0.001–0.1** (0.1%–10%), renamed
  `stockpile_buffer`; old percent values clamp to 0.1 on migration.
- **Final ships always build their requested quantities** — no buffer, and
  current stock / in-flight jobs are ignored for finals (displayed only).
  Intermediates and raws still net stock and in-progress against targets.
- **Runs-per-BPC** (pipeline paste column 3) caps runs/job and replaces the
  ship batch multiple as the rounding unit when set.
- **Unpublished blueprints filtered at import** after the live Tungsten
  Carbide incident (see §4) — "Test Reaction Blueprint" had inflated
  reaction-input demand ~500×.

### v1.2 (2026-08-16)

- **Steady-state deficits**: deficit = target + one cycle's consumption −
  stock − in-progress (see corrected Phase 4) — fixes the full/empty
  oscillation the original formula caused.
- **Just-in-time raw purchasing** with `input_purchase_margin` (see revised
  Phase 5); stockpile buffer became a 0.001–0.1 fraction, buildable
  intermediates only.
- **Final ships always build their requested quantities**, ignoring stock
  and in-flight jobs (previous wave is bound for sale).
- **Uniform runs per job** (rounded up, no short last job) and the
  **544-run reaction hard cap** + formula `maxProductionLimit`.
- **SQLite WAL + 30s busy timeout** — fixes "database is locked" from
  threaded requests and OneDrive sync.
- Live index runs surfaced two data bugs fixed in v1.1/v1.2: the
  Test-Reaction-Blueprint import bug (§4) and uninstallable 614-run
  reaction jobs (hence the 544 cap).

### v1.3 (2026-08-16)

- **Production blacklist** (EVE-IPH style): category checkboxes + per-item
  do-not-build list; blacklisted items are bought just-in-time and their
  sub-chains pruned at expansion; finals exempt (see Phase 2).
- **Hybrid Polymers and Molecular-Forged Materials reactions size to the
  deficit** instead of saturating the cycle window.
- **Per-run Plan/Chain tabs**: the Chain view lists the entire chain (Raw
  Inputs / Manufacturing / Reactions with category sub-headers) showing
  cycle need (`merged_min_qty`, now persisted per item), target, stock,
  in-jobs, deficit, and status.
- Plan tables: grouped category sub-headers with T1/T2 Capital and T1 /
  T2-T3 Subcapital ship splits (freighters + JFs under capitals), columns
  reordered to Runs/job · Jobs · Build qty · Time/job (job duration),
  sortable and column-aligned throughout.

### v1.4 (2026-08-17)

- **Alchemy**: spare reaction slots substitute Unrefined reaction routes
  for direct composite reactions when cheaper per unit (§7 Phase 6.5).
  New `typeMaterials` import → `ref_type_material`; routes derived from
  data (17 composite routes; mineral alchemy excluded — randomized
  outputs). Settings: `alchemy_enabled` (default off),
  `alchemy_reprocess_yield` (0.55, scrapmetal cap — verified: unrefined
  items reprocess under scrapmetal rules, rigs don't apply),
  `max_alchemy_jobs_per_type` (4). Unrefined stock/in-flight credits as
  in-progress composite + recovered inputs at the yield; Phase 8
  `reprocess_unrefined` conserves cost through the reprocess. Run detail
  gains an Alchemy section (installs + cost comparison + reprocess
  checklist); chain view marks alchemy rows and credits.
- Verified live (run 29, 2026-08-18 prices): with spare slots, one
  Unrefined Prometium job (277 runs → ~11,121 Prometium + 26,356 Cadmium
  back, 19,268 vs 31,542 ISK/u direct) replaced a mostly-overshoot direct
  job at zero net slot cost; Ferrofluid/Hyperflurite/Hexite routes also
  priced cheaper but were correctly throttled by the per-type cap; the
  contended 540-slot pool correctly produced no alchemy at all. SDE build
  3470007. 77 tests passing (14 new).
- **v1.4.1 (2026-08-18): alchemy jobs hard-cap at 272 runs** — user found
  277-run unrefined jobs uninstallable in game. 272 is exactly half of the
  544 direct-reaction cap, matching the 2× base time (21,600s vs 10,800s):
  the real ceiling is runs × base_time ≤ 544 × 10,800s, encoded as
  `REACTION_MAX_JOB_BASE_SECONDS` and applied to all reaction sizing (the
  flat 544 remains an additional ceiling for shorter formulas). 78 tests.
- **v1.4.2 (2026-08-18): prices decoupled from planning + parallel
  refresh.** Planning had been the only path that refreshed the 1h-TTL
  price cache — a cold cache meant ~336 SERIAL regional-order fetches
  (minutes) inside "Plan Index Run", while planning itself takes 0.04s.
  Now, mirroring the v1.1 ESI-snapshot decoupling: a dashboard "Refresh
  Prices" button does the pull (worker pool of 12; refetches only types
  older than ESI's own 300s server cache; adjusted prices cached under
  source='adjusted' region 0), and planning reads the cache regardless of
  age with the price timestamp shown in the flash and on the dashboard.
  Rate-limit compliance verified against CCP's 2025 token-bucket system:
  live headers show the market-order group at 12,000 tokens/15min, 2 per
  request — a full refresh spends ~7% of the budget; concurrency spends no
  extra tokens. Guards: esi_request's 420/429 Retry-After handling, a
  pool-wide stop when X-Ratelimit-Remaining runs low (skipped types stay
  stale), DB writes only on the request thread. Measured live: cold
  336-type refresh 9s (was minutes); plan instant. 83 tests (5 new).

### v1.5 (2026-08-18)

- **Lag-based costing + profit page** — replaces the planned reconciliation
  flow (see Decision Log). New `costing.py`: cost of a hull delivered at
  completed run N = Σ bought inputs (qty/hull × `price_snapshot` from run
  N−depth) + Σ buildable stages (qty/hull × `unit_install_fee` from run
  N−depth) + inbound freight + BPC amortization, where "run N−k" walks the
  *executed*-run sequence with a `min(depth, history)` clamp. The clamp is
  exact during spin-up (the priming run really did buy the whole chain);
  costs converge to true lagged vintages as history deepens, flagged with a
  spin-up badge until history ≥ chain depth.
- **Per-run snapshots**: `_finalize` now writes `unit_install_fee`
  (hypothetical per-unit install fee, EIV × indices, planned jobs or not)
  for every buildable; `price_snapshot` already covered every chain item.
- **Mark Executed** (reversible) on run detail drives
  `index_run.status`/`completed_at`; only executed runs feed costing —
  abandoned replans are invisible.
- **Two profit views** (split at user request, 2026-08-18):
  - **Per-run Profit tab** (Plan · Chain · Profit subnav on every index
    run): the lagged what-happened costing above; activates when the run
    is marked executed, shows a pointer to the what-if page until then.
    One card per attributable pipeline — cost/hull with the full lagged
    breakdown (kind, depth, lag, clamp per line), current sell quote, net
    proceeds = price × (1 − sales tax − broker fee) − packaged m³ ×
    freight-out, margin ISK/%.
  - **Profit page (nav)**: what-if at TODAY'S cached prices —
    `costing.current_hull_cost` walks the BOM with continuous per-unit
    quantities (no job rounding; that's a planning concern the executed
    view carries) and direct reaction routes only, pricing bought leaves
    at the current cache and charging every stage's install fee at current
    adjusted prices/indices; blacklisted sub-chains are bought, finals
    exempt, mirroring Phase 2. One sortable table row per pipeline
    (sorted by margin, margin/cycle column, price-cache timestamp in the
    header) with a per-row button opening the cost breakdown in a native
    `<dialog>` popup.
- **UI style system "console"** (2026-08-21, `base.html`): cool blue-black
  palette with a teal accent (`--accent #3fc1c9`), Source Sans 3 for UI and
  JetBrains Mono for every figure (Google Fonts with local fallbacks);
  sticky nav with brand mark, pill active state and a right-hand freshness
  cluster (ESI / price-cache age — amber past 24 h — SDE build, corp
  wallet) from the `nav_status()` context processor; tables get zebra
  rows, sticky mono headers, permanent sort chevrons, a faint red tint on
  `tr.neg` and a 2 px left stripe (`tr.top` green / `tr.neg` red); badges
  are outlined labels, with `badge fill bad` reserved for the two act-now
  alerts (exceeds wallets, negative margin). Dense tables show abbreviated
  ISK via the `isk_short` filter (2.81B / 741.3M) with the full figure in
  `title=`; buy lists, Multibuy and breakdown dialogs keep full digits.
  `age` filter renders ISO timestamps as 41m / 2h 14m / 3d 5h. Profit
  pages and the dashboard use the `.pagehead` pattern (title left, actions
  right, one-line caption, long explanations in a `<details>`); the
  per-run Profit tab now uses the same sortable table + breakdown dialog
  as the Profit page instead of stacked cards.
  Run Plan/Chain tabs carry a `.totals` strip (buy total, slots used /
  pool, unmet, low stock; chain status counts) and `layoutAligned()` in
  `base.html` sizes the Item column of every `table.aligned` on a page to
  the longest item name and equalises table widths by flexing the trailing
  badge column. Settings is a two-column page: sticky section side-nav,
  label/input `.fields` grid (descriptions under labels), long prose in
  `details.help`, one sticky save bar — input names unchanged.
  - **Cycle totals strip** (2026-08-21, both views): a header above the
    cards/table rolling every pipeline up to the whole cycle —
    profit/cycle, overall margin % (profit ÷ cost), cost/cycle, net
    proceeds/cycle, hulls/cycle across N pipelines. Per-hull × hulls per
    cycle, priced cards only; pipelines whose final has no sell quote are
    left out of every figure and counted in an "N unquoted" badge
    (`costing.cycle_totals`, `_cycle_totals.html`).
- **Sell-side settings**: Accounting + Broker Relations + station-owner
  faction/corp standings → computed broker fee (NPC venue) or flat
  structure rate; effective rates displayed live for in-client
  verification. Freight in/out ISK/m³ (no collateral term — user decision).
  Per-pipeline `bpc_cost_isk` input on the Pipelines page.
- **`packaged_volume` imported** from the SDE (`packagedVolume`) into
  `ref_type` — `volume` turned out to be assembled volume (Hulk 150,000 m³
  vs 3,750 packaged), which would have inflated hull freight 40×.
  `TypeInfo.freight_volume` prefers packaged. Re-import required (done,
  build 3470007).
- Verified live: run 37 planned (324 items, all 218 buildables carry fee
  snapshots), marked executed, profit rendered real margins (e.g. Hulk
  160.9M cost vs 202M sell → 19.4%; moon materials dominate, 77/78 Hulk
  lines clamped at history 1 as expected), then reopened. Both views
  re-verified against user-executed run 38: lagged vs current costs differ
  by the expected job-rounding overbuild (~7% on capital chains), and the
  current view's net-proceeds math checks exactly against the configured
  rates (Rhea: 7,278M × (1 − 3.37% − 1.19%) − 1.3M m³ × 750 =
  5,970M). 94 tests (11 new).

### v1.6 (2026-08-19): capital pricing

Capital-class hulls (`CAPITAL_PRICING_GROUPS` = capitals incl. Rorqual +
Freighters 513 + Jump Freighters 902 + Industrial Command Ships 941) take
their SELL quote from a **structure market** instead of the Jita region;
subcap hulls and ALL buy-side pricing are unchanged.

- **Market toggle** in the new Capital Pricing settings panel: "C-J6MT"
  preset (the C-J6MT Keepstar, structure_id **1049588174021**, from the
  user's showinfo link) vs custom structure ID. `Settings.capital_structure()`
  resolves it; custom mode without an ID falls back to the preset.
- **Pull**: `market.refresh_structure_prices` — authed paginated
  `GET /markets/structures/{id}` (the endpoint has no per-type filter, so
  the whole book comes down), min sell per capital final, cached in
  `market_price` as region_id=structure_id / source='structure', replaced
  wholesale each refresh (no stale orders linger; "no sell order" caches
  as NULL). Runs automatically at the end of every price refresh when any
  active final is capital-class; failures (no scope, no docking = 403)
  degrade to a flash message without breaking the regional refresh.
- **New scope** `esi-markets.structure_markets.v1` added to
  REQUESTED_SCOPES. It must ALSO be enabled on the ESI application
  registration at developers.eveonline.com, then one docking-access
  character re-logs via Characters → SSO; `esi.character_with_scope`
  picks the puller.
- **Fees/movement**: capital sales use their own user-entered sales tax +
  broker fee pair plus an **SCC surcharge** (flat market surcharge,
  default 1.5%, unaffected by skills/standings — added 2026-08-19 at user
  request; subcaps keep the standings-derived rates), and a fixed
  ISK-per-hull movement cost replaces ISK/m³ freight-out for capital-class
  hulls (`net_proceeds_per_hull(..., capital=True)`). The subcap panel is
  titled "Sub-Capital Pricing" (renamed "Sub-capital & structure pricing"
  in v1.9 when Upwell structures joined it, then "High Sec Trade Hub
  Pricing" on 2026-08-23).
- Profit pages show one quote per hull from whichever market governs its
  class (a "capital mkt" badge marks the routing) — no venue comparison.
  Contracts approach dropped by user decision (ESI can't browse
  alliance-only contracts; design notes in git history).
- Verified live: 8 capital-class finals routed to the structure market
  (badged, quote '—' until first authed pull), subcaps unchanged, refresh
  degrades with guidance when no character has the scope. 100 tests
  passing (6 new).

Candidate next steps: realized sell prices from wallet transactions
(replacing the current-market quote on the profit page); in-client
verification of broker/tax formula constants; honoring ESI cache expiries
to speed refresh; capacity-limited final ships "build next cycle" option
instead of buy-fallback; code signing (SignPath's free OSS tier, so
SmartScreen reputation carries across releases).

ESI notes: the application is used as a PUBLIC client — the client ID ships
in `config.ESI_CLIENT_ID` and no secret is sent or stored (v1.21); requested
scopes are the eight listed in
§8 (incl. `esi-universe.read_structures.v1` for structure→system resolution
and `esi-markets.structure_markets.v1`, v1.6). JWT
validation needs the `cryptography` package and 120s clock-skew leeway.

Import verification against live data (build 3466501, released 2026-08-13):
52,863 types · 4,968 blueprints (4,848 manufacturing, 120 reaction) · 27,196
blueprint materials (0 skill leaks) · 645,752 type attributes · 8,490 solar
systems. Ground truth checks: Hulk 22544 → Exhumer → Ship; Hulk BP 22545 base
time 240,000 s; Construction Blocks base 150; rig ME −2.0/−2.4; security
modifiers 1.0/1.9/2.1; Jita 0.9459 in The Forge.

### v1.7 (2026-08-20/21): review sprint

A 59-agent adversarial code review confirmed 43 findings (16 Major /
24 Minor / 3 Nit, every arithmetic claim script-reproduced); all were fixed,
its 23 open questions were decided with the user (dated §10 rows), and two
game-mechanics assumptions were corrected by in-client verification.

Correctness fixes (highlights): reaction rigs use their own SDE security
bands (1.0/1.1) with the per-class security field now a High/Low/Null
dropdown; the blacklist finals exemption is order-independent; BOM expansion
merges demand before run rounding (topological, ceil-of-sum); lag costing
uses per-pipeline depth (adding a pipeline no longer shifts existing hulls'
realized cost); low_stock re-keyed to executed runs; SDE re-import is one
transaction; ESI reworked (corp-only stock, delivery-filtered job credits,
per-family corp role fallback, definitive-only location caching, corp job
pagination, scope cull); MILP last-job residual weighting, unpriced
pre-allocation, loud solver failure; settings clamps; atomic run numbers;
persistent session secret; Jita 4-4 price venue; throttle pool-stop.

Model changes: the SDE's maxProductionLimit was a misread (it caps COPY
runs) — the real per-job ceiling for both activities is **30 days of
modified time** with last-run overhang, user-verified (the old 544/272
reaction caps were this rule at the user's Tatara); build savings became a
**vertically-integrated chain cost** (min(buy, build) per input, freight-in,
BPC amortization, unpriced-leaf badges); a **consumption feedback pass**
re-sizes suppliers to the draft allocation's actual draw; **finals never
flip to buy** (pre-allocated ahead of the MILP; shortfalls stay flagged) —
closing the v1.6 candidate item "capacity-limited final ships … instead of
buy-fallback". New: Thukker rig tier (component classes, group-split
magnitudes on 0.1/1.9/0.1 bands); industry_scc_surcharge setting (4%);
multi-cycle jobs net from the slot pool; ESI snapshots pruned.

Docs: the project docs audited claim-by-claim against the code (two
rounds, ~70 corrections); unimplemented ideas are now marked as such
(job_link RESERVED, Phase 8 dormant, skills→slots as player guidance).

Test suite 120 → 163 (read-only production-DB fixtures, fair-value price
model, new test_esi.py / test_sdeimport.py, cross-model chain-cost
consistency, migration and cap anchors).

### v1.8 (2026-08-21/22): UI restyle

Cycle totals + "console" visual system, chosen from two mocked directions
(amber vs teal; teal won). Cool blue-black palette with a teal accent,
Source Sans 3 for UI and JetBrains Mono for every figure; sticky nav with
brand mark, pill active state and a freshness cluster (ESI / price-cache
age — amber past 24 h — SDE build, corp ISK) from a cheap `nav_status()`
context processor; tables get zebra rows, sticky mono headers, permanent
sort chevrons, neg/top row stripes; badges are outlined labels with
filled red reserved for the two act-now alerts (exceeds wallets, negative
margin); dense tables show abbreviated ISK (`isk_short`, full on hover).

New: `costing.cycle_totals` whole-cycle roll-up (profit, margin %, cost,
proceeds, hulls across N pipelines; unquoted finals excluded and badged)
rendered as a totals strip on both profit views; the per-run Profit tab
uses the Profit page's sortable table + breakdown dialog instead of 26
stacked cards; column order Ship · Cost · Sell · Hulls · Margin/hull ·
Margin % · Margin/cycle · tags · breakdown (breakdown anchored far right,
tag column absorbs slack). Run Plan/Chain tabs: pagehead with Mark
executed / Reopen as real confirmed buttons, totals strip (buy total,
slots used / pool, unmet, low stock; chain status counts), content-sized
tables — `layoutAligned()` sizes the Item column to the page's longest
item name and equalises all aligned tables by flexing the trailing badge
column. Dashboard: status pills + actions in the header. Settings:
two-column page (sticky section side-nav, label/input field grid with
descriptions under labels, prose folded into details, sticky save bar);
input names and form actions unchanged.

Brand: the nav wordmark reads **M.A.G.O.O.** over the tagline *Mostly
Accurate Guesses On Output?!?*.

Test suite 163 → 166 (cycle_totals).

### v1.9 (2026-08-22): structures scope

Upwell structures, Standup rigs/modules and structure components enter the
planning and profit scope. Scouted first (six read-only agents + a critic
over the code and the live SDE): pasting a structure already worked, the
sub-capital pricing path already applied, and every finals rule is
category-agnostic — so the work was a class, a skill, pricing edges,
stock scoping, sections and wording rather than engine surgery.

- **Item class `structures`** (categories 65/66 + group 536 — the
  Upwell/Standup/component subset of CCP rig filter 12): `classify_item`
  branch, settings row seeded as a copy of the user's `other` row on
  existing databases (never NPC defaults), Thukker tier allowed (XL Thukker
  covers structures at the standard −2.0 leg).
- **Outpost Construction** skill level (`skill_outpost_construction`),
  routed by exact name; proven by an Astrahus test (0.80 × 0.85 × 0.95,
  zero-Outpost → 0.68, zero-Science unchanged).
- **Pricing**: sub-capital model for all three sets (pinned); Keepstar,
  Palatine Keepstar and Sotiyo freight-out exempt via
  `costing.freight_out_exempt` at both net-proceeds call sites; panel
  renamed "Sub-capital & structure pricing".
- **NPC-goods region fallback**: `market._order_prices` returns hub and
  region-wide bests from one pull; `refresh_prices(fallback_type_ids=raw
  leaves, fallback_region_id=npc_goods_region_id)` caches a region-wide
  quote with `market_price.hub = 0` when the hub has no order (one extra
  pull only when the regions differ); the engine persists
  `index_run_item.price_region_wide` at plan time (Snapshot.region_wide) so
  the Buy list badges the price it shows, `region_wide_types` feeds the
  Profit breakdown lines and a "N region-priced" tag per product at today's
  prices; the refresh flash counts them.
- **ESI stock**: `count_fitted_stock` (default off) excludes module / rig /
  subsystem / service / fuel / core / drone / fighter slot and bay assets
  and singletons deployed in space (own location a solar system — anchored
  Upwell structures, sov hubs, POCOs, starbases — plus any category-65
  singleton) inside `_aggregate_by_system`; items stored inside an excluded
  structure still count — same corp-assets pull, no new endpoint.
- **Run tabs**: `_display_category` collapses category 65 to "Upwell
  Structures" and 66 to "Structure Rigs & Modules" (106 EVE groups
  otherwise); structure components are a **Structure Components** category
  group inside Manufacturing on Plan, Chain and the Slot Planner (since
  2026-09-01 — v1.9 gave them their own `<h2>`), with a "Structure
  components bought" sub-table on Plan that mirrors the Buy list, and strip
  stats; manufacturing slot totals sum over every built row; category ranks
  renumbered (ships 0–3, structures 4–5, reactions 10–13, unranked 20).
- **Paste**: omitted ME/TE → intermediate defaults for non-ship finals
  (ships keep 0/0); a pipeline's blueprint_setting pin is removed with the
  pipeline; help text covers structures and the flow-mode caveat.
- **Robustness**: `Refdata.type_id` is case-insensitive (exact case wins
  first) and prefers published types; the paste stores the canonical name.
- **Wording**: profit tables read Product / Cost per unit / Units; totals
  strip "Units / cycle"; settings captions.
- Dependencies worth knowing: XL structures are single-run jobs of
  ~330 h (Sotiyo) to ~500 h (Keepstar) at an NPC station with TE20 and
  all-V skills, ~200 h for a Keepstar at the user's Sotiyo/TE-rig/nullsec
  class settings (multi-cycle overhang netting covers them); a Keepstar's
  2,544 components are 13 h/run at the NPC defaults, so the spec default
  24 h window would need ~4,700 component jobs (~1,100 at the user's
  settings) — the scope leans on the user's long window; Keepstar/Sotiyo
  will usually show "no quote" (no Jita 4-4 sell orders), accepted.

Test suite 166 → 202: classify cases, skill legs, class seeding, settings
round-trips, fallback pricing (same-region, other-region, ineligible,
nothing anywhere, hub order reappearing), fitted/deployed exclusion on and
off for structures and ships, freight exemption math, pricing classification
pins, structure planning (Astrahus 24 / Keepstar 33 anchors, exact runs,
shared components, class flow, rig quantities, persisted price provenance),
region-priced costing lines, run-tab label/partition helpers, and Jinja
renders of the Plan / Chain / Profit templates with the new sections (context
processor stubbed — the suite never writes the production database).

### v1.10 (2026-08-22): two-venue buying — Jita vs the C-J6 structure market

Every purchase is a choice — buy in Jita and jump-freight it, or buy at the
C-J6MT Keepstar (much closer, far cheaper hauling). The plan now prices each
bought input at whichever venue is cheaper **landed** and says so.

- **Comparison** (`costing.choose_buy_venue`, pure): hub landed = hub quote
  + `freight_in_isk_per_m3` × packaged m³; structure landed = the
  structure's BEST sell order + `structure_freight_in_isk_per_m3` × m³. The
  structure wins only when strictly cheaper (tie → the deeper hub). Its
  quote is the best order's raw price — best price plus a depth flag, never
  a fill price (user decision) — and `units_cheaper` counts ladder units
  whose own landed price still beats the hub (the whole book when the hub
  has no order). A structure-only quote makes the type *priced* (it can
  flip to buy); no quote anywhere stays unpriced.
- **Depth flag**: the run page flags a structure buy *shallow* when
  `recommended_buy_qty` > `structure_units_cheaper` ("only N of Q units on
  the structure's sell ladder beat the Jita landed price — buy the rest in
  Jita"); the order is never split across venues (future option).
- **Data**: `structure_sell_order` (per-type ascending sell ladder, replaced
  wholesale with the best-price rows on every structure refresh);
  `index_run_item.buy_venue` / `structure_units_cheaper` (plan-time
  provenance, NULL venue on old rows = hub); settings
  `structure_freight_in_isk_per_m3` (0; seeded once as a copy of the Jita
  rate on an existing database — `store._seed_structure_freight_rate`)
  and `structure_buy_enabled` (1). One structure setting serves both jobs
  (`Settings.structure_market()` = `capital_structure()`;
  `structure_market_label()` names it "C-J6" for the preset, "structure
  <id>" for a custom one — every badge, Multibuy heading, freight line and
  dashboard pill uses the label, never a literal).
- **Pull**: the structure block of `/prices/refresh` now runs whenever the
  comparison is on or a capital final exists, wanting capital finals + every
  non-final demand type even when the comparison is off (the whole book
  came down anyway, and switching the comparison on must work from the
  existing cache); flash reports "N/M inputs quoted at the structure
  market"; scope-missing / 403 degrade as before. One filter over the book:
  the sell ladder (buy orders, unwanted types and empty orders dropped);
  the best price is its first rung, so the v1.6 sell quote and the v1.10
  ladder can never disagree.
- **Engine**: `Snapshot.buy_venue` / `structure_units_cheaper`; `prices`
  holds the CHOSEN raw price so every consumer stays venue-agnostic;
  `_chain_coster.buy_cost` lands each bought unit at its venue's rate;
  one `_stamp_price` stamps price, region-wide bit, venue and depth
  together at all three PlanItem sites (the alchemy rows thereby gain
  `price_region_wide`). `market.buy_quotes` excludes the active finals by
  default (their `price_snapshot` doubles as the run page's sell
  reference) and carries the v1.9 region-wide bit per quote — false once
  the structure undercuts the hub, so the "region price" badge follows the
  venue actually used; `market.quote_maps` unzips quotes for the Snapshot
  and the Profit page. The run flash now stamps both caches ("prices as of
  … UTC; C-J6 as of … UTC"). `snapshot_from_state` tests `is not None` (an
  empty-mapping price model is valid).
- **Costing**: `hull_cost` reads the persisted venue and emits up to two
  freight lines ("Inbound freight (Jita)" / "(C-J6)", same `freight_in`
  kind, m³ derived from the material lines by venue); `current_hull_cost(...,
  venues=)` likewise; `CostLine.venue`, `HullCost.structure_priced`.
- **UI**: Buy list (and the Structure Components "Bought" sub-table) gain a
  Venue column (Jita / **C-J6** badge) and `shallow` badges (shared Jinja
  macros; the tooltip reads the row's own depth figure and quantity and
  covers the no-Jita-order case); totals strip "N via C-J6" / "N shallow";
  Multibuy = one block per market; Profit pages badge "N via C-J6" per card
  and `C-J6` per line; dashboard "C-J6" price pill; Settings panel
  "Structure market & capital pricing" (toggle, C-J6 freight-in; Jita
  freight-in relabeled in the subcap panel). 2026-08-23 follow-up: the two
  pricing panels are headed **"High Sec Trade Hub Pricing"** (Jita: sell
  fees for sub-caps / Upwell products, Jita freight in/out) and **"Null Sec
  Trade Hub Pricing"** (the C-J6 structure market: input buying + capital
  sales) — "structure" had meant both a product class and a venue. Same
  day: the v1.9 NPC-goods region merged into the price region — one "Price
  region" input (with the price source) under High Sec Trade Hub Pricing;
  `settings.npc_goods_region_id` dropped, the region-wide fallback is the
  price region's own pull. Also 2026-08-23: sub-capital sales always list at
  an NPC station — the v1.5 player-structure sell venue and its flat broker
  rate are removed (`sell_venue` / `structure_broker_rate` dropped;
  `costing.broker_fee_rate` is the standings formula only); the three
  courier rates are labelled "Courier Highsec Market → Industry Hub",
  "Courier Industry Hub → High Sec Market" and "Courier Null Sec Market →
  Industry Hub". Profit pages: the per-card "N via C-J6" badge is gone;
  instead **Null Sec Market Share** — the structure market's share of
  materials ISK (`HullCost.structure_material_share_pct`) — sits in each
  product's breakdown header, and the cycle strip shows the hulls-weighted
  total (`CycleTotals.structure_share_pct`).
- **Savings against the landed buy price (2026-08-23)**: the MILP /
  negative-savings figure was raw market price − chain cost while the chain
  cost already landed every bought INPUT — so an item's own courier cost
  never counted on the buy side, and with a 900 ISK/m³ high-sec courier a
  2,000 m³ Capital Corporate Hangar Bay read −652k ISK (buy) when landed it
  is +1.15M (build). `_chain_coster` now returns its `buy_cost` leg as well
  and `_build_savings_per_unit` uses it; `index_run_item.unit_chain_cost`
  is persisted so the finals badge stops recovering chain cost as price −
  savings (older rows still do). The Chain tab's Status badge is the plan's
  DECISION (`web._chain_status`: build / react / buy / unmet / covered /
  alchemy, "+buy" on a partly-bought capacity loser) instead of
  "buildable with a deficit ⇒ build", which had contradicted the Plan tab
  for every intermediate the savings rule bought. The Chain tab's "Unmet"
  count is the Plan tab's definition (deficit with no purchase fallback):
  a partly-built starved final or unpriced intermediate keeps its
  build/react status and is badged "+unmet"; the "Alchemy" stat counts both
  the unrefined route rows and the composites they fully cover (a status
  partition — every row counted once).
- **Verified live** (run 46, 2026-08-23 06:25 UTC, both freight rates 0):
  331 input types wanted at C-J6, 276 quoted, 3,066 ladder rows; 12 of 48
  buys via C-J6, 4 shallow — e.g. Titanium Chromide 2,503 vs 4,785 Jita but
  only 7,800 of 398,400 units at or below the Jita price; Tritanium ties at
  3.63 → Jita. Settings round-trip, executed-run Profit tab (pre-v1.10
  rows → one Jita line), Profit page (28 cards badged). Five-angle code
  review (line-by-line, removed behaviour, cross-file, reuse/simplification,
  efficiency/altitude/conventions): no correctness defects; its cleanups
  landed in the same commit. 229 tests (26 new in `tests/test_buy_venue.py`).

### v1.11 (2026-08-23): settings simplification, Null Sec Market Share, landed-price savings, Chain status, table headers

The day-after follow-ups to v1.10, detailed in the "2026-08-23" bullets of
the v1.10 entry above:

- **Settings**: the two pricing panels are
  "High Sec Trade Hub Pricing" (Jita: price region + source, sell-side
  fees, the two high-sec courier rates) and "Null Sec Trade Hub Pricing"
  (the C-J6 structure market: input buying, its courier rate, capital
  sales); one price region (the v1.9 NPC-goods region merged into it and
  dropped); NPC station is the only sell venue (player-structure venue and
  its broker rate dropped); courier rates labelled "Courier Highsec Market →
  Industry Hub", "Courier Industry Hub → High Sec Market", "Courier Null Sec
  Market → Industry Hub".
- **Profit pages**: the per-card "N via C-J6" badge replaced by
  **Null Sec Market Share** — % of materials ISK from the null-sec market,
  per product in the breakdown header and hulls-weighted in the cycle strip.
- **Engine / run tabs**: build savings = **landed** buy price −
  integrated chain cost (the item's own courier-in was missing on the buy
  side; Capital Corporate Hangar Bay −652k → +1.15M → build);
  `index_run_item.unit_chain_cost` persisted; the Chain tab's Status is the
  plan's decision (build / react / buy / alchemy / unmet / covered, "+buy" /
  "+unmet" on partly-covered capacity losers, Unmet count = the Plan tab's).
- **UI**: sticky table headers inside the overflow-x wrappers had
  been pinned over every table's first data row since the v1.8 restyle —
  fixed (page-sticky at normal widths, scrollable wrapper + static headers
  ≤ 1100px).
- Three-angle review of the engine change: no logic defects; wording,
  comments and test-coverage items landed in the same commit. 234 tests.

### v1.12 (2026-08-24): alchemy comparison priced landed

The follow-up the v1.11 entry queued: the alchemy route comparison
(`_alchemy_pass` → `_unit_build_cost`) priced both routes and the recovered
credit at RAW snapshot prices while every other buy decision was landed.
Freight does not cancel between the routes (at 55% yield the unrefined
route hauls ~1.8× the m³ per composite unit), so alchemy was flattered by
~500–1,250 ISK per composite unit at the user's 900 ISK/m³ — enough to flip
marginal routes (run 49: Hexite read +1,304 ISK/unit savings raw but loses
130 ISK/unit landed). Now both routes' materials and the recovered credit
price at the shared `_landed_price` helper (venue raw price + that venue's
courier rate × packaged m³; `_chain_coster.buy_cost` delegates to it), and
the comparison remains single-stage — both routes' inputs are raw goo, so
there is no chain to integrate. New test pins the exact freight delta on
both recorded unit costs from ref data. 235 tests.

### v1.13 (2026-08-24): Planning tab (Profit + Slot Planner)

New top-level **Planning** tab (between Pipelines and Index Runs): today's
estimates, recomputed on every load, **nothing persisted**. Two views:

- **Profit** (default) — the what-if margins at today's cached prices,
  moved here from the old top-level Profit page (cycle totals strip,
  per-ship margin table, cost breakdowns, the price-refresh button). The
  Profit nav entry is gone; `/profit` remains as a redirect for bookmarks.
  Realized costing stays on each executed run's Profit tab.
- **Slot Planner** (`?view=slots`) — the hypothetical index run at steady
  state: every stockpile at target, each stage installing exactly one
  cycle's replacement — answering "how many slots of each kind does the
  line need, and what does a cycle buy?" ESI is ignored entirely (works
  before any pull); **alchemy is assumed off for planning** (decision
  2026-08-24: substitution is an execution-time opportunity, not part of
  the line's baseline shape — the real /run path still substitutes).

`engine.plan_steady_state(conn, ref, snapshot)` leans on the Phase 4
algebra (deficit = target + cycle draw − stock collapses to the draw when
stock sits at target; buffer and composite-extra terms cancel), calling
`plan_index_run(persist=False, alchemy=False)` throughout — every engine
write site sits behind the persist guard. Two corrections the adversarial
review (4 finder dimensions, 2 refuting verifiers per finding, repros
against the live SDE) forced:

- **Built scale, not requested scale** (critical): ship batch multiples /
  BPC caps round finals up (request 6 Hulks at batch 8 → the line builds
  8 every cycle), and the engine's one-pass consumption feedback corrects
  only one BOM level — depth ≥ 2 stages under-replaced by the rounding
  factor (19% short at qty 6; negative at qty 3). The chain now expands at
  the built quantity via an `output_qty` override on
  `plan_index_run`/`_expand_and_merge` (real /run path never passes it),
  replanned to a fixpoint — rounding is idempotent, one extra pass.
- **Purchase margin carried, not re-bought**: Phase 7 targets raws at
  consumption × (1 + margin); a perpetual cycle buys the excess once and
  carries it. Raws are stocked at that excess, so the buy list is exactly
  one cycle's consumption (was a recurring 12.7B ISK / 8.6% overstatement
  of Materials/cycle on production data).

The Slot Planner page: uncapped slot demand vs pools (red over-pool), job
tables grouped by activity/category (allocated numbers, capacity badges),
a priced replacement-materials list with venue/shallow/region badges — no
multibuy, no wallet checks, no low-stock (stock-dependent flags don't
apply to a synthetic snapshot). `web._steady_rows` adapts the live Plan to
the persisted-column row shape the run templates read;
`_group_by_category` lifted to module level and shared with run_detail.

Tests 235 → 257: steady-state invariants at qty 8 / 6 / BPC-capped
(projected stock ≥ one cycle's need at every stage), buffer cancellation,
margin cancellation, alchemy excluded from the steady plan while the real
plan path still substitutes, caller stock/jobs ignored, zero persistence,
capacity flags and uncapped demand under a starved pool, both views'
subnav, template badges and empty states (the moved profit template's
content tests live on against `planning_profit.html`).

### v1.14 (2026-08-25): ESI tab — authed corporations + count toggles

The Characters tab became **ESI**, restructured as two "authed" tables —
**Authed Corporations** first (new), **Authed Characters** below — each a
row of count toggles over what that entity feeds into planning:

- **`esi_corp`** (new state table, upserted every refresh, toggles survive,
  corps pruned when their last member leaves the pool): per-corp
  `count_assets` / `count_wallet` / `count_jobs` — off skips that pull
  entirely — plus pull provenance for the ESI tab's **Corp auth** column:
  which pool character's token answered each endpoint family (roles:
  Director / Factory Manager / Accountant) and the row counts pulled.
- **`pool_character.count_assets`** (default off) opts a character's
  PERSONAL hangars into stock on hand — the 2026-08-20 corp-assets-only
  scope is now user-adjustable from both sides. Tracked-system and
  fitted-stock filtering apply to both asset sources.
- **Corp-feed-first job counting**: the corp feed now runs before the
  character feeds and claims corp jobs in the `job_id` dedup, and every
  corp-feed job counts toward slot occupancy and multi-cycle netting under
  the corp's `count_jobs` toggle — corp ESI carries installer and end
  date, so corp (CEO / Factory Manager) auth alone covers corp-hangar
  jobs. `include_job_slots` gates only the character's remaining personal
  jobs. This makes the page's recommendation sound: in an
  all-corp-hangar operation, character-level toggles can stay off with no
  loss of slot netting.

New routes (`/corps/<id>/toggle/<flag>`, `count_assets` on the character
toggle whitelist); section headers pared to one-line subheadings. Tests
257 → 262: personal-assets opt-in with tracked-system filtering, per-corp
opt-outs skip their fetches (assets / wallet+jobs), corp-feed slot
counting with the character flag off, provenance recording + toggle
survival across refreshes. Verified live: corp table populates
(9,160 asset rows via one token), active-jobs count restored from the
corp feed with the character flag off.

### v1.15 (2026-08-26): Audit fixes — accessibility, narrow viewports, polish

A full technical audit (15/20 — accessibility and responsive layout the
weak dimensions) followed by a fix-everything pass across all twelve
templates. No planning-math changes; one data-truth fix:

- **Dashboard Pool table told the wrong truth**: its "Assets" column
  rendered `include_assets`, which the ESI feed uses to gate the character
  *wallet* pull — it now shows `count_assets` (the actual personal-hangar
  gate) and a separate **Wallet** column shows `include_assets`.
- **Accessibility**: every Settings control programmatically labeled
  (`for`/`id` on all field panels; `aria-label` on the 48 class-table
  controls, add-rows, paste box, and in-table Pipelines inputs); sortable
  headers join the tab order (Enter/Space sorts, `aria-sort` tracks);
  `fill-bad` badge text `#fff` → `#1a0404` (~6.4:1 on Loss Red, WCAG AA);
  the title-attribute ledger became a focus-reachable tooltip layer
  (badges / totals values / pills / nav readouts get `data-tip` + composed
  `aria-label`; Escape dismisses; follows badges into open dialogs); SSO
  button-in-anchor replaced with an `a.btn` style; stale readouts print
  `!` so staleness isn't color-only; `<thead>` on every table.
- **Narrow viewports** (windowed-EVE scene): `.tablewrap` on the six bare
  tables; nav sheds the wordmark subtitle ≤1100px and wraps ≤900px; the
  collapsed settings grid uses `minmax(0, 1fr)` so the class table can't
  prop the page open (found live at 860px); blacklist checks single-column
  ≤700px.
- **Polish**: `fonts.gstatic.com` preconnect; type drift folded to .75rem
  (`.footnote` class replaces inline font-sizes); `td.end` replaces inline
  `text-align`; pipeline delete now confirms, naming the profit-history
  loss. DESIGN.md badge-literal line updated to match.

Tests unchanged at 262; verified in-browser (desktop + 860px) across
every page. Template-macro dedup (job/profit tables duplicated across
run/planning views) noted as a follow-up, not done here.

### v1.16 (2026-08-27): Runs lifecycle, first-run onboarding, deficit ledger

Two UI passes. First: native number-input spinners hidden
app-wide; every page caption and section sub-header rewritten in plain
second person (fee rates moved into the "How this is computed"
disclosures); the one-off-builds disclosure dropped from Pipelines and its
intro corrected (final products: subcap/capital hulls, Upwell structures,
Standup rigs/modules); a **Corporation pool** table under Character pool
on the dashboard (`esi_corp` count flags).

Second, a critique (30/40) + audit (14/20) driven pass:

- **Runs lifecycle**: a non-complete run with any newer run behind it is
  derived **superseded** (never stored); `/runs` defaults to newest
  planned + completed with a show-all toggle (`?all=1`); per-row
  **discard** for never-executed runs (`/runs/<id>/delete` hard-rejects
  completed runs); superseded badges on the dashboard list and all three
  run pageheads. **Since the user's ruling of 2026-10-24** the list's
  Buy total is the OPENING plan's figure (`index_run.opening_buy_total_isk`,
  §6 — frozen when the run was first planned, where the run's own pages
  keep the current plan's, which shrinks as bought stock lands; a run
  opened before the column shows the live sum badged `latest`), and every
  row carries **Revenue** and **Profit** per cycle: an executed run's are
  its Profit tab's cycle totals (`web._profit_cards` → `costing.cycle_totals`:
  net proceeds at today's quotes after sell fees for the Profit tab's
  units — the hulls ESI shows installed where the logged pulls cover the
  cycle, else the plan's started figure, the tooltip saying which — and
  that less the lagged chain cost; an `N unquoted` badge where finals
  have no quote; "Revenue" here is the Profit tab's *Net proceeds /
  cycle*, not the Ledger's gross revenue), the open run's the
  today's-prices what-if Planning → Profit shows (`web._whatif_cards`,
  badged `est.`; a dash until the game data and an active pipeline
  exist), a superseded plan's a dash, as is an executed run with no
  attributable pipeline and a run whose costing raised (logged; the
  list never fails as a whole — the `_run_purchase_records` precedent).
  Computed live on each load — 0.4 s per executed run on the user's 43
  pipelines.
- **Plan↔Chain bridge**: item names on the run Plan tab open one shared
  deficit dialog rendering the engine's real per-kind equation —
  intermediates: target + planned draw (recovered from the deficit
  identity, since the second sizing pass re-sizes against actual draw) −
  on hand − in jobs; raws: consumption + margin − stock; finals: always
  the full cycle — plus the plan's answer and a "view in chain →" link to
  the `:target`-highlighted chain row (`id="item-<type_id>"`).
- **First-run onboarding**: a fresh database no longer 500s anywhere —
  `sde_ready()` guards on every route/POST touching `ref_*`, graceful
  `Refdata.sde_build()`, SSO-credentials RuntimeError → flash. Six-step
  dashboard checklist (SDE import command, EVE dev app +
  `esi configure`, SSO, ESI update, pipelines, prices) with live-derived
  states, `aria-current`, text done-badges, dismiss (localStorage) and a
  Settings **First-run setup** reopen button (`/?setup=1`); disabled
  action buttons explain their prerequisites.
- **Hardening**: one staleness threshold (24h) shared by nav and
  dashboard pills via the `|stale` filter (nav readout PX → Prices);
  "Clear all pipelines" confirms; "Mark executed" restates the buy total;
  inline qty/BPC edits save via fetch (scroll/sort preserved, green
  2px-underline flash + aria-live "saved", full-submit fallback).
- **Audit fixes**: nav wraps ≤1100px (no body h-scroll at 901–1010px);
  `layoutAligned()` keeps natural table width ≤1100px so badge columns
  never crush (wrapper scrolls) and batches reads before writes; profit
  breakdowns render into inert `<template>`s cloned into ONE shared
  dialog (planning live DOM −97%: 9,395 → 297 nodes); `sortBy`
  precomputes keys; sortable headers became real buttons (aria-hidden
  chevrons); multibuy textareas named; tooltips hoverable (1.4.13);
  `color-scheme: dark`; yes/no text behind ✓/— cells; affordance strokes
  raised to Slate Dim (≥3:1).
- **Template dedup** (the v1.15 follow-up): `_macros.html`
  (venue/shallow/item-cell/job-table, `plan_time`/`execution` flags —
  fixing the "at plan time" drift on the live Planning view),
  `_run_subnav.html`, `_profit_cards.html` (run Profit gains the missing
  unpriced badge; clamped/capacity/low-stock/no-price badges gain their
  ledger titles). DESIGN.md updated with the nine new components, tip
  shadow, and the sanctioned-literal ledger.

Tests 262 → 281 (`tests/test_onboarding.py`: fresh temp-DB walk of every
page and pre-SDE action). Verified live throughout (desktop + 960/800px);
adversarial verification workflows caught and fixed the fresh-install
crashes and the non-summing deficit equation before ship.

### v1.17 (2026-08-28): Audit-fix pass — the 2026-08-27 review implemented

The full-scope 2026-08-27 review (9 section reviewers + adversarial
verification, 40 confirmed findings, artifact on file) implemented in one
pass. An adversarial review of the fix diff itself then caught 8
regressions in the fixes — notably the steady-state seeding interaction
below — all fixed before commit.

- **Engine math**: `_planned_consumption` divmod-splits runs across jobs
  (the old floor division dropped `runs % jobs` whole runs of material
  demand for finals and exact-quantity ships whose last job runs short —
  the review's one systemic numeric bug, found by five reviewers
  independently); base-qty-1 materials floored at 1 unit/run via a shared
  `industry.unit_quantity` in both chain-cost walkers (a qty-1 input was
  charged ~0.85/run, inflating build savings ≈4.8% on a Neurolink
  Protection Cell); buffered-target ceil guarded against float noise
  (100 × 1.1 → 110, not 111); BOM cycle demotion contained to true SCC
  members (iterative Tarjan — an acyclic descendant under a cycle stays
  buildable); MILP call gained a 60s time limit; `reprocess_unrefined`
  conserves ISK when recovered credit exceeds consumed cost; the
  feedback-pass reset no longer orphans alchemy JIT raw rows;
  `current_hull_cost` exempts ALL active pipelines' finals from the
  blacklist, matching Phase 2.
- **Rulings (2026-08-27, now in the Decision Log)**: dual-role finals net
  their cross-pipeline component share against stock (requested share
  keeps the exact ignore-stock rule; `PlanItem.requested_qty` carries the
  split; steady-state drafts seed finals at ZERO stock so the netting
  stays a no-op there — the diff review caught the seed cancelling the
  component share and understating the whole subtree); the Profit card
  stays at requested scale while the Slot Planner keeps the v1.13 built
  scale, documented at the `hulls_per_cycle` site.
- **ESI/market**: SSO redirect derived from the live host (login no
  longer dead-ends off port 5000 or via 127.0.0.1); denied-structure 403s
  re-probe after 24h instead of caching NULL forever (stock at a
  since-granted structure heals); Asset Safety Wrap contents excluded
  from stock; `X-Pages` parsed via `_int_header`; one bad type no longer
  aborts the whole price refresh; a mid-pull 404 keeps collected pages; a
  revoked refresh token raises a clear re-auth error the refresh route
  flashes without the "try again" tail.
- **Web/Flask**: `before_request` Origin/Host guard (cross-site drive-by
  POSTs and DNS rebinding blocked); `debug` gated behind `MAGOO_DEBUG`
  (the shipped launcher serves plain 500s; NOTE: the dev auto-reloader
  now needs `MAGOO_DEBUG=1`); numeric form fields validated with locale
  commas — the settings POST flashes the offending field, inline saves
  return 422 so a bad value shows a red underline instead of a false
  "saved" tick; run complete AND reopen refuse mid-history splices that
  would silently reprice later runs' lagged costs (reopen newest-first),
  and 404 on unknown ids; "database is locked" during an import flashes
  guidance instead of a raw 500; the WAL is checkpointed at teardown with
  a 100ms budget (OneDrive torn-sync mitigation); `run_detail` split into
  five helpers with `_buy_context` shared into `_planning_context`
  (ending the documented mirroring burden); deficit-dialog raw ledger
  sums on pre-JIT runs 8–11, the finals branch renders a netted ledger
  for dual-role finals, the alchemy panel shows the engine's persisted
  per-job-floored output, and the Chain caption states the post-v1.11
  deficit rule.
- **Store/SDE**: migration failures surface (only known-idempotent
  errors swallowed); `Settings` built by keyword from column names (no
  positional transposition); SDE import streams each dataset (~300MB
  transient peak removed, CRC verification preserved); two unused
  indexes, the banned `canFitShipGroup` constants, and the dead
  `filter_matches`/`attribute_default` machinery deleted with their
  misleading comments corrected.

Tests 281 → 308: request-level run-lifecycle coverage via a
`seeded_client` fixture (production SDE attached read-only; the raw-SQL
completion shim's `actual_start` drift is gone), a base-quantity EIV
golden with non-uniform adjusted prices, buffer monotonicity as a real
all-items property, OAuth token-layer tests, and a regression test
pinning each math fix. Verified live (dashboard, run 58 Plan/Chain,
pipelines inline-save 422 path). One refuted finding recorded to prevent
re-litigation: checked-in SDE parse fixtures stay rejected per the
live-SDE-anchor decision.

### v1.18 (2026-08-28): Sizing feedback loop iterated to convergence

Run 59 broke the 2026-08-21 one-pass assumption: heavy multi-tier
catch-up grew the depth-2 consumers' builds in the correction pass, and
their depth-3/4 suppliers — sized against the pre-correction draw —
ended below one cycle's stock (six truthful-but-closable low-stock
flags), while capacity-starved buy flips were priced off the same stale
draw. `plan_index_run` now repeats the correct-and-re-run cycle until
deficits stop moving, capped at max buildable depth + 1 passes (§7):
strict BOM depth layering propagates a correction one tier per pass, and
the cap doubles as the guard where slot contention has no fixed point
(the final allocation stands; its flags stay truthful). At convergence
the persisted deficit satisfies its defining identity against the final
draw, so the run page's deficit dialog inverts it exactly.

Verified on production state read-only: flags 6 → 0, four allocation
passes, 0.03 s plan; a 20-cycle execution simulation (runs 61–80 on a
database copy, adversarially reviewed harness) showed zero low-stock /
capacity / unmet flags with steady state at ~525–540/540 reaction slots
— the reaction pool is the line's standing bottleneck. Adversarial
review of the diff: engine findings refuted, three minor spec/test
findings fixed pre-commit. Tests 308 → 311 (multi-tier catch-up
regression, capacity-starved buy convergence with a strict pass bound,
forced cap-exit termination).

### v1.19 (2026-08-29): Dashboard game-data download button

First-run setup step 1 traded its CLI instruction for a ↓ Download game
data button: `run_import` gained a progress callback (CLI prints
unchanged), a daemon-thread `ImportJob` runs one import per process,
and the dashboard drives it via `POST /sde/import` plus a deliberately
DB-free `GET /sde/status` (the app's first JSON endpoint) polled at 1s
into a determinate bar + mono readout (the Game-Data Progress
component). Success self-reloads with the milestone announced across
the reload (sessionStorage handoff); an idle status met mid-poll — the
app restarted and lost the in-memory job — reads "download stopped",
never "up to date". `ensure_schema` now runs once per app per DB path
under a lock, so pages keep serving WAL reads while the import
transaction holds the write lock (probed live: ≤0.36 s mid-import) and
the fresh-install first-request "database is locked" race is gone.
Download temps are per-PID with a tolerant rename (the CLI and the
button may race the same build); a `Thread.start` failure reports error
instead of wedging "running". Pre-SDE flashes and reasons all point at
the button; a stored checklist dismissal is ignored until game data
exists. Adversarial review (5 lenses, 3 refuters per finding): 11
confirmed findings fixed pre-commit, including the `[hidden]` idle-row
leak. Verified live end to end on a fresh scratch DB with a real 99 MB
CCP pull of build 3484357. Tests 311 → 327.

### v1.21 (2026-08-30): Packaged as a desktop application

Magoo became something a player downloads and double-clicks: a PyInstaller
onedir build wrapped in an Inno Setup per-user installer (`{autopf}`,
`PrivilegesRequired=lowest`, so no UAC prompt) and a portable zip, both from
one tree via `packaging/build.ps1`. `magoo/desktop.py` starts waitress on a
background thread, waits for a new DB-free `GET /magoo/health`, then opens an
Edge WebView2 window through pywebview; a second launch probes that endpoint
and opens another window rather than racing for the port or running a second
server against the same database. Every failure degrades to "open it in your
browser instead" — WebView2 is checked in the registry AND guarded at window
creation, because a missing runtime crashes rather than degrading.

Four defects that only exist in a frozen build, none visible from a checkout:
a `--windowed` build leaves `sys.stdout` as None, so the SDE worker's
progress `print()` would have killed the v1.19 download button on every
install (now `magoo/logsetup.py`, logging to `<data>/logs/magoo.log`, with
`ensure_std_streams` making stray prints harmless); `_persistent_secret`
wrote unguarded from inside `create_app()`, so an unwritable directory killed
startup before any route existed, with no console to say why; `SDE_CACHE_DIR`
and `DB_PATH` derive from `DATA_DIR` at import, so relocating `DATA_DIR`
alone would still have written the 99 MB SDE zip into a read-only install
directory; and the PKCE verifier lived in the Flask session cookie, which
cannot survive a login that finishes in a different browser. User data now
resolves once in `config`: `MAGOO_DATA_DIR`, else a portable marker beside
the exe, else `%LOCALAPPDATA%\Magoo` when frozen, else the checkout's `data/`
unchanged — the last branch is what keeps the test suite reading the
developer's real database.

SSO became a true public client. The application's client id ships in
`config.ESI_CLIENT_ID` (CCP documents it as public; PKCE exists so a native
app can ship without a secret) and the confidential branch is gone entirely —
`_token_request` always sends `client_id` in the body, `save_credentials` and
the `configure`/`login` CLI commands are retired, and any stored secret is
wiped from existing databases on upgrade. Nobody registers a developer
application any more, so first-run setup lost a step (six to five) and
mentions no terminal command at all — which was mandatory, since the retired
CLI was the only way to enter a client id and a packaged build has no
`python`. Login now opens the user's real browser per RFC 8252, the verifier
lives server-side in `web.LoginBroker` keyed by state, and the window learns
the outcome by polling `GET /sso/status`. `redirect_uri` comes from
`config.CALLBACK_URL` instead of the live request host, and the port is
pinned at 8765 everywhere: EVE SSO exact-matches the registered callback, so
a floating port breaks login while everything else keeps working.

Upgrade safety landed before anyone else has data to lose: `PRAGMA
user_version` is stamped after a successful migration and refuses a database
written by a newer build (previously a `no such column` traceback); an
existing database is snapshotted to `backups/magoo-pre-<version>.sqlite`
through SQLite's backup API before its first migration — not a file copy,
since WAL means committed rows can live only in the `-wal` sidecar; and the
Thukker `class_setting` rebuild is now one transaction with recovery for
databases a pre-v1.21 crash left half-rebuilt, where the old code committed
an empty table and silently reseeded the user's facilities to defaults.

Also: a notify-and-link update check reading GitHub's `releases.atom` rather
than the REST API (60 requests/hour is per IP, so a corp behind one gateway
would throttle itself), silent on every failure, with per-version dismiss and
an off switch; a version chip in the nav; and `pyproject.toml`, `LICENSE`
(MIT) and `README.md`, the repository having had no dependency manifest at
all. `Magoo.exe --selftest` proves the frozen build solves a known MILP,
loads its templates, opens its database and can verify a JWT — SciPy reaches
HiGHS through a dynamic import PyInstaller cannot see, so that failure would
otherwise surface the first time a user planned a run. Verified end to end on
the packaged build, including a real migration of the live 65 MB database.
Tests 327 → 356.

### v1.23 (2026-09-01): T2/T3 invention, the BPC stockpile Invention tab, review fixes

Invention became a first-class cost input (the v1.22 work, folded into this
stamp). Each pipeline whose final is invention-capable picks a decryptor —
or none — and, for the 63 multi-source finals (T3 relic tiers, the seven
targets with several T1 sources), the source. The choice is MATERIALISED at
config time: `pipeline.runs_per_bpc` and the T2 blueprint's
`blueprint_setting` ME/TE are written from the invention math, the user's
own runs stashed in `manual_runs_per_bpc`, so the planning path never
learned what invention is. Every planned run persists an
`index_run_invention` VINTAGE — the skill-applied chance, invented stats,
per-attempt input prices and fees — that lag costing replays at the
continuous expectation `1 / (P × runs × portion)`; both profit views carry
invention lines instead of the BPC amortization. The SDE import gained a
`ref_invention` table (activity 8 kept out of `ref_blueprint`, whose
products are blueprint types) and the copying/invention structure
bonuses; Build settings gained Invention Lab and Copy Lab rows with a
job-cost rig. Relics are consumed one per attempt and ride the datacores
tuple; their fee base is 2% of the invented blueprint's product EIV,
pending in-client verification.

The BPC stockpile is then the v1.23 model: two settings, T1 and T2 BPC
Buffer (default 400%, 100–1000%), drive a live **Invention** tab that
sizes copy and invention jobs — at the blueprint's max runs, grouped like
manufacturing jobs — from CURRENT BPC stock (T1 copies as "stack minus the
BPO"), in-flight lab jobs (ESI activities 5 and 8 now credit
`in_progress`; labs still occupy no slot pool) and cached prices, with a
buy list, per-venue Multibuy blocks and the Raw Material Buffer applied
like any other bought input. Index runs keep only the cost vintage.

The UI followed: collapsible sections (open by default, per-page
persistence in localStorage) on Planning, Index Runs and Invention only —
the user declined them elsewhere; every job-table header carries items,
slots and value; structure components are a Manufacturing group rather
than their own section; the run pages show no invention information at
all; the Pipelines page edits runs/ME/TE inline when invention is off and
keeps its scroll position; Settings gained a "Stockpile Buffer" panel and
Title Case labels; destructive actions confirm through one in-app
`<dialog>` — embedded browsers answer `window.confirm()` false instantly,
which had silently cancelled "Mark executed"; run captions are sentences.

An xhigh recall-mode code review of the whole arc (10 finder angles, one
verifier per candidate, a gap sweep) produced 15 verified findings and 9
cleanups, all applied the same day and listed in the decision log. The
ones that changed numbers: a slot-starved invention final now still gets
its vintage row (its executed profit view had fallen back to the ignored
manual bpc figure); `invention_probability` rounds to 12 places and the
engine rounds away float noise before every ceil/floor (7 copies at 7/16
had planned 17 attempts); one `costing.resolve_invention` rule makes a
vanished decryptor STALE everywhere instead of silently "no decryptor";
materialised runs/ME/TE are re-derived after every SDE import; copy jobs
on T2/T3 blueprint originals are no longer read as invention attempts.
Schema 5 drops the never-read `copies_needed`/`attempts` vintage columns.
Tests 356 → 437.

### v1.24 (2026-09-03): portable zip opens its own window — commit 3737cb8

The first release's portable zip opened Magoo in the browser instead of
the WebView2 window. Root cause, from the portable copy's log: Explorer's
Extract All stamps every extracted file with the downloaded zip's Mark of
the Web (`Zone.Identifier`, ZoneId 3), and the .NET Framework refuses to
load pythonnet's `Python.Runtime.dll` from an Internet-zone file, so
pywebview cannot start and `desktop.show_window` takes its browser
fallback. The installer never hit it — Inno Setup writes unmarked files.
`desktop.unblock_bundle()` now deletes that stream from the exe and every
file under `_internal` on launch, before anything imports pythonnet (the
programmatic twin of Properties → Unblock; a no-op outside a frozen
Windows build and on an already-clean tree), and the portable marker
text in the zip explains the extract-everything rule and the manual
Unblock fallback. Also learned this release: Edge's "virus" warning on
`MagooSetup-1.23.0.exe` is Defender's `Trojan:Win32/Wacatac.C!ml`
machine-learning verdict on an unsigned PyInstaller + Inno Setup build
(the self-extracting installer is the shape the model dislikes; the
onedir zip was not flagged), and GitHub's automatic "Source code"
archives sit beside the real assets on the release page. **Decision
(user, 2026-09-03): releases ship ONLY the portable zip from now on** —
the installer is still buildable but is not uploaded. Code signing
remains the durable fix for the reputation warnings. Tests 437 → 439.

### v1.25 (2026-09-06): compressed sourcing, fill pricing for every buy, review fixes — commits d1fbc90, 71d50ff

Every bought input is now priced by walking its stored sell ladders
instead of a single best quote. The price refresh persists the 300
cheapest Jita 4-4 sell orders per market input (`hub_sell_order`, beside
the structure book v1.10 already stored), reports how many inputs got a
ladder, and refetches a quote whose ladder is missing regardless of
cache age; a new sourcing pass (Phase 7.5) fills each buy
cheapest-landed-first across the merged Jita + C-J6 rungs, honouring
each order's minimum volume. A buy that outruns one venue's book splits
across both (`buy_venue = split`; per-venue quantity, blended fill price
and order count persisted; a Multibuy block per venue; the split freight
in the Profit view, whose null-sec share values a split line's structure
part at its structure fill price), and `price_snapshot` becomes the
blended average, so hub × fill + structure × fill (+ unsourced × last
rung) = qty × price. A remainder beyond both stored books is UNSOURCED —
no venue, no Multibuy line, a badge with the unfilled count and the last
rung walked — unless the Jita ladder was cut at its 300 rungs, when the
remainder folds into the Jita quantity at the last rung walked (user
ruling). The Buy list's unit price is the average over the orders
walked, with the per-venue fill ledger in its tooltip. The single
best-price quote still drives the MILP objective, the alchemy
comparison, the Planning tab and the Invention tab, by design; the
2026-08-22 "structure depth rule" and "no order splitting" rules are
struck.

Raw minerals, moon materials and gas can be sourced from their
compressed forms. The SDE import gained `ref_compressible`
(`compressibleTypes`, an optional member so older dumps still import)
and `ref_type.portion_size`; `Refdata.compressed_sources()` derives
every published compressed ore, moon ore and gas with fixed reprocessing
outputs (empty on a pre-v1.25 game-data build — the re-import below
fills it). Settings gained a Compressed Sourcing panel: one toggle per
group (Minerals, Moon Materials, Gas), asserted pure yields for ore and
gas (the user's refinery decides), and an explicit reprocessing tax
taken from every output's value (ore and moon ore only since v1.25.1 —
gas decompression is untaxed). The pass runs a sparse HiGHS LP per
plan over the direct rungs of every demanded raw of the three groups
plus the candidates' own rungs — a candidate qualifies by yielding a
demanded raw of an ENABLED group, and all its outputs then displace
direct purchases, other groups included — rounds to whole batches
(the reprocessing output floored once over the job since v1.25.1),
credits no surplus,
ignores hangar stock of compressed items, and badges a compressed buy
shallow when the LP wanted more than the ladder held. Compressed
purchases are landed like any other buy, a compressed row keeps one
venue (the one holding the larger share, re-filled there) and one
Multibuy line, and an LP solver failure logs a warning and leaves the
direct buys in place. The Buy list, Chain tab, Profit cards and Multibuy
show the compressed share; the Plan tab gained a Compressed sourcing
section with the landed saving and an after-buying reprocess checklist
(quantity, expected outputs, leftovers); realized costing prices a
compressed-covered raw at its blended `effective_unit_cost`. A candidate
competes only once a price refresh has stored its ladder — after an
upgrade, refresh prices before the first plan.

Elsewhere: each invention-capable Pipelines row has a compare button
opening a decryptor / relic-tier vs profit table; the paste help is a
column table with the note that only product and quantity are needed
when a decryptor will be used; interior blank paste columns stay omitted
instead of shifting ME/TE; the Ship Batch Multiple setting is gone
(schema 6 — invention's runs per BPC supersedes it: a sub-capital final
with runs per BPC still rounds to whole copies, one without now builds
its exact requested quantity instead of rounding up to the multiple,
default 8); `FIRST_RUN_PROFILE` seeds a fresh install with the
maintainer's settings (null-sec Sotiyo T2/T2 for every manufacturing
class, Tatara T2/T2 reactions, 0.14% cost index, 540 + 540 slots, an
800 h window, 1% buffer and margin, alchemy on, freight 900/750 ISK/m³,
the maintainer's broker standings and capital rates, the three
compressed toggles on, the Tools category blacklisted) and never
overwrites an existing settings row; each `index_run` records the
freight rates it was planned under and the realized Profit view lands
inbound freight at those rates (live settings only for runs that
predate the column), so editing the freight setting no longer reprices
executed history; an older build opening a database written by a newer
one shows a plain "Magoo cannot continue" page carrying
`ensure_schema`'s message instead of a bare Internal Server Error; the
SDE cache keeps the current build plus one previous; a game-data build
whose tables predate the running version (a v1.24 import lacks
`ref_compressible` and `portion_size`) is detected on the first request
after an update and imported again from the cached archive on its own,
and the dashboard's update check re-imports it too instead of reporting
"already up to date" (`sdeimport.ref_schema_outdated`); the build script
retries the portable zip while Defender or OneDrive still holds the
fresh executable.

A 7-lane correctness review (2026-09-05) produced 33 findings, fixed in
three file-disjoint lanes with one adversarial verifier per finding and
a completeness critic (session record; the commit carries the fixes and
their tests). What changed numbers: `invention_chance` counts only
Science-group skills (group 270 — the Production-group gate skills had
inflated the chance); the feedback loop corrects a dual-role final to
requested + max(0, draw − on hand − in progress) and prorates
intermediate targets by their active consumers' share, so a stage whose
consumers all flipped to buy is no longer bought to a phantom stockpile
(4.8B ISK of Prometium observed on the maintainer's live plan); a cached
Jita quote with no stored ladder competes as an unbounded synthetic
rung, so a structure-only ladder can no longer route a whole buy to a
dearer C-J6 price; a non-sell price source leaves every quote untouched;
reaction formulas' `maxProductionLimit` no longer caps runs (the client
accepts more, user ruling); per-job run caps use the noise-rounded
ceil/floor (a 30-day quotient an ulp above an integer no longer adds a
run); the composite-reaction extra-runs adder in the loop applies only
to composites holding jobs; self-consuming blueprints keep their depth;
low stock is judged against min(merged minimum, prorated target); a NULL
install fee is badged instead of read as zero; a manual BPC cost with no
runs per BPC is no longer charged in full per hull by the Profit views
(`costing._bpc_line` follows the engine and charges nothing without a
divisor); missing invention prices reach the unpriced badge; the shallow
strip badge survives a Jita-only shallow run. The SCC surcharge (4%),
NPC tax (0.25%) and 2% invention fee base are annotated as verified
in-client. One lane's change to sub-capital batching ("the copy defines
the job") was reverted by ruling: whole-copy rounding for T3 hulls
stands, and per-job runs stay capped by the window, the 30-day rule and
the copy. Schema 6 drops `settings.ship_batch_multiple`; schema 7 adds
`hub_sell_order`, the six compressed settings, the compressed row
columns (`compressed_outputs`, `compressed_ladder_units`,
`compressed_fill_orders`, `compressed_covered_qty`,
`compressed_wanted_qty`, `effective_unit_cost`), the per-venue fill
columns (`hub_*`, `structure_*`, `unfilled_qty` / `unfilled_price`),
`index_run.freight_in_isk_per_m3` / `structure_freight_in_isk_per_m3` /
`compressed_saving_isk`, and `min_volume` on both ladder tables;
migrations remain tolerant re-runs. Tests 439 → 532 in d1fbc90, 539
with the re-import fix (new `test_invention_compare`,
`test_compressed`, `test_sourcing`, `test_review_p0`,
`test_sde_outdated`).

### v1.25.1 (2026-09-06): compressed gas fixes — commit 972f454

Two errors kept compressed gas out of every plan. Ruling R3's per-batch
floor (`n × floor(base × yield)`) valued a compressed gas unit — a batch
of one yielding one — at zero output below a 100% yield, so the survival
loop dropped every gas candidate: the maintainer's copy bought all eleven
gases compressed at a 100% yield and none at 95%, and dev run 73 (pre-R3
code) chose Compressed Fullerite-C28 and C60 where run 74 chose nothing
on the same price cache. `batch_output` is now `floor(n × base ×
yield)`, the floor once over the job as the client computes a
reprocessing run (ore differs by at most n − 1 units per output; the
decision log strikes R3). And the reprocessing tax was charged on gas:
the client charges no tax when decompressing gas (user, 2026-09-06), so
`compressed_reprocess_tax` rides ore and moon ore candidates only
(`engine.tax_of`). On the dev data both changes together restore
compressed C28, C60 and C84 at the 95% yield, with or without the tax.
Defaults follow the maintainer's refinery (user, same day): 90.63% ore
yield, 95% gas yield, 4% reprocessing tax — in the Settings defaults,
the schema-7 column defaults (a database migrating later gets them; one
already at schema 7 keeps its values) and `FIRST_RUN_PROFILE`; the
yield inputs step by 0.01 so 90.63 saves. Settings and run-page wording
say the tax is on refined ore only. Tests 539 → 540
(`test_gas_is_decompressed_untaxed_and_floored_once`; the R3 unit test
now asserts the whole-job floor).

### v1.26 (2026-09-06): fill-aware build-vs-buy, per-market pricing basis — commit 593144c

The savings rule judged an intermediate's buy side at the single best
order: one cheap rung flipped the whole cycle quantity to "buy", and a
thin book left units nobody could supply (run 14 on the maintainer's
copy: 1,592 Superconducting Gravimetric Amplifiers bought against 752 on
the market, 840 unsourced and nothing built; Ferrofluid bought in full,
862,200 units, at a blended fill above its chain cost). Phase 5 now
walks each buildable intermediate's merged Jita + structure ladder over
its whole cycle quantity, unit by unit: rungs landing at or below the
vertically-integrated chain cost are bought (`market_buy_qty`), the rest
— dearer rungs and units no market holds — is built, the jobs re-sized
to that part (`_market_split`, `_resize_build`; `_runs_for_units` carries
the whole-copy rounding both paths share). The dearer rungs — and, for
a saturating reaction, the cheap rungs its whole-job clamp declined
(review 2026-12-05) — are the only
purchase fallback a capacity shortfall may take (`market_fallback_qty`);
beyond them the shortfall is unmet — badged '+unmet' on the Chain tab
and counted on the Plan tab. The MILP weight of the built part is its
saving against those dearer rungs; with none (a shallow cheap book) the
built units have no purchase fallback and are allocated ahead of priced
contenders, like an unpriced item. Every unit cheaper on the market
still flips the item to a buy, as the 2026-08-20 rule always did —
judged at the fill over the quantity now. No rung anywhere (no ladder,
no quote): the single-quote figure stands untouched, so the Planning tab
is unchanged. The job table badges '+buy N' on a split row; the Chain
tab's '+buy' tooltip separates market-cheaper units from capacity buys.
The chain cost's own inputs stay at their Phase 1 quotes (documented in
§7). Replayed on the maintainer's copy: Ferrofluid buys 558,658 units
from Jita's rungs at or below its chain cost and the remaining 303,542
come from the alchemy route; Hyperflurite buys 8,543 and builds the
rest; Hydrogen Fuel Block, Dysporite and Fluxed Condensates stay whole
buys — their whole books are cheaper than building.

Pricing basis per market (user request, same day): the High Sec and
Null Sec Trade Hub Pricing panels each gain a Pricing Basis (first
placed under Global; moved into the panels the same day), Ladder
(walk the sell book for the quantity bought — fill pricing, splits,
shallow badges, the rule above; the default), Min Sell Order or Max Buy
Order (any quantity at the best order: `_LadderLookup` stands the market
in as one unbounded synthetic rung, so nothing is ever unfilled and no
order count is shown). The old Price Source select is gone:
`price_source` — the ESI side the hub refresh pulls — is derived on save,
'buy' only under Max Buy Order, and a database with price_source 'buy'
migrates to a 'max_buy' hub basis. The structure refresh caches the best
buy order per wanted type beside the sell ladder (`market_price` source
'structure_buy', `cached_structure_quotes`), and Phase 1's structure
quote follows the basis. The 2026-09-05 C6 guard (no fill pricing off a
buy-side hub) is subsumed: a buy-side hub is its quote, and a structure
ladder can only take units that beat it landed. Schema 8:
`settings.hub_price_basis` / `structure_price_basis`,
`index_run_item.market_buy_qty` / `market_fallback_qty`,
`index_run.hub_price_basis` / `structure_price_basis` (the run's
vintage). Later the same day, before the release asset was replaced:
the two Pricing Basis selects moved into their market panels, and every
Settings panel subtitle, per-setting sub-header and "How X is planned"
help block was rewritten in plain English (short lines; the longer
explanations of Ladder pricing live in a "How the pricing basis works"
help block; the skill fields gained their per-level effects). Tests
540 → 555 (`test_market_split`).

### v1.26.1 (2026-09-07): compressed sourcing re-solves after pinning, partly wanted batches, one badge word each — commit fb65ab7

"One venue per compressed row" (2026-09-05) was applied after the LP:
a chosen type the solver had spread over both markets, or asked more
of than its market held in whole batches, was shrunk to its heavier
market's whole-batch fill and the shortfall fell straight to the raw's
direct buy — the row was badged "cut short" and no other compressed
candidate was asked to cover the gap (user: "does the engine look and
see if there is an alternative source?" — it did not). The pass now
PINS such a type to that market and solves again over the pinned
rungs, so another ore, moon ore or gas — or the direct raw, when
nothing beats it — covers what the pin gave up. The cap is what that
market fills at the wanted quantity (an order whose minimum volume
exceeds a fill's remainder is unfillable there, so a deeper book is no
promise), and pins never loosen, so the loop settles in about a pass
per pinned type; it runs at most max(`config.COMPRESSED_LP_PASSES` =
8, candidate types + 1) passes, after which the last solution stands.
The whole-batch re-fill then shrinks a buy until the market fills all
of it (a smaller fill can run short again on a min-volume order), so
`compressed_wanted_qty` equals the buy on rows planned since unless
the pass cap was hit; the compressed badge's tooltip states the figure
whenever the two differ.

Partly wanted batch (same day, from the pre-release refute lane): the
LP's continuous take of a type was rounded UP to whole batches
unconditionally since v1.25, and the re-solve made the cost visible —
a 0.22-unit gap another ore was asked to cover bought a 300,000 ISK
Spodumain batch to displace 780 ISK of direct Tritanium, and on the
maintainer's copy the re-solve landed 273k ISK worse than the old
shrink for the same reason. The last batch is now bought only when its
landed cost is below what the direct units its wanted fraction would
displace cost (the dearest units of each raw's remaining direct buy at
the LP's coverage, by the merged fill — `displaced_value`); otherwise
the type rounds down and those units stay direct (surplus is worth
nothing, decision 2026-09-05). Replayed on the maintainer's copy (24
compressed rows either way): the six shortfalls are gone (wanted ==
bought on every row), ten types drop a partly wanted last batch, and
against v1.26.0 the compressed saving is 255,979 ISK higher and the
buy list 149,456 ISK cheaper.

Index Runs badges, one word each (user request, same day): `shallow`
had meant three things — a fill-priced remainder no market held, a
single-quote structure buy whose ladder covered only part of it, and a
compressed buy the re-fill had shrunk. Only the first survives, as the
warn *N unsourced* badge (strip count alike; ruling R5's meaning is
unchanged). The single-quote structure case is no badge at all: the
venue cell reads "Jita Z · C-J6 X" and Multibuy splits the same way
(`_buy_context.venue_split` on the run page; `invention_stockpile` on
the Invention tab; the Planning tab has no Multibuy) — the tooltip
says to buy the rest at Jita and that the row's unit price is the
structure's best order for every unit. The third case is rare now
(above) and the compressed tooltip states it. The venue column is
plain muted text throughout — "Jita", "C-J6" and the split read alike,
the reason in the tooltip — and every compressed marker is the one
accent blue (*compressed*, *N via compressed*). `_buy_context` returns
`unsourced` in place of `shallow` / `compressed_shallow`;
`_macros.book_badge` is the one warning; `buys_thin_book` is gone.
Tests 555 → 560 (`test_pinned_type_lets_another_ore_cover_the_rest`,
`test_min_volume_order_caps_the_pin_at_what_fills`,
`test_a_row_the_market_cannot_fill_is_dropped_not_under_costed`,
`test_a_partly_wanted_batch_is_bought_only_when_it_beats_direct`,
`test_thin_structure_book_splits_the_multibuy_like_the_venue_cell`).

### v1.34.0 (2026-12-21): the Special Orders tab — one-off ship orders scheduled into the index runs ahead of the standard lines, with their own cost, profit and build-ahead list — commit 4d82e7a

The user's request of 2026-12-17: large one-off orders for ships (378
hulls across the first three) to be built beside the standard
pipelines, in as few index runs as the chain allows, without the plan
turning into a second buy list. Built on `dev` over 2026-12-17 to
2026-12-21 and tried by the user on copies of production throughout.
§2 feature 22 is the description; §7 "Special orders" the calculation;
§10 the rulings, row by row; §11 "Special orders" the known limits.

**The tab.** An order is opened with a name, a nickname (its short tag
on the run lists) and ONE target index — the index run its hull jobs go
in. Hulls are added afterwards: a hull, an exact quantity, a sale price,
and blueprint figures that are the LINE's own (Runs / BPC, ME, TE, the
Invention choice, BPC cost — a new line starts from what is on record
for the hull's blueprint, else ME 0 / TE 0, and from then on nothing is
read from or written to the Pipelines page). Each line and each order shows
its cost, profit and margin; the header totals all open orders.

**The index runs stay the master list.** The tab issues no instruction
of its own. What an order needs in a run is on that run's Industry Jobs
and Buy lists, on the same rows as standard work, tagged
`order: <nickname>`; with no order due, a run's plan is the standard
plan field for field (pinned by `tests/golden/standard_plans.json`).
Saving an order never re-plans a run, and neither does an ESI update:
the open run takes a change in on ▶ Update stock or Re-Plan @ Today's
$$$, and the tab says while it has not.

**The schedule** (`magoo/orders.py`, a pure scheduler over injected
inputs; `engine.py` feeds and persists it). Every stage starts in the
latest run that still makes the target, one index run of lead per chain
level. Stock is taken only where the date forces it; a pipeline's
working stock an order takes is NOT bought back (user ruling: "treat it
like spinning up"). Spare stock is claimed only within reach of the run
that uses it. An intermediate the market beats landed is bought, as deep
as the order book holds below the build cost. An order's jobs take their
slots before the pipelines' finals and the MILP; the slot pools stay the
configured pools. ↻ Recalculate and every save work the schedule out at
the prices the open run was decided at, so the tab and ▶ Update stock
agree.

**To have ready by index N.** One list for all open orders together:
what could not be started early enough in an index run and stock does
not cover. It is on no run's Buy list — the tab alone asks for it — with
the cost to buy, the cost to build from raw materials, what building
saves in ISK and percent, a Multibuy, and every job building it ahead
takes.

**Whose hulls.** A hull a pipeline also makes counts to the order first
in its target run. An open order's started hulls are its ships — no
stock for any job — until it is marked delivered. Cancelling or deleting
an order moves its started hulls onto the pipelines' books (the Profit
tab's Units and the Index Runs list) and changes no plan; a stage hull —
one built as another hull's input — is counted as far as the run's row
built it, and what a run built as a stage is recorded when the run is
marked executed (`run_stage_built`), so the figure outlives the order.
An order's sale carries no market fees.

**Schema 16, one-way.** New tables `special_order`,
`special_order_line`, `special_order_commitment`,
`index_run_item_order`, `special_order_bpc_default`,
`special_order_prebuild`, `run_opening`, `run_stage_built`; order
columns on `index_run_item`, `index_run` and `settings`. The reference
build gains `ref_type_market_group` (which blueprints are NPC-seeded),
so the game data is re-imported once on the first launch. The ESI
snapshot marks a delivered job's entry in `job_starts`.

**Also.** Destructive buttons ask in an in-page dialog (`data-confirm`,
`dialog#confirm`) instead of the browser's own prompt; the deficit
dialog and the run pages carry the orders' tags and holds.

**Reviews.** One independent review on 2026-12-17 (10 defects) and a
second on 2026-12-18 (45 issues) were fixed over seven rounds; nine
questions (A–I) were put to the user and ruled on 2026-12-20, and one
more on 2026-12-21 (a deleted order's hulls are the pipelines',
delivered or not). The last build went through four further independent
find-and-refute checks, the final two reading "ship". 303 hand-written
mutations of the new code are each caught by a test, and a 20-state
buy-install-execute cycle on a copy of production plans identically
with and without the changes where no order is open.

Tests 1548 → 1915.

### v1.33.0 (2026-12-11): ▶ Update stock and Re-Plan @ Today's $$$ on the open run — its decisions are held until a previewed re-decision; contract sales carry no market fees — commit f389551

Two questions from the user on 2026-12-11, both answered on a copy of
production before anything was built. Why does a run's Profit tab read
so much more margin than the Ledger? And why, "as I purchase stuff
through the month and replan", does the plan "often tell me to buy more
stuff than originally" — "there is a cost when I have to stop my index
run and go buy new materials when I update".

**Contract sales carry no market fees (Ledger; user ruling).** The
Profit tab prices every hull at today's lowest sell order, the Ledger
at what was realized — that is most of the gap, and by design. But the
Ledger also charged an item-exchange contract the market's fee set
(sales tax, broker fee, SCC: 5.87% at the structure rates), which a
contract does not pay. `costing.net_proceeds_at_venue(contract=True)`
now takes only the movement term off a contract's price — the flat
capital cost, or the per-m³ leg for a sub-capital — on the Ledger's
contract rows and on alchemy for-sale releases sold by contract
(Ledger section and a run's Profit tab). On production: 433 B of
contract sales had been charged about 25 B they never paid; the
1-year margin reads 23.4% where it read 20.0%. Retroactive by
construction — nothing fee-derived is stored.

**Two buttons on the open run (user ruling: "Instead of re-plan, make
it update stock. The other button will be Re-Plan @ Todays $$$").**
The buy list grew because every ▶ Re-plan decided the run again at
that day's prices. Measured on production, with the stock held at
2026-11-30 and only the prices moved to 2026-12-11, the re-plan added
7.7 B of purchases and dropped 9.2 B: the for-sale tail went from 46
Unrefined Promethium Mercurite jobs (Mercury) to 48 Unrefined
Ferrofluid (Cadmium), and three reactions flipped build → buy with
their inputs already in the hangar. With the prices held instead, the
137 B list of 2026-11-16 fell to 9.5 B as purchases landed and no line
grew beyond 0.19 B in total.

- **▶ Update stock** (`POST /run`, `mode=stock`) re-plans the open run
  in place against the stored ESI snapshot — it pulls nothing — with
  every decision (build or buy, the slot allocation, the alchemy routes
  and the for-sale tail) taken at the prices the run was last decided
  at, and what is still to buy filled at today's book (Phase 7.5 alone
  reads today's ladders). The prices are one JSON document per run
  (`index_run_price_set`, written inside the plan's own transaction).
- **Re-Plan @ Today's $$$** (`mode=prices`, the route's default) is the
  re-plan as it was, behind a pop-up (`GET /run/preview`, a
  `persist=False` plan that writes nothing): the purchases it would
  add and drop, the decisions that flip with the saving per unit, and
  the for-sale alchemy's worth before and after. Apply, or Keep
  current plan.
- A new run is always decided at today's prices. A run planned before
  this version has no saved prices: its first ▶ Update stock decides at
  that day's and says so.

Rejected on the same replay: treating owned inputs as free when
comparing routes (it would have kept 46 jobs worth 80 M each over 48
worth 120 M — about 2 B forgone, with ~95% of the Mercury coming back
from the reprocess either way), and a percentage switching threshold
(the user judges the trade in the pop-up instead).

**Review 2026-12-11 (one independent reader, four findings, all fixed
before the stamp).** (1) A row the plan splits between the market and
its own jobs was walked again on the SAVED order book, which still
held the cheap rungs the cycle's own purchase had taken — each landed
purchase listed the same units again and cut the jobs, and the row
ended bought outright above its build cost. The decided build now
stands (`Snapshot.decided_splits`, `_market_split`'s cap): a landed
purchase comes off the bought share first, a purchase in transit is
relisted and never built for, and an unchanged ▶ Update stock
reproduces the plan to the unit. (2) The price set was saved after the
plan committed; a failed save left the previous prices on a re-decided
run and the next ▶ Update stock undid it — one transaction now. (3) A
change of compressed-ore sourcing alone read "today's prices change
nothing" in the pop-up; it is counted and said. (4) Wording: the
for-sale stat's dash, and the captions of a run with no saved prices.

**Upgrading.** No migration: the data format stays 15 and
`index_run_price_set` is created on first start, so no pre-upgrade
backup is written and v1.32.0 still opens the database (it ignores the
table). Known limits: §11 "Known limits of ▶ Update stock".

Tests 1520 → 1548: `tests/test_update_stock.py` (25 — the two modes,
the saved set and its identity stamp, split rows landed / in transit /
installed, the one-transaction save, the pop-up and its diff), the
for-sale route held through ▶ Update stock and the alchemy pass's
per-job figures (`tests/test_alchemy_hold_web.py`), and the contract
net at every venue (`tests/test_ledger.py`).

### v1.32.0 (2026-12-06): the Net Worth tab; planning is its own button — an ESI update never re-plans; the 2026-12-05 review's fixes — commit bf032a7

The user asked (2026-12-03) for jEveAssets' net worth graph inside
Magoo, then (2026-12-04) to "decouple the index run update from the ESI
update" and make it "a separate button on the index run page". A
whole-codebase review on 2026-12-05 (ten readers, each finding re-read
by a skeptic: 34 findings, 25 confirmed, 6 plausible, 3 refuted)
followed, and everything that survived was fixed with a regression
test before this stamp.

**Net Worth tab (§2 feature 21; schema 15, one-way).** Every ⟳ Update
from ESI ends by recording one snapshot of every character and
corporation whose **Count net worth** toggle (ESI tab, default on) is
set: wallet, every asset wherever it sits, sell orders, buy-order
escrow, the output of running manufacturing and reaction jobs, the
items inside outstanding contracts and courier collateral. Everything
is valued at **Jita 4-4's cheapest sell** (user ruling: "jita sell for
everything. Not average price"); a type Jita does not sell takes the
structure market's cheapest sell ("Keep the fallback"); unrefined
reaction products and compressed ore, moon ore, ice and gas are valued
at what they refine into at the Settings yields (user ruling
2026-12-05), and only when every output is quoted. A stored quote
prices a type for at most 7 days from its own fetch; after that the
type is listed as unpriced. A snapshot is whole or not written — a
403 is a recorded gap, any other feed or price failure records nothing
— and the capture reuses what the update already pulled: assets, jobs
and wallets from the snapshot step, open orders and contracts from the
Ledger's sales step. An owner switched off is carried forward at its
last value and hidden, so a toggle never draws a cliff. The page: a
uPlot graph (the one sanctioned chart library — DESIGN.md) with one
dot per update, zoom by buttons or Ctrl + wheel, drag to pan and a
readout of every line; the latest snapshot by owner; the 25 largest
holdings; the unpriced list. jEveAssets' `tracker.json` can be
imported by file picker (offered on the tab on first use, then under
Settings › Net Worth) for the owners Magoo knows by name, up to
Magoo's own first snapshot, at jEveAssets' valuation; a re-import that
would write nothing leaves the earlier import in place.

**One view drop-down on the Ledger and Net Worth** — 1 day / 7 days /
30 days / 1 year / All, **1 year the default** (user ruling
2026-12-06) — in place of the Ledger's tabs; the Ledger's 1-day view is
the last 24 hours to the second. Both tabs show ISK at four
significant figures, the full figure on hover.

**Planning is its own button (user ruling 2026-12-04, replacing v1.29
revision 6's R1).** ⟳ Update from ESI pulls the snapshot, sales,
prices and purchases and records net worth; it never calls the engine.
▶ Re-plan run N (▶ Plan index run when none is open) is on the Index
Runs list, the open run's Industry Jobs and Buy tabs and the dashboard,
all drawn by one macro; the pages say when the plan is behind the
newest update, and the update's flash names the button. Between an
update and the next re-plan the Buy tab's Remaining can list units
already in the hangar, and a for-sale hold is created or resized only
at a re-plan (sales still settle on every update). A planning failure
flashes and keeps the previous plan.

**Review 2026-12-05 — what changed in behaviour.** Planner: the
quantity × yield floors share one float guard (a yield such as 0.57
dropped a unit); the alchemy savings comparison skips a route with an
unpriced bought input, as the for-sale route already did; a new run is
refused inside its INSERT while another is open (two Plan presses at
once made two runs); a saturating reaction denied its job may buy the
cheap rungs its whole-job clamp declined. Ledger: an open order past
`issued + duration` is no longer read as a listing, and an ok pull
closes it as expired; a 429 on an orders call stops the remaining
owners of that kind; a spent rate budget is a `partial` family, never
an aborted pull; the all-off note is decided from the toggles; a small
stacked bar no longer takes a negative height. Profit tab: Null Sec
Market Share counts the structure share of a compressed-covered raw's
landed cost (no cost figure moved). Start-up and safety: the
pre-upgrade backup is written to a temp name and renamed, so a failed
backup cannot stand in for a real one; an interrupted SDE download
removes its `.part` file and stale ones are swept; the launcher's
health probe bypasses the system proxy; a damaged `secret_key` is
regenerated; the cross-site POST guard also compares the port; the
update check takes the highest release in the feed and ignores
pre-releases; the ESI update's sales and price guards roll back before
saying "unchanged".

**Upgrading.** The first launch migrates the database from schema 14
to 15 and writes `backups/magoo-pre-1.32.0-s14.sqlite` first; an older
Magoo.exe then refuses the database. The first net worth point appears
after the first ESI update on this build, which also pulls Jita's
whole sell book once (a few hundred requests).

1520 tests.

### v1.31.0 (2026-10-31): Alchemy for Profit — a per-route Never-run grid, a profit tail over the spare reaction slots, and a for-sale hold anchored to ESI installs and settled by observed sales; the Ledger and the Profit tab book what it earned — commit d2e214f

The user asked (2026-10-30) to "fill any empty slots with alchemy runs
ranked via profit selling the intermediates in jita", and the next day
ruled how the planner must treat the pile those jobs make: "the sell in
jita quantities need to not be included" in stock, and the hold "should
only last for the index run it was built on plus one more" (§10, rulings
(a)–(h)). Two adversarial review rounds the same day — 133 confirmed
findings on the first build, after which the hold was REBUILT anchored to
the ESI job record, then 40 fresh findings on the rebuilt tree, all fixed
or written down as §11 limits (6)–(11); the 35 the credit limit left
unverified were re-checked by hand before this stamp (3 small fixes).

**Alchemy for Profit (§2 feature 10, §7 Phase 6.5).** With Enable
Alchemy on, a tail at the end of the alchemy pass fills the reaction
slots the direct jobs and the savings moves leave — less this cycle's
still-running reaction jobs (ruling (a)) — with unrefined reactions
whose composite sells in Jita (hub quote at the pricing basis, net of
sales tax, broker fee, SCC and outbound freight) for more than the
route costs (inputs landed plus the job fee, less the recovered inputs'
credit), most profitable per slot first, under the shared per-type cap
(the tail counts the formula's jobs installed this cycle). A route whose
unrefined product or composite sits on the new **Never run** grid
(`alchemy_blacklist`) runs for neither savings nor profit; a route with
an unpriced bought input is skipped until a price refresh. The for-sale
rows carry the net and route cost they were judged against; the route
cost is re-stamped at the fill-priced purchases (ruling (f)), a
compressed-covered input counting as bought, and a fill-priced cost is
kept across a re-plan that buys nothing of the route. The install check
rations for-sale runs last, over what the chain leaves, with the
intermediates' hand-back (ruling (g)); a full pool drops them first.

**The for-sale hold (`magoo/holds.py`).** One `alchemy_hold` row per
(run, composite) stores ANCHORS only — the plan's proposal, the route
cost, `anchored_at`, the baseline and chain units, the yield; what is
installed, delivered, in flight, hidden and live is derived at read time
from `industry_job` (now with `end_date`, `completed_date`, `seen_at`),
`index_run` and the release rows. A formula job started at or before the
anchor is the chain's; one started after it belongs to the plan and
freezes the row; the first savings-share units are the chain's and the
rest the hold's for-sale jobs. A hold is live while its for-sale jobs run
and until the second Mark executed after they deliver (ruling (b)); the
unsold remainder then returns to stock (ruling (c)). Planning hides a
live hold's remaining units from the composite's stock — the formula's
unrefined pool first, then the hangar — less the units already listed on
the market or in outstanding contracts, attributed by issue date to the
holds whose life contains it. An executed run whose window no pull
reaches into stands at the plan's figure, badged, until the next update.
A running job the latest pull no longer reports, past its timer end,
counts as delivered at that end.

**Settlement and the pages.** `ledger.settle_alchemy_holds` (one BEGIN
IMMEDIATE; after the sales pull, before a plan, Mark executed and Mark
sold) matches wallet sells and finished item-exchange contracts to the
delivered holds oldest first, in the order the units left the hangar (a
contract by its issue date), each hold taking at most its room; a split
contract is priced pro rata; an expired hold keeps taking late-pulled
sales while the run after the one that ended it is the newest executed.
Mark sold / undo on the run page, with an optional price (ruling (d)),
read and write under the same lock. Mark executed refuses an executed or
non-newest run, Reopen refuses while a newer planned run exists, Discard
refuses a run whose hold shows installs or releases. The run page's Sell
in Jita panel, For sale stat and Total, the Stockpile tab's held
annotations, the Profit tab's Alchemy for sale table (Planned = Sold + By
hand + Still held; a missing quote never reads as a loss), the Ledger's
Alchemy sales and Still held tables, and the Index Runs list's revenue
and profit estimate (with an "alchemy failed" badge) show the hold.

Schema 14 (one-way: v1.30.0 refuses a migrated database; the pre-upgrade
backup lands as `magoo-pre-1.31.0-s13.sqlite` — the snapshot now carries
the source schema, so an unstamped second migration under one version
gets its own rollback point). No new ESI scopes. 1354 tests (178 new:
`test_alchemy_profit.py`, `test_alchemy_profit_web.py`,
`test_alchemy_hold.py`, `test_alchemy_hold_ledger.py`,
`test_alchemy_hold_web.py`). Known limits (§11 (6)–(11)): courier
contracts' items are never fetched; a contract bundling a final with
held composites is "mixed" for the finals' Ledger; an uncovered executed
window misses a for-sale job installed after the last pull until the
next update; a hold on a pipeline's final, a want-to-buy contract we
accept, and the pile sold unrefined release only by Mark sold.

### v1.30.0 (2026-10-24): the Profit tab counts the hulls ESI shows installed; the Index Runs list carries the opening Buy total, revenue and profit per run — commit 5e726d2 (stamped v1.29.1 as 7b3df6e, re-stamped v1.30.0 as dc9a0be: a one-way schema takes a minor bump, as v1.28.0 and v1.29.0 did; then the pre-release fixes commit — the Mark executed flash, a log message, DESIGN.md, a coverage note)

The user, material-limited on a cycle, found the executed run's Profit
tab still counting the plan's full job list — the install check counted
the plan's own buys as available, so every listed job counted as started
whether or not it was installed. Two rulings the same day (§10), each
built with a multi-lens workflow review and adversarial verification of
every finding.

**Units are the jobs actually installed.** `industry_job` (schema 13)
keeps every manufacturing / reaction job ESI reports, every status,
upserted on each ESI update and never pruned (ESI forgets a job 90 days
after it completes); `industry_job_pull` logs each pull, and
`store.jobs_covered` chains the pulls' 90-day reaches over a run's
buying window to say whether the record can speak for it.
`costing.hull_cost` counts an executed run's hulls as the final jobs ESI
shows started inside that window — pro rata where another pipeline
shares the final, not capped at the plan — and keeps the plan's started
figure only where the pulls do not cover the cycle (`hulls_from_esi`).
The Profit tab badges `short` where fewer were installed than planned,
shows the plan's count on hover (also where more), says the figure is as
of the last ESI update, and its "How this is computed" note names the
figure's source; Mark executed's flash names the as-of. The two
Profit-tab known limits of 2026-09-29 — a late install counting on both
executed runs, a slot-limited final's relisted rest counting as started
— are resolved; the relisting itself stands (§11).

**The Index Runs list.** Buy total is what the plan asked for when the
run was first planned (`index_run.opening_buy_total_isk` /
`opening_buys_unpriced`, stamped by the engine's INSERT only, never by
the in-place re-plan; runs opened before show the live sum badged
`latest`); Revenue and Profit per cycle on every row — an executed run's
from its Profit tab's cards (`web._profit_cards`, factored out of the
tab's route), the open run's from Planning → Profit's what-if
(`web._whatif_cards`, badged `est.`), a dash with the reason on hover
for a superseded plan, a run with nothing attributable and a run whose
costing raised (logged; the list never fails as a whole).

Schema 13 (one-way: v1.29.0 refuses a migrated database; the pre-upgrade
backup lands as `magoo-pre-1.30.0.sqlite`). The job record fills on the
first ⟳ Update from ESI after the upgrade — until then an executed run
keeps the plan's figure and says so. 1175 tests.

### v1.29.0 (2026-09-29): the Buy tab — purchases recorded from ESI, realized cost at what was paid, one live run per buying cycle — commits 7d90d52, 5ef09b8

The user buys in bulk and beats the plan's prices — Jita buy orders
delivered to C-J6, split fills, contracts of mixed compressed ore — and
asked for realized cost to be what was paid and for the buy list to stay
true as stock arrives from purchases, mining and refining without anyone
re-entering it. Eight design revisions over 2026-09-23 → 29, each with a
contract review, a multi-lens review and adversarial verification; the
rulings are in §10.

**The Buy tab.** Each run has four tabs — Industry Jobs | Buy | Stockpile
| Profit — and buying lives only on Buy. Its strip reads Required · On
Hand · Remaining · Purchased; below it **Multibuy All** (the plan's
sell-ladder buy, one Jita block and one structure-market block with the
compressed ore lines and the reprocess checklist) and **Input Materials**,
the rows grouped Minerals, Moon Materials, Gas, Planetary Industry, Fuel
Blocks, then EVE groups, collapsed by default with subtotals in each
header and one plain Multibuy list per group at Remaining. A raw group
lists the end-result raws only; an ore the plan chose is a line in
Multibuy All, not a row. Per row: Required (the cycle's plan need), On
Hand (hangar + in-progress output + hangar compressed ore as the raws it
yields), Remaining (the fresh plan's buy; purchases are never subtracted
from it — the pull and the re-plan happen in the same update), Purchased
(this cycle's units and average landed price, sources in the tooltip),
Ladder and Δ. A Purchases section lists what ESI delivered and why any
record was not costed.

**Purchases from ESI, never by hand.** The Ledger pull keeps wallet buys
and the item exchanges the pool accepted (`buy_transaction`,
`buy_contract`, `buy_contract_item`; per-owner *Count buys* on the ESI
tab; wallet cursors reset once so the first pull recovers the buys
earlier builds dropped). `buying.assign_purchases` files each purchase
under its buying cycle — the previous execution to this execution, the
open run's window open-ended — as `run_purchase` lines. A multi-item
contract is spread over its items by scaling each Jita sell price
(adjusted-price fallback; blueprint copies unpriced; `k` frozen). A
compressed ore the plan did not choose is converted, in whole batches
at the asserted yields, into mineral lines carrying the back-calculated
landed cost (order price + freight + the refining tax on ore). Freight
follows the purchase location: Jita 4-4 at the Jita rate, the structure
market at its rate, anywhere else at the new *Default inbound freight*
setting. Internal transfers, swaps and couriers are never purchases.

**Realized cost is what was paid.** `costing._run_snapshot` lets a run's
purchase lines win over its price snapshot: the units a cycle consumes
at the quantity-weighted average of the lines (pro rata, not FIFO;
over-bought units carry no cost), the rest at the plan's snapshot; an
ore the plan chose re-blends into the raws it covers through persisted
allocation shares (`compressed_alloc`, `compressed_landed_isk`,
`compressed_tax_isk`, `direct_landed_isk`), and a covered raw bought
direct displaces the ore's share. With no purchase lines every number is
bit-identical to before (tested).

**One live run per buying cycle.** The open run is re-planned in place
on every successful ESI update and by ▶ Plan while it is open (same run
number, `planned_start` from the snapshot, `opened_at` at the click); a
new run number starts only after Mark executed. Slot pools are always
the configured pools. Hangar compressed ore / moon ore / gas counts as
the raws it yields (`on_hand_from_ore_qty`). Final jobs started inside
the current buying cycle are this cycle's wave and the plan sizes the
rest (`installed_qty`, `wave_qty`; ESI records each job's start and
units, completed jobs included), so a re-plan after the installs never
doubles the cycle.

**Pre-release lanes** (engine refute with random books, upgrade replay of
the real schema-11 backup against the old code, UI/docs) confirmed 13
findings, all fixed in 5ef09b8: the covered-raw purchase delta, the new
run's plan cut, the legacy stale-plan wording, docs. Schema 12 is one-way
(the pre-upgrade backup is keyed on the version — stamp before the
production database is opened). Tests 703 → 1145.

### v1.28.0 (2026-09-11): the install check — verify every planned job against real stock, ration what is short, and spend the slots and ISK that frees — commit 26c7d71

The user asked the question the planner had never answered: "verify
current inventory (on hand + in production) vs what the plan needs to
install all manufacturing jobs. If deficiencies occur, prioritize the
highest return final products. For intermediates, prioritize keeping the
proper proportions."

**Phase 7.6, the install check.** Every row holding jobs is checked
against what is actually there — stock on hand + in-flight output + this
cycle's buys, less units no market could supply. Where an input is
short, finals claim it first by return on cost (net proceeds after sell
fees over chain cost, capital hulls quoted at the structure market) and
intermediates that share it install the same share of their plan
(max-min fair). The packing mirrors Phase 7 exactly, so what the page
tells you to install is what the game will accept. The Plan tab's job
tables now show the jobs to run NOW, with the plan's own figures in the
tooltips, and a collapsible *short on stock* panel names each short
input, its availability and the jobs it holds back.

**Phase 3.5, cycle need at the jobs' own rounding.** Targets were the
merged BOM figure, which a line stocked to target still fell 1-3 % short
of, because six one-run capital jobs each round up and reactions run
full windows. The target is now the packed draw, so a line stocked at
target installs every planned job. The simulation reaches zero shortfall
from the fourth cycle instead of never.

**Phase 6, the stock-aware backfill.** A job stock cannot feed holds no
slot in practice, so its slot goes — in savings order — to a contender
whose inputs ARE there. The starved job stays in the plan and waits, so
a pool's planned jobs may exceed it while its startable jobs never do.

**Phase 6.5, alchemy earns its slots.** Alchemy now runs in the slots
those unstartable jobs leave, and competes with the BUY price for
composites the plan means to purchase rather than only with a build it
already lost — the blind spot found in the 2026-09-07 audit. Candidates
rank by ISK saved per slot consumed.

**The Ledger stops re-costing history.** Each sale keeps the basis of the
latest *priced* run executed before it, so executing a new run never
changes what an old sale cost. A run planned before any price pull sets
no basis and is passed over. The executed run's Profit tab counts the
hulls the cycle actually started.

Schema 10 and 11: eight `install_*` columns and `cycle_need_qty` on
`index_run_item`; the slot pools a run was planned against on
`index_run`. **An installed v1.27.0 or earlier will refuse the database
once this release migrates it** — hence the minor bump.

Four adversarial review workflows ran over this work (roughly 400 agents
across install check, cost vintages, backfill and a full-tree pass),
plus the three-lane pre-release check; every confirmed finding was fixed
and guarded by a test proved with mutation. 695 tests.

### v1.28.1 (2026-09-12): alchemy fills the slots stuck jobs leave, replaces split-row purchases without starving this cycle, built fuel is bought just in time; the Ledger shows unrealized revenue — commit fa01764

The user asked why run 19 left reaction slots idle: 540 planned, 461
able to start, 79 blocked by short intermediates while the pipeline
fills. Replaying the plan on a backup copy of the production database
showed the cause.

**Spare slots never depend on the pool being full on paper.** Phase 6.5
counted `slots − startable direct jobs` only when every slot was
allocated on paper; otherwise `slots − allocated`. Run 19 planned 523 of
540, so alchemy saw 17 spare while 96 were free. It now always counts
the startable jobs; the fuel check and "drop the composite's own stuck
job first" apply to every pool. Replayed: 540 of 540 reaction jobs start.

**The bought share of a split row is an alchemy candidate.** A row that
builds and buys (Ferrofluid: 4 jobs + 903,200 bought at 30.1k against a
17.3k route) was only offered the swap. Each composite now offers a swap
move (against the direct build) and a buy move (against the landed
price), ranked together by ISK saved per net slot. Output aimed at the
market-beaten share is `alchemy_buy_qty` and is credited there only —
crediting it against the build shortfall too under-bought the shortfall.

**Timing guard.** Purchases arrive now, alchemy output at the end of the
cycle after a reprocess, and the install check counts only the purchase.
A move may shrink a purchase only while it still covers this cycle's
startable consumers' draw beyond stock — the slot backfill's rule. In
steady state stock covers the draw and the guard is moot.

**Built fuel blocks are bought just in time — direct reactions first.**
The user asked for alchemy to buy fuel when stock ran low. Buying for
alchemy alone let the install check share that fuel with fuel-starved
direct reactions, so most alchemy jobs still could not start; the user
chose to buy the shortfall for every reaction. A priced fuel block the
chain builds is unlimited at allocation time and Phase 7 buys exactly
draw − stock − in flight − its other buys. A blacklisted fuel block was
already bought for every job.

**Ledger: Unrealized revenue.** The header stat was unrealized profit
(net of fees, minus cost basis, coloured). The user ruled it should be
unrealized revenue: listed price × units for open sell orders and
outstanding contracts, gross like Revenue, every product, plain.

A pre-release review (an adversarial engine lane with ~1,850 guard runs
and ~300 randomized plans; a docs/UI lane) found one engine defect — a
swap handed back a whole job's fuel for a fuel-limited item, planning
alchemy on fuel that was never freed — and eleven stale statements: the
Settings alchemy help, run-page Alchemy savings measured against the
direct cost for routes that replaced a purchase, a quantity popup that
called alchemy-covered units unmet, Plan/Chain tooltips, PROJECT.md
passages. All fixed; nine behaviour changes each proved by a mutation its
test catches. Known gaps: the fuel buy ignores a thin fuel ladder (the
sourcing pass flags it unsourced), and the Chain tab's capacity split on
a split row does not see the replaced share (not persisted). 703 tests.

### v1.27.0 (2026-09-08): the Ledger tab — sales of pipeline finals from ESI, net income by venue, unrealized profit, charts, Top 10s; the ESI update pulls sales and refreshes prices — commits 2ee1aa7, 04b699a

The user asked for a live ledger of what the pipeline finals sold for:
revenue, estimated profit and units sold, Top 10 by margin, quantity and
profit, and graphs — read from contract history, market orders and wallet
transactions, costed from the latest executed run. Scoping rulings
(2026-09-07): issuer-side item-exchange contracts AND sell orders + wallet
sale transactions; corporations and characters, each behind a **Count
sales** toggle on the ESI tab (default on, honoured at read time too);
pipeline finals only, active or not; the pull folded into "⟳ Update from
ESI" (no polling). The design came out of a read-only panel (three
independent designs, two judges, a synthesis, three adversarial critiques
— 39 issues — a revision and a completeness pass); the implementation
then went through an adversarial review (33 findings, all fixed — among
them an empty-wallet cursor that would have silently lost history, a
429 inside contract-item fetches charged as a failed attempt, and a test
that wrote its junk backup into `data/backups`) and a second check of the
venue rule (8 more).

**The pull** (`ledger.pull_sales`, schema 9: `sale_transaction`,
`sale_order`, `sale_contract`, `sale_contract_item`, `sales_pull`) is the
second, independently guarded step of `POST /esi/refresh`, after
`save_esi_snapshot` has committed: for every enabled owner, SELL orders
(open + 90-day history), wallet SALE transactions (corporations per
division 1–7) and ISSUED contracts with their items are persisted under
their global ESI ids — every type, sell side only, never deleted, so the
record outlives ESI's 30- and 90-day windows. Each owner × family runs in
two phases (every ESI call, then one short `BEGIN IMMEDIATE` write) so
the lock never spans the network; a corp-flagged row seen through a
character feed is stored under the corporation and re-owned by the corp
feed (corp beats character). The transactions cursor is ONE contiguous
covered id range per owner and division: the top pass walks the newest
page down until it joins the stored range (uncapped once a range exists,
so `newest_id` moves only when the join happened), the backfill pass
alone may declare history exhausted, `LEDGER_TX_PAGES_PER_REFRESH` pages
per refresh, resumable. Degrade per family without raising: `off`,
`no_scope` (pre-checked, never probed), `no_role` (a 403 falls through
the pool; a no-role division 1 stamps 2–7 without probing), a dead
refresh token (the character's own families `error`, corp families try
the next member), `skipped` on 420 / 5xx / transport (ESI down for the
rest of the pull), a 429 stopping its rate group (`esi_request` hands a
429 straight back to the ledger — `retry_429=False` — instead of
sleeping through a 15-minute bucket), a 40 % pre-emptive budget per
group, contract items fetched with a token chosen at fetch time under
three attempts (`unavailable` when every token is refused). Four new
scopes (`esi-markets.read_character_orders.v1`,
`esi-markets.read_corporation_orders.v1`,
`esi-contracts.read_character_contracts.v1`,
`esi-contracts.read_corporation_contracts.v1`) — enabled on the app
registration, and every character re-logged; the ESI tab badges the ones
still lacking them (`esi.missing_scopes`) and shows each corporation's
and character's sales feed provenance.

**The Ledger tab** (`/ledger`, between Index Runs and ESI; `ledger.build_view`,
recomputed on load) over a calendar-aligned UTC window of 7 / 30 /
365 days or all (the default; user ruling 2026-12-05 — 90 is still
honoured, no longer offered), or the last 24 hours for the 1-day view
(`Window.rolling`, review 2026-12-05: `since_ts` = now − 24 h, the
filter of every windowed read — sales, contracts, order history, the
feed-overlap tripwire, alchemy releases; `since` = that instant's UTC
date, so the charts show the two daily buckets the span touches): wallet transactions are the units-sold truth (order history
only explains outcomes — filled / partial / expired / cancelled — and is
never summed, with no fallback when a wallet feed is degraded); a
finished, priced item-exchange contract with an external acceptor whose
items are only finals credits its whole price to them pro rata by cached
quote × qty (equal per unit with an *estimated split* badge without
quotes); a *mixed* or *swap* contract counts its hulls as units only,
never revenue; auctions never count; sales to our own ids are *internal*.
Net proceeds are estimated **by where each hull sold**
(`costing.net_proceeds_at_venue` on the sale's ESI location): an NPC
station pays the high-sec hub fee pair + SCC + `freight_out_isk_per_m3`
× m³, a structure the null-sec market pair + SCC +
`structure_freight_in_isk_per_m3` × m³, capital-class hulls the flat
`capital_movement_cost_isk` at either venue (the review caught 975 M of
freighter hauling on a Thanatos at Jita), freight-exempt XL hulls no
per-m³ term. An item-exchange contract (`contract=True`, user ruling
2026-12-11) pays no fee pair and no SCC — only that movement term — and
one without a location takes the class rule's movement; the alchemy
for-sale releases sold by contract follow the same rule. The cost basis is `costing.hull_cost` on the latest executed run
with attributable hulls (a zero-total basis is none). The header strip —
**Revenue · Cost of goods sold · Net income · Margin · Unrealized profit
· Units sold · Contracts closed** — where net income = net proceeds −
cost of goods sold over the products with a basis, margin = net income ÷
cost of goods sold (the Planning definition), and unrealized profit is
what the open sell orders and outstanding contracts would bank at their
listed prices after the same fees minus their cost basis (hangar stock
excluded, not bound by the window); three server-rendered SVG charts
from tokens alone (`charts.py`, `_chart.html`: revenue & net income per
bucket, units sold market-over-contract, cumulative net income; buckets
of 1 / 7 / 30 days by span); Top 10 by margin, quantity and net income;
the products table with each basis linked to its run; open sell orders
with an *undercut* badge judged against the book the order sits in (the
price refresh now keeps the structure sell quote of every pipeline
final, sub-caps and inactive pipelines included, whenever the structure
book is pulled at all — structure buying on, or a capital final in an
active pipeline; most of the user's sub-capital orders sit at C-J6); open contracts; the per-sale ledger
(net and net income per row); order history; and a *partial data* panel
naming every feed that lacks a scope or role, was rate-limited, errored or
was skipped, owners switched off that still have sales in the window, plus
contracts ESI gave no items for.

**"⟳ Update from ESI" is three steps** (user request): the snapshot, the
sales pull, then the price refresh (`web._refresh_prices_now`, the body
"⟳ Refresh prices" shares), each guarded on its own, one flash carrying
all three outcomes; `next=ledger` returns to the tab. First live pull
(2026-09-08, both characters re-logged): every feed `ok`; 283 corp
wallet sales in 3 calls (ESI pages 2,500 rows, history ≈ 30 days);
filled orders arrive as `expired` with nothing remaining (550 of 568);
item exchanges report only finished / outstanding / deleted; every
contract carries its location (all at C-J6); hulls in contracts are
packaged stacks, not singletons; the two feeds share transaction ids
(zero overlap suspects). Documented follow-ups: journal-based actual
fees, per-sale-date cost vintages, station / structure names.

Tests 560 → 629 (`test_ledger.py`: pull idempotency, the cursor's first
pull / cap / resume / burst / not-connected / empty-wallet cases, owner
normalisation, division fallback, scope pre-check, dead token, no_role,
toggles, 429 group stop, budget, ESI down, never deletes, orders upsert /
close / never reopen / reconcile, contracts owner rule, items 404 / 403 /
429 / attempts / budget, mark_skipped, determination rules, contract
attribution, exclusions, cost-basis selection and ties, math guards,
totals, calendar windows, Top 10 orderings, undercut by venue, degrade
notes, overlap tripwire, chart reconciliation, venue-aware net,
unrealized profit; `test_charts.py`; `test_ledger_page.py`: page renders
seeded / fresh / pre-SDE, the three-step refresh and its failure modes,
the ESI tab, the structure-quote refresh, the schema 9 migration;
`test_store.py`: backup sidecar prune). The pre-release lanes (upgrade
replay on the real schema-8 backup — purely additive migration, every
page 200, the header reconciled exactly with an independent SQL
recomputation — docs-vs-code, release readiness) found only wording
and a pre-existing backup-sidecar wart, fixed in the second commit.

### Development environment constraints (historical)

The initial build happened in a sandbox with heavily restricted outbound
network access, so the SDE auto-pull and ESI were written blind against their
documented protocols and verified later on the user's machine. Both
have since run live repeatedly (SDE builds 3466501 and 3470007 imported; ESI
end-to-end incl. corp data), and development now happens locally on the
user's Windows machine against the live database.

---

## 10. Decision Log

| Decision | Choice | Rationale |
|---|---|---|
| Delivery | Standalone application, not an EVE-IPH feature | 32k lines of WinForms UI cannot be built or iterated on Linux; avoids permanent fork divergence |
| Language / stack | Python, Flask, SQLite, SciPy | Runs anywhere, testable in development, strong solver and data ecosystem |
| Reference data source | CCP official SDE (JSONL), auto-pulled | First-party, current, no third-party redistributor |
| yamlloader | Rejected | Last commit Nov 2024, no JSONL support; CCP has replaced the YAML format |
| Fuzzwork dumps | Rejected as production source | Adds a third-party hosting and cadence dependency |
| EVE-IPH database | Development fixture only | Convenient and well-formed, but reintroduces the dependency we left |
| Pipeline scope | Unified / shared | Shared intermediates and pooled slots reflect actual practice |
| BOM storage | Fully dynamic, no snapshot, no overrides | Always current; no sync burden |
| Stockpile targets | Derived × single global buffer % | User sets one number, not per-item targets |
| Asset scope | Global multi-system filter | |
| Costing | ~~Full FIFO lot genealogy~~ Superseded by lag-based costing (v1.5 row, 2026-08-18) — Phase 8 lot machinery dormant | Matches "price when it entered the pipeline" precisely |
| Cost basis | Price snapshot at run time | Avoids wallet-transaction matching |
| Max run duration | Sets runs-per-job and parallel slots needed | One job per slot; no mid-cycle restarts |
| Long jobs (> cycle) | Allowed, span multiple cycles | Excluded via active-job check |
| Slot contention | MILP on build savings | Lowest-margin items get bought instead |
| ME/TE ~~and decrypter~~ | Global per-blueprint; explicit beats ~~ESI~~ the global default (revised 2026-08-20) | Enables planning against future research; the ESI owned-blueprint step and decrypters were superseded by the v1.1 paste model — struck 2026-08-20 |
| ~~Default decrypter~~ | ~~Optimized Augmentation~~ Superseded 2026-08-20: decrypter feature struck from spec ~~(never implemented; invention is out of scope)~~ — reinstated v1.22 as a per-pipeline choice with no default (see "T2 invention" rows below) | |
| Facility assignment | ~~Per (category, activity)~~ → global settings per item class (2026-08-15) | User asserts structure, ME/TE rig tier, security, index, and tax once per class; simpler and matches practice |
| Facility math depth | Structure bonuses from data; rig tier asserted per class | Rig-applicability filtering not needed at planning time |
| Ship batching | ~~Multiples of 8 (configurable), capacity wins; **runs-per-BPC, when set, replaces the multiple**~~ 2026-09-05: the global multiple is REMOVED (schema 6 drops `settings.ship_batch_multiple`) — runs-per-BPC is the only batch unit; a sub-capital ship with none set builds its exact quantity | Revised 2026-08-15; removed 2026-09-05: every invention pipeline materialises runs-per-BPC and overrode the multiple, and a BPO-built hull has no copy to fill — the setting only ever misled |
| Capital vs. non-capital | **Reinstated 2026-08-15**: capitals (incl. supers/titans), Freighters (513), Jump Freighters (902) build in exact quantities — no batch rounding (`EXACT_QTY_SHIP_GROUPS`) | User builds capitals in exact counts |
| Dual-role finals vs. stock (ruled 2026-08-27) | A final consumed as another pipeline's intermediate nets that component share against on-hand/in-flight stock; the requested share keeps the exact ignore-stock rule. Steady-state drafts seed finals at ZERO stock so the netting stays a no-op there (v1.17). **Amended 2026-09-29 (v1.29 revision 7):** the share nets against `free_stock` — on hand + in progress less this cycle's installed wave credit — and the requested share is the wave left after this cycle's installs | 20 Covetors on hand shouldn't trigger 13 fresh builds when only 5 are for sale; the exact-requested rule exists for the sale share, not the component share |
| Profit card cycle basis (ruled 2026-08-27) | Requested scale (Units = configured qty); the Slot Planner keeps the v1.13 built scale | "Units" answers what was configured, the materials bill answers what the line consumes — the two views deliberately differ, documented at the `hulls_per_cycle` site |
| Runs per BPC | Per-pipeline input (paste column 3) | Caps runs/job (drives parallel-slot math) and is the batch rounding unit |
| Raw input purchasing | Just-in-time: allocated-job consumption × (1 + margin), net of stock (2026-08-16) | User buys per cycle for the jobs actually planned; no raw stockpile targets |
| Reaction jobs | Always run the full cycle window~~, capped at min(maxProductionLimit, 544, 544×10,800/base_time)~~ — per-job ceiling superseded by the unified 30-day rule (2026-08-21 row); Hybrid Polymers + Molecular-Forged size to deficit instead | Keeps bulk reaction slots saturated; expensive low-volume chains don't overbuild (v1.2/v1.3). The old 544/272 observations were the 30-day rule at the user's Tatara |
| Uniform job runs | Every job of an INTERMEDIATE runs the same count, rounded up; finals/exact-qty ships excepted (2026-08-20 row — their last job runs short) | No short last job for intermediates; overbuild nets off next cycle (v1.2) |
| Production blacklist | Per-category + per-item "buy, don't build"; finals exempt | Mirrors EVE-IPH's blacklist; sub-chains pruned at expansion (v1.3) |
| In-progress jobs | Count toward current stock | Prevents duplicate recommendations |
| Blueprint availability | Assume unlimited copies | Not modelled as a constraint |
| T2 invention chain | ~~Out of scope — BPCs assumed on hand~~ In scope since v1.22 (per-pipeline decryptor choice, computed cost, datacores on the buy list) — but lab slots stay unmodeled: invention/copy jobs contend for no pool and ESI keeps dropping them from slot accounting | Lab slots drop out; only two pools contend |
| Plan drift | ESI is the ledger, plan is advisory | Reconcile after the fact |
| Aggregate ISK/hr reporting | Deferred | Data model supports it when wanted |
| Rig applicability source | `industryModifierSources` + `industryTargetFilters` (2026-08-15) | canFitShipGroup lists structures a rig fits, not products it bonuses; CCP now ships applicability as data |
| Alchemy semantics (v1.4) | Substitute, never add: spare reaction slots only, residual-coverage swaps, gate = direct build cost (extended 2026-09-11/12: buy moves replace purchases against the landed price; spare = slots − startable direct jobs) | Alchemy is a price play (~10× less slot-efficient); output stays sized to the deficit; buy-vs-build remains the MILP's job |
| Alchemy scope (v1.4) | 17 composite routes, data-derived; mineral alchemy excluded | Mineral routes have randomized reprocess outputs (unplannable) and no direct reaction to compare against |
| Alchemy yield (v1.4) | Single user-asserted fraction, default 0.55 | Scrapmetal rules: flat, capped at 55%, rigs never apply; fold reprocessing tax in |
| Unrefined stock (v1.4) | Credits as in-progress (composite + recovered) at the yield | A manual reprocess stands between unrefined items and usable stock; ESI replaces the credit with reality |
| Price refresh (v1.4.2) | Decoupled button + parallel pool; planning reads cache at any age | Planning is 0.04s — the wait was ~336 serial ESI fetches; tokens, not concurrency, are CCP's limit (12k/15min bucket, ~7% used per refresh) |
| Structure bonus source | Read from type attributes via modifier sources | Values verified live (Raitaru 0.99/0.85); ~~hardcoded table in config demoted to sanity checks~~ tables deleted 2026-08-20 — tests pin the SDE-derived values |
| Realized cost model (v1.5) | **Lag-based costing supersedes FIFO lot genealogy**: an input at depth k of a hull delivered at completed run N is priced from the snapshot of the k-th previous *executed* run, clamped to available history | The pipeline advances one stage per executed run, so the lag *is* the vintage; steady state converges to true cost with no job matching, no wallet parsing. Phase 8 lot machinery stays dormant |
| Run execution truth (v1.5) | One user-asserted bit per run: "Mark executed" (reversible) | Planned prices stand in for receipts; abandoned replans stay `planned` and are invisible to costing |
| Sell-side fees (v1.5) | Broker fee from Broker Relations + station-owner standings (NPC venue) or flat structure rate; sales tax from Accounting | Formula constants pending in-client verification, like all industry math |
| Freight (v1.5) | Flat ISK/m³ in (bought materials, packaged volume) and out (finished hull, packaged volume); **no collateral term by design**. v1.6: capital-priced hulls replace freight-out with a fixed per-hull movement cost | User decision 2026-08-18 |
| BPC cost (v1.5) | Per-pipeline all-in ISK per copy, amortized ÷ runs_per_bpc | ~~Invention math stays out of scope; user enters the number~~ v1.22: kept ONLY for non-invention pipelines (bought copies) and as the fallback for a stale invention config; an invention-enabled pipeline computes the figure instead |
| Per-class security (2026-08-20) | High/Low/Null **dropdown** replaces the numeric field; stored capital_ships 2.1 migrates to nullsec; reaction classes offer Low/Null only | Live data showed the field used as a band multiplier; out-of-range statuses silently read as highsec |
| Subcap SCC surcharge (2026-08-20) | The SCC market surcharge applies to sub-capital net proceeds too | The game levies ~1.5% on all sell orders since Apr 2023, not just capitals |
| Price snapshot venue (2026-08-20) | Jita 4-4 station only (location 60003760), not region-wide min sell — the HUB leg; the structure leg (v1.10) ~~deliberately takes its best order plus a depth flag, see "Structure depth rule (2026-08-22)"~~ walks its sell ladder with Jita's since v1.25 (see "Split buys across venues (2026-09-05)") | A 1-unit scam/stale order in a backwater Forge station must not set cost basis or MILP savings |
| Stock scope (2026-08-20) | on_hand counts **corporation assets only** (tracked systems); personal hangars excluded. Amended 2026-08-25: both ends became toggles on the ESI tab — per-character `count_assets` opts personal hangars IN (default off), per-corp `esi_corp.count_assets` / `count_wallet` / `count_jobs` opt a corp's hangars / ISK / jobs OUT (defaults on; off skips that pull) | Corp hangars are the production stock; personal assets (parked ships, fittings, cargo) are noise — but the user wants the exception to be theirs to make |
| In-progress scope (2026-08-20) | Corp AND personal jobs still credit in-progress output | Personal job output is delivered into corp hangars |
| Multi-cycle slot netting (2026-08-20) | Active jobs whose end date lies beyond the next index run are netted from the slot pool; single-cycle jobs stay un-netted per v1.1. Amended 2026-08-25: the corp feed runs first and claims corp jobs — they count toward slots under the corp's `count_jobs` toggle; `include_job_slots` gates only the character's remaining personal jobs **Superseded 2026-09-28 (v1.29 revision 6, user ruling):** planning never subtracts running jobs — see "Slot pools are always the configured pools"; `include_job_slots` now gates only the active-job count. **Amended 2026-10-31 (ruling (a)):** the one exception is the alchemy profit tail, which nets this cycle's still-running reaction jobs out of its capacity (§7 Phase 6.5) | The v1.1 "pools as entered" premise assumes all jobs deliver before planning; multi-cycle capital jobs violate it. Corp ESI carries installer + end date, so corp auth alone covers corp-hangar jobs |
| Finals never overbuild (2026-08-20) | Uniform round-up is skipped for pipeline finals incl. EXACT_QTY groups — the last job runs short | Finals ignore stock, so overbuild never nets off; also keeps batch/BPC-rounded totals exact (batch multiple is a hard contract) |
| ~~Component run caps (2026-08-20)~~ | ~~maxProductionLimit caps manufacturing runs/job~~ Superseded 2026-08-21: maxProductionLimit is the max licensed runs per blueprint COPY and does not cap manufacturing | In-client verification showed the game accepts far more runs |
| Per-job run ceiling (2026-08-21) | ONE rule for manufacturing AND reactions: runs keep being added while the job's total **modified** time is under 30 days, so the last run may overhang — `ceil(30d / time_per_run)`; a single run over 30 days installs as 1 run. ~~Reaction formulas' maxProductionLimit kept as an extra ceiling where lower (unverified)~~ removed 2026-09-05 (ruling R2: client-verified, the client accepts more runs than the formula's maxProductionLimit). The earlier verified reaction caps (544, alchemy 272) were this same rule at the user's Tatara (543 runs = 29d 23:21:59, the 544th allowed) | User-verified in client 2026-08-21; supersedes the flat-544/base-time-scaled reaction machinery and the (misread) maxProductionLimit manufacturing cap |
| Negative build savings (2026-08-20) | Buy in BOTH branches (contended and idle slots). **2026-09-06 (v1.26):** judged unit by unit at the fill — the units the market sells at or below the chain cost are bought, the rest built | Building above market price — the LANDED price since 2026-08-23 — wastes ISK regardless of slot pressure; removes the one-slot build/buy flip-flop. The single best order misjudged large quantities (run 14: 862,200 Ferrofluid bought at a blended fill above build; 1,592 amplifiers bought against 752 on the market) |
| Unpriced inputs in savings (2026-08-20) | Keep MILP weighting; badge the savings figure as incomplete ("N inputs unpriced") in the UI | Ranking-last could starve good builds on a stale price cache; flagging is honest and cheap |
| Alchemy 1-job minimum (2026-08-20) | Kept — a zero-residual swap still installs one alchemy job | Confirmed intended: the token job's output is cheap extra buffer |
| Lag depth semantics (2026-08-20) | Per-pipeline max depth (once the cross-pipeline depth bug is fixed); multi-depth usage within a hull prices at the deepest occurrence | Exact per-depth attribution needs schema the approximation doesn't warrant |
| ESI blueprint ME/TE (2026-08-20) | Resolver chain is explicit → global default; dead fetch_owned_blueprints and the read_blueprints + read_skills scopes are dropped | The ESI step was never wired; scope hygiene at SSO |
| NPC broker floor (2026-08-20) | broker_fee_rate encodes the in-game 1% minimum | Unreachable today but future-proofs the constants |
| ETag caching (2026-08-20) | Confirmed open item, not yet implemented; §8 wording corrected 2026-08-21 | Candidate next step from v1.6 stands |
| Refresh-route errors (2026-08-20) | /esi/refresh and /prices/refresh catch network failures and flash instead of bare 500s | Matches app-wide error surfacing |
| Snapshot pruning (2026-08-20) | Keep every index run (costing history); prune esi_snapshot to the recent few | Old snapshots are superseded the moment a newer one exists |
| SDE test tripwires (2026-08-20) | Pinned counts (78 plan items / 17 alchemy routes) kept; re-baseline on SDE import | Red-after-import is a drift alarm, not brittleness |
| Test reference data (2026-08-20) | Live SDE DB, opened read-only via a shared conftest fixture | Pragmatic; a checked-in fixture subset would drift from the real SDE |
| T3 classification (2026-08-20) | Strategic Cruisers stay in t2_ships (comment the >= so it isn't "fixed" later) | They share the T2-ship facility setup in practice |
| Hardcoded structure tables (2026-08-20) | Deleted — SDE-derived values are the single source of truth | The "demoted to sanity checks" role was never implemented; dead code |
| EIV non-consumed materials (2026-08-20) | On the pending in-client fee-verification checklist | Moot today (zero non-consumed rows in the imported SDE) |
| Thukker rigs (2026-08-21) | Fourth rig tier `thukker`, offered only on the component classes; ME magnitude splits by product group (−3.7% capital groups 873/913, −2.0% plain components) on the Thukker bands 0.1/1.9/0.1 | Lowsec capital-component specialist rigs; product group threads through build_multiplier so one class row prices both legs correctly |
| Build savings model (2026-08-21) | Vertically-integrated chain cost: each stage = install fee + inputs at min(market + inbound freight, own chain cost), raw leaves at market (unpriced ones cost 0 and are counted for a UI badge), finals add BPC amortization; savings stays GROSS of sell fees for the MILP; the finals badge shows net proceeds − chain cost; alchemy comparison stays single-stage. **2026-08-23:** the buy side of the savings figure is the item's LANDED price (raw + its venue's courier rate × m³), matching how its inputs were already landed; `unit_chain_cost` is persisted | The old single-stage figure priced the whole chain below at market and read negative while the Profit page showed real profit (run 41 told the user to buy 19 of 26 finals) |
| Finals never market-bought (2026-08-21) | Pipeline finals are exempt from the negative-savings buy rule; their negative margin surfaces as a badge, not a buy order | Finals are built to SELL — "buy your own product" is never actionable advice |
| Consumption feedback pass (2026-08-21) | After the draft allocation, supplier deficits are re-sized against the draft's ACTUAL planned draw (catch-up consumers, saturating-reaction overshoot, per-job rounding) and Phases 5–7 re-run once; low_stock evaluates the final allocation. **2026-08-28:** iterated to convergence — the correct-and-re-run cycle repeats until deficits stop moving, capped at max buildable depth + 1 passes (a correction propagates one strictly-layered BOM tier per pass; the cap also guards the no-fixed-point case under slot contention, where the final allocation stands and its flags tell the truth). **Amended 2026-09-29 (v1.29 revision 7):** the finals' branch re-sizes to Phase 4's remainder (`wave_left + max(0, draw − free_stock)`), and the R7 proration counts a consumer with jobs installed this cycle as holding jobs | Phase 4's steady-state merged_min underestimated real draw, leaving truthful-but-unactioned low-stock flags; one pass captured the first-order gap, but run 59's heavy multi-tier catch-up left six deep-chain low-stock flags and stale-draw buy flips the loop now closes — finals keep the exact-requested rule, steady state still converges after one correction |
| Finals never buy (2026-08-21) | Pipeline finals pre-allocate slots ahead of the MILP and are exempt from the Phase-7 buy flip; a starved final stays a flagged unmet build | Buying your own product is never actionable advice — completes the run-41 finals exemption under contention |
| Structures item class (2026-08-22) | One class `structures` = categories 65 + 66 + group 536 — the Upwell/Standup/component subset of CCP rig filter 12; the filter's other members (Starbase 23, Infrastructure Upgrades 39, Sovereignty Structures 40, Fuel Blocks 1136, Skyhooks 4736) stay `other`; Thukker tier allowed (standard leg) | The Structure ME/TE rig family bonuses all three sets identically; a single row lets the user assert that facility separately from Everything Else |
| Structure pricing (2026-08-22) | Sub-capital sell model (hub quote, standings fees, ISK/m³ freight-out on packaged volume); Keepstar, Palatine Keepstar and Sotiyo (800,000 m³) are freight-out exempt; no structure-market routing | The user chose the subcap model; per-m³ hauling of an XL hull is not a real cost, everything smaller is comparable to hulls already accepted |
| Structure components: no force-build (2026-08-22) | Components stay ordinary intermediates under the savings rule; no per-item build/buy override, no new blacklist category | Same rules as everything else; per-item blacklist already exists for the opposite case |
| Structure pipelines stay in flow mode (2026-08-22) | No one-shot semantic; an active structure pipeline re-demands its quantity every cycle and primes feeders on the first run — documented on the Pipelines page; deactivate after the executed run | Keeps one planning model; the cost of the simplification is a user step, not a wrong number |
| Fitted/deployed stock toggle (2026-08-22) | `count_fitted_stock` (default off): ESI assets in module/rig/subsystem/service/fuel/core/drone/fighter slots and bays, and singletons deployed in space (own location a solar system — anchored Upwell structures, sov hubs, POCOs, starbases — plus any category-65 singleton) are excluded from on-hand; items stored inside them still count; no new ESI call (corp assets already carry location_flag / is_singleton / location_type) | Fitted rigs and the station you live in are not stock; fuel in bays was inflating fuel-block stock |
| NPC-goods region fallback (2026-08-22) | A raw leaf (no blueprint) with no hub-station order takes the region-wide best order from the price region (originally a separate `npc_goods_region_id`, merged into `price_region_id` and dropped 2026-08-23 — one "Price region" input under High Sec Trade Hub Pricing; same pull, no extra call); rows carry `market_price.hub = 0`; the engine persists `index_run_item.price_region_wide` at plan time so the run page badges the price it shows ("region price"), while the Profit what-if page badges today's cache | The SDE has no NPC-seeded flag; "unpriced raw leaf" is the observable; keyed off the user's price-region hub filter so Marines/Janitor/moon-drill parts get a real cost |
| Outpost Construction level (2026-08-22) | Own settings column routed by exact name in `_per_bp_skill_level`; Tech I structure rigs and structure components need only Industry, Tech II Standup rigs add T2 science skills (science level) | Was silently riding on the Tech 2 Science level for the 118 blueprints that require it (13 Upwell structures, 63 Standup modules, 41 Standup fighters, the Orbital Skyhook) |
| Non-ship final ME/TE default (2026-08-22) | Omitted ME/TE in the paste: ships 0/0 (unchanged contract), any other product takes `default_intermediate_me/te`; a pipeline's blueprint_setting pin is deleted with the pipeline | A component pasted as a final without ME/TE pinned its blueprint at ME0 inside every structure chain, and the pin outlived the pipeline |
| Type lookup by name (2026-08-22) | `Refdata.type_id` is case-insensitive (exact-case match first), then prefers the published type, then lowest id; the paste stores the canonical name | 'astrahus' should be the Astrahus; 'Azbel' names both the Engineering Complex and an unpublished celestial; rowid order was an accident |
| Two-venue buying (v1.10, 2026-08-22) | ~~Inputs priced at the cheaper LANDED of the Jita hub quote and the structure market's best sell order (price + that venue's flat ISK/m³ freight-in on packaged volume); `price_snapshot` stays the venue's RAW price with freight a separate line; tie → hub; finals excluded (always hub)~~ 2026-09-05: a buy MAY split across the two markets — every purchase walks both sell ladders together (fill pricing); Phase 1's single-quote venue choice survives only as the starting point | Every purchase is a Jita-vs-C-J6 decision; raw price keeps buy totals, Multibuy and lag costing as market prices; finals' price_snapshot is the run page's sell reference |
| Structure depth rule (2026-08-22) | ~~Best price + flag, never a fill price: shallow = units of the structure's sell ladder landing ≤ the Jita landed price < quantity to buy; no order splitting across venues~~ 2026-09-05: superseded by fill pricing — every buy pays its fill (both ladders merged, cheapest landed rung first), shallow = units beyond the STORED ladders (priced at the last rung walked, ~~listed under Jita~~ unsourced unless Jita's book was truncated — 2026-09-05 review, see below) | User choice — a thin cheap order still sets the quote; the flag tells the user the remainder has no market at plan time |
| One structure market (2026-08-22) | The v1.6 capital-pricing structure (C-J6MT preset / custom ID) is also the buy venue; a second flat freight-in rate for its leg | One authed order-book pull serves both; no second structure setting |
| Alchemy comparison landed (2026-08-24) | Both routes' materials and the recovered credit price LANDED (venue raw + that venue's courier rate × packaged m³, the same `_landed_price` leg as build savings); the comparison stays single-stage | Freight does not cancel between the routes — at 55% yield the unrefined route hauls ~1.8× the m³ per composite unit, so raw prices overstated alchemy by ~500–1,250 ISK/unit at 900 ISK/m³ and flipped marginal routes (run 49: Hexite +1,304 raw → −130 landed) |
| T2 invention: materialize at config time (v1.22) | Choosing a decryptor writes the derived values THEN — runs into `pipeline.runs_per_bpc` (the user's own value stashed in `manual_runs_per_bpc` on the OFF→ON edge), invented ME/TE into the T2 blueprint's `blueprint_setting`; disabling restores the stashed runs and the paste-default ME/TE; the paste updates only qty while invention is on | The resolver chain, `_size_jobs` batch rounding and the `bpc_runs_limit` flow stay untouched; the only plan-time addition is the cost math and the buy rows. The stash exists because the manual-BPC fallback reads the live `runs_per_bpc` — without it the toggle silently repriced every pre-invention executed run's realized BPC line (review find, 2026-08-31) |
| T2 invention: stale-config escape (v1.22) | A `use_invention=1` pipeline whose source no longer resolves keeps a reduced control on the Pipelines page (current-stale + Off); the BPC-cost input re-enables since costing falls back to it | The Off POST deliberately runs before the capability check; without the control the materialized runs/ME/TE were unfixable short of deleting the pipeline (and its profit history) |
| T2 invention: capability rule (v1.22) | ~~A final is invention-capable when its manufacturing blueprint has EXACTLY ONE `ref_invention` source; T3 deferred~~ 2026-08-31: capable = AT LEAST one source; multi-source finals (T3 relic tiers, and the seven multi-T1-source T2 targets) store a chosen source (`pipeline.invention_source_blueprint_id`) picked via a source select beside the decryptor; single-source stays auto (column NULL, heals multi→single drift) | Every T2 target has one source in live data (verified, build 3484357); the source picker generalizes to all 63 multi-source targets with one mechanism |
| T3 relic fee base (2026-08-31) | A relic attempt's invention fee base = 2% of the INVENTED blueprint's product manufacturing EIV; copy fee 0 (a relic is consumed outright — no copy job) | Relics have no manufacturing activity, so the T2 base (source's act-1 EIV) is undefined; user decision, still pending in-client verification (the T2 2% base itself was verified 2026-09-05) |
| Relic as consumable-in-JSON (2026-08-31) | The relic rides the `datacores` tuple/JSON as one extra per-attempt triple — no schema change, and the buy-row demand loop, stock netting (wormhole loot), hull-cost replay and run-page Input table all work untouched | One representation for every per-attempt consumable beats a parallel relic column set |
| Subsystem classification (2026-08-31) | Category 32 (T3 subsystems) classifies `t2_ships`, joining the techLevel-3 hulls already there | CCP's "Medium T2 Ships" rig target filter (8) spans category 32 — the user's T2-ship rigs bonus subsystem jobs in game, so pricing them under `other` understated ME/TE bonuses |
| BPC stockpile overbuild (v1.23) | Two settings, `t1_bpc_overbuild` / `t2_bpc_overbuild` (default 400%, clamp 100–1000%): the Invention tab targets ceil(one cycle's copies × mult), netted against BPC stock and in-flight lab jobs | User request 2026-09-01: BPCs stocked like any other input material; the flat-multiplier alternative was rejected for netting |
| Invention tab is live; runs keep cost only (v1.23) | All invention/copy PRODUCTION and purchasing moved to the top-level "Invention" tab — computed from the latest ESI snapshot + price cache on every GET, never persisted (the Planning-page pattern). Index runs persist only the cost vintage (`index_run_invention`; copies/attempts informational) and inject no buy rows. Same day the tab was restructured to the Planning / Index Run shape: totals strip, then sortable tables in the order the work happens — Buy + Multibuy · T1 copy jobs · Invention jobs — the install checklist panel, and a "How this is computed" disclosure; no per-pipeline prose | User decision 2026-09-01: "keep invention/copy costs as part of each index run, but pull out the actual stockpiles and material purchases to an entire new tab… live and based off current stock, not index runs" |
| Lab jobs credit in-progress (v1.23) | ESI activity-8 jobs credit raw attempts under the invented blueprint type; activity-5 jobs credit copies under `blueprint_type_id` (`product_type_id` is optional in ESI); portion forced 1; research 3/4 still dropped; labs still contend for NO slot pool | Amends "T2 invention chain": the in-progress-counts-as-stock invariant now covers BPCs; the engine converts attempts to expected copies at the configured chance |
| T1 BPC stock = stack minus one (v1.23) | `max(0, on_hand[T1 blueprint] − 1)` copies, each assumed to hold the blueprint's `maxProductionLimit` runs: the BPO is assumed to sit with its copy stack in a tracked hangar; assets cannot tell BPO from BPC or runs remaining (only the dropped read_blueprints scopes can) | User decision 2026-09-01 over "whole stack is copies" and re-adding the ESI scopes; stakes are copy fees + checklist workload |
| Copies at max runs (2026-09-01) | Copy jobs are planned at the T1 blueprint's `maxProductionLimit` (`Refdata.max_runs`); the T1 side of the Invention tab is denominated in licensed RUNS (one per attempt), stocked copies count max runs each, and activity-5 jobs credit copies × `licensed_runs`. Invention jobs group the same way — `ceil(attempts / max_runs)` jobs of up to max runs each; relic sources (no T1 blueprint) show plain attempts, their job grouping unmodeled | User request: "when making copies assume the max runs per copy the blueprint allows" and "invention should be the same as copies" — copy fees are per run, so the cost per attempt is unchanged |
| Shared-pool netting (v1.23) | Pipelines sharing a T1 source (Arazu + Lachesis ← Celestis) or an invented blueprint draw stock/in-flight from ONE pool in pipeline order; inputs net once across pipelines | Mirrors the v1.22 shared-datacore rule; double-crediting a copy stack would under-produce |
| Collapsible sections (2026-09-01) | Every h2 section and h3 category group on the data tabs only (Planning, Index Runs Plan/Chain, Invention) is a native `details.section`, open by default, heading-as-summary with a ▾/▸ marker; closed state persists per page family + `data-key` in localStorage (run ids normalised, `?view=` part of the key so Plan and Chain remember separately). Pagehead, totals, alerts, checklist panels, dialogs and methodology disclosures are never sections; Dashboard, Pipelines, Settings and ESI stay static by user ruling | User request: collapse header and sub-header tables on Planning, Index Runs and Invention, default open — the Ops Console's existing `<details>` idiom, no JS framework |
| Section-header stats; structure components nested (2026-09-01) | Every job-table h2/h3 on Plan, Chain and the Slot Planner reads "N items, S slots, X" — X = Σ build qty × unit price (plan-time snapshot on the run tabs, today's on Planning; unpriced rows count 0 and are called out); Raw inputs and the bought sub-table show the buy twin (`_macros` `job_stats` / `buy_stats`, filters `slots` / `build_value` / `buy_value` / `unpriced`). Structure components render as a Manufacturing category group instead of their own `<h2>`; the bought rows keep a sub-table under Manufacturing on Plan; the totals-strip "Structure comps" stat is folded into the Mfg slots stat's sub-line ("· 7 structure comps", built/bought in the tooltip) on Plan and the Slot Planner | User request; the unit price is the snapshot the Buy list prices from, so the section figures reconcile with the Buy total and the strip |
| No invention information inside Index Runs (2026-09-01) | The run Plan tab's "Invention — amortized cost" vintage table is gone (`_invention_context` deleted); `index_run_invention` still persists per run and feeds only the Profit tab's invention cost line; everything else about invention is the Invention tab's | User ruling: index runs are the buy/install worksheet; invention is planned and tracked on its own tab |
| Settings "Stockpile Buffer" panel (2026-09-01) | A new panel between Global and Alchemy (side-nav `#stockpile`) holds the five sizing buffers, relabelled the same day — Intermediate Buffer (`stockpile_buffer`), Raw Material Buffer (`input_purchase_margin`), Composite Reaction Buffer (`composite_reaction_extra_runs`), T1 / T2 BPC Buffer (the overbuilds) — moved out of Global; same form, same field names, no storage change | User request: the buffers are one decision family and were scattered through Global |
| Confirmations via the in-app dialog (2026-09-01) | Every destructive submit (Mark executed, Reopen run, Discard run, Delete pipeline, Clear all pipelines, Remove character) declares `data-confirm` on its form; one shared `<dialog id="confirm">` in base.html intercepts the submit (capture phase), asks, and re-submits via `requestSubmit` on yes. `window.confirm()` is gone from the templates (JS keeps it only as a fallback where `showModal` is missing) | Embedded browsers — the Claude Code Browser pane, any WebView with dialogs suppressed — answer `confirm()` false instantly, silently cancelling the submit: "Mark executed" did nothing there, the same failure that killed the original pipeline delete (§ Pipelines) |
| Review fixes, invention arc (2026-09-01) | 15 confirmed findings + 9 cleanups from the xhigh code review, all applied: the vintage row persists for a slot-starved final too (else hull_cost fell back to the manual bpc line); `invention_probability` rounds to 12 places and the engine's `_ceil`/`_floor` round away float noise (7/0.4375 planned 17 attempts); the Invention tab's buys carry the Raw Material Buffer and the shallow flag; one `costing.resolve_invention` rule makes a vanished decryptor STALE (bpc fallback + Off control) everywhere; `engine.rematerialize_invention` re-derives runs/ME/TE after every SDE import (`ImportJob(on_imported=…)`); ESI skips copy jobs on invented (T2/T3) blueprint originals (they would read as attempts); profit cards label by line kind; `/invention` prices only `invention_type_ids` after its empty-state checks (inactive / stale named as such) and guards an empty price cache; the Chain strip folds structure comps under Manufactured; the enable flash's batch wording respects `EXACT_QTY_SHIP_GROUPS`; pipelines selects `requestSubmit()` (scroll restore) with guarded sessionStorage; strip sub-line reads "N in structure comps"; `prices_refresh` pulls `market_type_ids` (EIV bases go to the adjusted store only); schema 5 drops the never-read `copies_needed`/`attempts`; shared helpers `store.set_blueprint_setting`, `_paste_default_me_te`, `costing.landed_price`, `_bpc_line`, `_price_maps`; `Refdata.max_runs` memoised; `_split_structure_components` returns a pair; decryptor cost line now tested | Recall-mode review; each finding independently verified before fixing |
| Pipelines inline editing (2026-09-01) | Runs/BPC, ME and TE are inline-editable (fetch saves, 422 refusals) whenever invention is OFF — the paste remains the bulk path and writes the same `blueprint_setting` pin; while invention is ON the three cells are read-only with one non-wrapping `inv` badge each, and the edit routes refuse with 422. Full-form submits on the page (invention selects, activate/delete, paste) restore the scroll position after their redirect. Same day: the table became `table.pipelines` — content-packed columns (the `profit` rule), 4rem figure inputs, date-only Created with the timestamp on hover, `mini` row actions in a slack-absorbing column, and a multi-source row's selects stacked so the table fits the page | User feedback: the values were paste-only display cells; the badge wrapped differently per column width; every submit jumped to the top; the 100%-width table with 6.5rem inputs sprawled |
| T2 invention: lab facility (v1.22) | ~~One `invention` class row drives BOTH the invention and copy fees~~ Split 2026-08-31 (user request): separate `invention` and `copying` class rows, each fee with its own activity's structure cost bonus. Amended same day (user request): the lab rows carry a security band and a cost-rig tier like every other class — the tier (in `me_rig`) is the lab's Standup Invention/Copy/Laboratory Optimization rig, a universal −10%/−12% JOB-COST bonus on the engineering bands (verified across M/L/XL); the TE column stays empty (lab time unmodeled). On an existing database `copying` seeds from the `invention` row it used to share (new classes otherwise seed from `other`); costing falls back to the invention row if the copying row is missing | The split exists because copying has its own per-system cost index in game; the cost-rig tier reuses the one-rig-per-class assertion model — no applicability filtering, same as ME/TE rigs |
| T2 invention: expected-value sizing (v1.22) | `attempts = ceil(copies / P)` buys datacores/decryptors at expected quantities, rounded up; per-run cost amortizes at the continuous expectation | The plan is advisory (ESI is the ledger); variance of a binomial across a cycle doesn't warrant a safety-stock model |
| T2 invention: landed invention lines (v1.22) | Datacore/decryptor prices inside the invention cost are landed; the buy-list rows keep venue raw prices like every other buy | Same freight stance as build savings and the alchemy comparison; `_freight_in_lines` only aggregates `material` lines so nothing double-counts |
| Compare-decryptors table removed (2026-08-31) | The Pipelines page keeps only the decryptor dropdown — the per-row nine-option economics table was struck as clutter (user request). The refresh list still covers datacores + all decryptors for every capable pipeline, so switching choices prices immediately; per-option numbers live on the run and profit pages | The comparison was the page's heaviest element (9 costings + ~30 cache reads per capable row per GET) for a decision made once per pipeline |
| Invention comparison window (2026-09-05) | The comparison returns as an on-demand WINDOW, not a page element: a `compare` mini button on each capable row's action edge fetches `GET /pipelines/<id>/compare` into one shared `dialog.breakdown.wide` — every source × decryptor option (relic tier × decryptor for T3) costed end to end via `costing.current_hull_cost(..., invention=(source, decryptor))`, a what-if pair that overrides the stored choice AND resolves the final's blueprint to that copy's invented ME/TE for the chain walk; rows sort best margin per unit first, `current`/`best`/`unpriced` badged; the pipeline's own chain is expanded for the price ids so an inactive pipeline compares too; invention on, off or stale alike; the manual BPC cost never enters | User request 2026-09-05. Fetched on open, the 9–27 chain walks cost the Pipelines GET nothing — the very weight that struck the inline table; a decryptor's ME modifier moves the whole materials bill, so a per-line invention cost alone would misrank options |
| First-run profile (2026-09-05) | `store.FIRST_RUN_PROFILE` (the author's working settings, class facilities and Tools blacklist) is applied by `ensure_schema(conn, profile=…)` only to a database with no settings row yet; the schema DEFAULTs stay the neutral baseline the tests run on; existing databases are never touched | User request: new installs start from a configuration that plans sensibly out of the box, and a user's own settings must survive every update — which the fresh-row guard guarantees by construction |
| T2 invention: lag semantics (v1.22) | The realized view reads the per-run `index_run_invention` snapshot at lag 0; the what-if view computes live. **v1.23:** the replay prices the CONTINUOUS expected consumption (1/(P × runs × portion)) from the vintage row, never `attempts` — production volume belongs to the Invention tab's stockpile, so a 4× overbuild cycle and a stock-covered cycle cost the same per hull | The invention spend happens AT the run that licenses the copies — there is no deeper vintage to walk back to; per-hull cost stays amortized (user decision) |
| Compressed sourcing (v1.25, 2026-09-05) | Raw minerals / moon materials / gas may be bought as compressed ore / moon ore / gas and reprocessed: one LP over every candidate's ladder rungs (landed) plus a direct-buy variable per raw; whole reprocessing batches; strictly cheaper or the raw stays; two user-asserted PURE yields (ore/moon ore, gas) and an explicit reprocessing tax on output value (same day: first folded into the yields like alchemy's, then made its own figure at the user's request); one Settings toggle | User request. Compressed goods are often cheaper per output unit and haul at 1/100 the volume; a per-line "is compressed cheaper" check would misrank ores that yield several materials, so one LP spans the three groups |
| Compressed depth = fill cost (2026-09-05) | ~~The Jita sell LADDER is persisted for compressed candidates (`hub_sell_order`) and each candidate is costed by filling the quantity it would take — the one exception to the 2026-08-22 "best price + flag, never a fill price" rule, scoped to compressed types; every direct buy keeps the single best-price quote~~ same day, later: fill pricing extended to EVERY buy (see below); the Jita ladder is now stored for every input | Compressed books are thin: a 1-unit cheap order must not win the whole demand. The exception is bounded (candidates only) so the buy list's meaning is unchanged everywhere else |
| Compressed surplus uncounted (2026-09-05) | Outputs beyond the cycle's demand are leftover stock and worth nothing in the decision (only demanded raws have LP rows) | Crediting surplus at market value invites buy-ore-to-sell-minerals loops and recommends ore for minerals nobody needs |
| Compressed hangar stock ignored (2026-09-05) | Compressed ore / gas already in tracked hangars credits nothing; only purchases are planned from compressed | The user reprocesses hangar ore on their own schedule; a credit would assume it. **Superseded 2026-09-28 (v1.29 revision 6, user ruling R3):** hangar compressed ore / moon ore / gas counts as the raws it reprocesses into — see "Hangar compressed ore counts as the raws it reprocesses into" |
| One venue per compressed row (2026-09-05) | The LP sees both venues' rungs; a chosen type is assigned the venue holding the larger share and re-filled there. **2026-09-07 (v1.26.1):** the assignment is a PIN (that venue, capped at what it fills at the wanted quantity — a min-volume order can make a deeper book unfillable) and the LP re-solves over the pinned rungs, up to max(`config.COMPRESSED_LP_PASSES`, candidates + 1) passes, so another candidate or the direct raw covers what the pin gave up | One `buy_venue`, one Multibuy block per market — the "no order splitting" spirit at row level; the re-solve keeps the shortfall from falling silently to the direct raw (user: "does the engine look for an alternative source?" — it did not) |
| Compressed pass once, after convergence; Planning tab excluded (2026-09-05) | `_sourcing_pass` (née `_compressed_pass`) runs after the feedback loop and before the invention vintage; `plan_steady_state` passes `compressed=False` | Raw sizing never feeds job sizing; the Slot Planner's live views are single-quote and must reconcile with the Profit view's what-if, which has no depth model |
| Compressed candidates imported, not ruled (2026-09-05) | `compressibleTypes` -> `ref_compressible`; `portionSize` -> `ref_type.portion_size`; candidates = targets joined to fixed reprocess outputs of the two kinds. Inert (empty) on a pre-v1.25 database | Data-derived like alchemy routes; a group/name rule would guess portion sizes and mis-catch legacy and weapon types named "Compressed ..." |
| Compressed toggles per group (2026-09-05) | Three Settings toggles — minerals, moon materials, gas — replace the single flag; the toggles pick the candidate TYPES (those yielding a raw of an enabled group); every demanded raw of the three groups still counts and is covered by whatever the candidates yield (same day, user ruling: moon ore on / minerals off still covers the Pyerite a moon ore yields); the profile turns all three on | User request: the three markets behave differently (compressed gas carries a Jita premium the freight saving rarely beats), so each is a separate decision |
| Whole copies whatever the window (2026-09-05, review A8 ruling) | The whole-copy batch rounding of a sub-capital final stands even when the cycle window caps the runs per job below the copy's runs; per-job runs stay capped by window / 30-day rule / copy | In game a copy keeps its unused runs, so parallel jobs on separate copies leave reusable runs for the next cycle; the alternative ("the copy defines the job", a multi-cycle job, or exact quantities when the copy exceeds the 30-day rule) broke the T3 whole-copies contract and the cycle-window rule |
| Null-sec share at the fill price (2026-09-05) | A split line's structure share is valued at `structure_fill_price`, not the blended average (`CostLine.structure_cost_per_hull`) | The two venues' prices differ by construction; the Null Sec Market Share figure is displayed ISK |
| SDE zip cache retention (2026-09-05) | After a successful import the cache keeps the current build's archive plus one previous; older archives are deleted | Every other accumulating store is pruned; ~99 MB per build was kept forever |
| Fill pricing for every buy (2026-09-05) | Every bought input walks its Jita and structure sell ladders (merged, cheapest landed first); `price_snapshot` = the blended raw fill average; Jita's 300 cheapest orders are stored for every priced input on each refresh | User request after seeing 5.1B Tritanium "available" at C-J6's single best order with no freight — a fiction that also tilted the compressed comparison |
| Split buys across venues (2026-09-05) | A buy may split across Jita and C-J6 by venue quantity on one row (`buy_venue = split`); Multibuy lists each market's share; realized freight splits by the hub fraction | The 2026-08-22 "no order splitting" rule is withdrawn at the user's request: a shallow C-J6 ladder should call for the rest in Jita, not a flag |
| Remainder at marginal, ~~listed under Jita~~ unsourced (2026-09-05; ruling R5 the same day) | Units beyond every stored ladder cost the last rung walked and stay in the row's quantity. ~~They ride the Jita quantity (the structure's only when the item has no Jita ladder)~~ They ride the Jita quantity ONLY when Jita's stored ladder is TRUNCATED (exactly `HUB_LADDER_MAX_RUNGS` rungs, so the real book continues); a remainder beyond an EXHAUSTED book (shorter than the cap, or no Jita ladder at all) is UNSOURCED — attributed to no venue, listed in no Multibuy block (since v1.29 revision 8, 2026-09-29: in neither Multibuy All block — a group's own list carries them as part of Remaining); the *N unsourced* badge names the count and says so (v1.26.1 wording; *shallow* before). Landed cost of the remainder: marginal price + the hub freight rate when the item has a hub ladder, else the structure rate | Conservative — never invents a price cheaper than the book showed, and never tells the user to buy in Jita what Jita's whole stored book could not supply |
| **Review fixes (2026-09-05)** | | |
| Reaction run ceiling (R2) | A reaction formula's `maxProductionLimit` is NOT a run cap; the 30-day modified-time rule is the only reaction ceiling | Client-verified: it accepts more runs than the formula's figure — the clamp was under-sizing bulk reactions |
| Per-batch reprocessing floor (R3) | ~~`batch_output = n × floor(base × yield)`~~ 2026-09-06: reversed — `floor(n × base × yield)`, the floor once over the job, as the client computes it | ~~Conservative; the whole-quantity floor credited up to n − 1 phantom units per output~~ The per-batch floor valued every compressed gas (a batch of one yielding one) at zero output below a 100% yield, so no compressed gas was ever chosen (v1.25.0); ore differs by at most n − 1 units |
| No tax on gas decompression (2026-09-06) | `compressed_reprocess_tax` applies to ore and moon ore candidates only; a gas candidate carries no tax term (`engine.tax_of`) | User: the client charges no reprocessing tax when decompressing gas |
| Fee constants verified (R4) | SCC surcharge 4%, NPC facility tax 0.25%, invention/copy fee base 2% marked verified in-client | Observed in the client; no longer "pending" |
| Compressed shallow = shrunk below the wanted quantity (R6) | `index_run_item.compressed_wanted_qty` stores what the LP wanted; ~~the web layer flags `compressed_wanted_qty > recommended_buy_qty`~~ 2026-09-07 (v1.26.1): no badge — the re-solve keeps the two equal unless the pass cap was hit, and the compressed tooltip states the figure when they differ | The old `recommended_buy_qty > compressed_ladder_units` test could never fire after the whole-batch shrink — the badge was dead |
| Zero-draw intermediates (R7) | A stage with zero realized draw takes its target from that draw — no floor kept | A phantom cycle of stock for a stage nobody consumes this cycle |
| Freight-rate vintage per run (C2) | `index_run.freight_in_isk_per_m3` / `structure_freight_in_isk_per_m3` persisted at plan time; `hull_cost` lands inbound freight at the run's own rates (live settings for pre-column runs) | Editing the freight setting must not silently reprice executed history |
| Ladders carry `min_volume` (C3) | Both sell-order tables store ESI `min_volume`; the merged walk skips a rung whose minimum exceeds the units it would take | A 10,000-minimum order cannot fill a 300-unit buy; the walk was pricing buys off orders it could never hit |
| Hub quote kept beside the winner (C5) | `Snapshot.hub_prices` carries the cached Jita quote per type even where the structure won Phase 1; the sourcing pass's synthetic hub rung reads it | An item with a hub price but no stored hub ladder was given the WINNING venue's price as its Jita rung |
| No sell ladders off the sell source (C6) | ~~`market.sell_ladders` returns empty ladders when `price_source != 'sell'`, so the pass leaves every Phase 1 quote alone~~ 2026-09-06: subsumed by the per-market basis — a buy-side hub is its quote, standing in as one unbounded synthetic rung, and a structure ladder can only take units that beat it landed | No sell ladder was ever pulled for a buy-side price source; walking a stale one mispriced the plan |
| Fill-aware build-vs-buy (2026-09-06) | A buildable intermediate's cycle quantity walks its merged ladder; rungs at or below the chain cost are bought (`market_buy_qty`), the rest built; a capacity shortfall buys only from dearer rungs that exist (`market_fallback_qty`), the remainder is unmet; the chain cost's inputs keep their Phase 1 quotes | User ("are you sure about the build cost vs landed buy"): three independent recomputations showed the verdicts held only at the best order — Ferrofluid, Hyperflurite and the amplifier cost more to buy than to build at their fills, and 840 amplifiers had no market at all |
| Per-market pricing basis (2026-09-06) | `hub_price_basis` / `structure_price_basis` ∈ {max_buy, min_sell, ladder}, default ladder, each in its market's Settings panel (first placed under Global; moved the same day at the user's request); replaces the Price Source select (`price_source` derived: buy only under max_buy; a 'buy' database migrates to max_buy); a non-ladder market is one unbounded synthetic rung at its quote — no order count, no split, no shallow badge; the structure refresh caches the best buy order too | User request: price every item from Min Sell vs Ladders, per market, with Max Buy Order for a trader who fills their own buy orders |
| Hub ladder for every input | `hub_sell_order` is stored for every market input on each refresh, not the compressed candidates only | Fill pricing walks every buy; the candidates-only pull left most rows with a single quote and no depth |
| Paste keeps blank interior columns (B1) | `_parse_pipeline_line` drops trailing empties only; an interior blank is an omitted column | "Ishtar\t40\t\t4\t8" (blank runs/BPC) used to shift ME 4 into runs/BPC and TE 8 into ME |
| Newer-database page (B7) | An `errorhandler(RuntimeError)` renders the message on a plain page (no template — base.html would reopen the database) | `ensure_schema`'s refusal of a newer-build database fired inside `conn()` as a bare 500 |
| Strip and badge wording (B2–B6, B9) | `shallow` joins the strip's gate; "N via C-J6" counts structure-only rows (split rows have their own badge); the Compressed section names the cheaper market's ladder; the deficit dialog and Chain tooltip state the compressed-covered leg | Each was a truthful-tooltip lapse found in review |
| Book badges: one word each (2026-09-07, v1.26.1) | `shallow` meant three things; now only *N unsourced* (fill-priced remainder with no market, R5) survives as a warning — *cut short* (R6) lasted a few hours: the same day's re-solve means a compressed buy is never shrunk below what the LP wanted; the single-quote structure case (its ladder covers only part of the buy: pre-v1.25 runs, the Planning tab, the Invention tab) is no badge at all — the venue cell reads "Jita Z · C-J6 X" and Multibuy splits the same way (`_buy_context.venue_split`); `_buy_context` key `unsourced`, `_macros.book_badge` | User request: one badge word with three tooltips was unreadable, and "thin book" was too close to "unsourced" to earn its own word |
| Partly wanted batch (2026-09-07, v1.26.1) | The LP's continuous take of a compressed type rounds up to whole batches only when the last batch's landed cost is below what the direct units its wanted fraction displaces would cost (the dearest units of each raw's remaining direct buy, by the merged fill — `displaced_value` at the LP's coverage); otherwise the type rounds down and those units stay direct | Surplus is worth nothing (2026-09-05); the unconditional round-up of v1.25 was invisible until the re-solve asked another ore to cover a 0.22-unit gap and bought a 300,000 ISK batch to displace 780 ISK of direct Tritanium (refute lane; on the maintainer's copy the re-solve had landed 273k ISK worse than the old shrink for the same reason) |
| T2 invention: skills (v1.22) | One new setting (`skill_encryption`, /40 term); the datacore sciences reuse `skill_starship_engineering` / `skill_science` through the existing `_per_bp_skill_level` name families | The families already route every science skill correctly; only Encryption Methods had no home (and its formula weight differs) |
| Ledger sources and scope (v1.27.0, 2026-09-07) | Issuer-side item-exchange contracts AND sell orders + wallet sale transactions; corporations and characters each behind a Count sales toggle (default on); pipeline finals only, active or not; refreshed as a second step of the dashboard ESI update, no polling | User rulings (2026-09-07): contracts sell the capitals, wallets the rest; toggles mirror the ESI tab's other feeds; "live" means read from ESI, not manually entered |
| Transactions are the units-sold truth (v1.27.0) | Wallet sale transactions count units and revenue; order history is stored and classified (filled / partial / expired / cancelled) but never summed; no fallback estimate when a wallet feed is degraded | A filled order already produced its fill transactions; a closed order has neither fill dates nor prices and would double the moment the role is granted |
| Contract attribution (v1.27.0) | A finished, priced item exchange with an external acceptor whose items are only finals credits its whole price to them pro rata by cached quote × qty (equal per unit + *estimated split* without quotes); a *mixed* (other items included) or *swap* (items asked back) contract counts its hulls as units only, never revenue; auctions never count; item-less contracts are counted in the *partial data* note, never listed | A fitted-hull bundle credited wholesale posted a 780 % margin and a hull-for-hull trade a 200 M loss in the adversarial pass — units are certain, the price split is not |
| Sell fees estimated, by venue (v1.27.0) | `costing.net_proceeds_at_venue` at the realized unit price: the sale's ESI location picks the fee pair and the movement term — NPC station → hub broker/tax + SCC + `freight_out_isk_per_m3` × m³; structure → the null-sec market pair + SCC + `structure_freight_in_isk_per_m3` × m³ (sub-caps); capital-class hulls take `capital_movement_cost_isk` at EITHER venue (a Thanatos at Jita 4-4 charged 1.3M m³ of freight-out was the review's finding — capitals fly themselves); freight-exempt XL hulls pay no per-m³ term; no location → the class rule (`net_proceeds_per_hull`, which Planning keeps); applied to contract sales too | The user asked for "estimated profit" and then that freight follow where the hull sold (2026-09-08) — the per-leg rates already existed in Settings; any structure other than the configured market is charged its rates (the only structure rates on record); journal-based actual fees are the documented follow-up |
| Contract sales pay no market fees (user ruling 2026-12-11) | `net_proceeds_at_venue(contract=True)`: a finished item-exchange contract nets price − movement only — no sales tax, no percentage broker fee, no SCC — with the movement term picked exactly as for a market sale at that venue (capital-class flat cost; sub-cap per-m³ leg; freight-exempt none; no location → the class rule's movement). Applies to the Ledger's contract sales and to alchemy for-sale releases whose source is `contract` (Ledger Alchemy sales, a run's Profit tab). The flat 10,000 ISK contract fee is per contract and left out. Supersedes "applied to contract sales too" in the row above; market sales, Planning and the Profit tab's hull cards are unchanged | The user, comparing the Profit tab with the Ledger on production: 433 B of contract sales (the capitals) were charged 5.87% they never paid, ~25 B over the history — the Ledger's margin read 20.0% where 23.4% was banked |
| Cost basis = latest executed run (v1.27.0) | `costing.hull_cost` on the newest `complete` run where the pipeline had `qty_attributable > 0` for its final (two pipelines sharing a final: the newest run, tie → lowest pipeline id); a basis totalling 0 (every line unpriced) is no basis; per-sale-date vintages are a follow-up | The user's words; the lag walk already prices that run's inputs at their vintages |
| Cost basis per sale date (v1.27.1, user ruling 2026-09-09) | `ledger.CostVintages`: every executed run with attributable hulls of a final, by `completed_at`; a sale is costed at the latest run executed on or before it (`at`; among several the newest run number, tie → lowest pipeline id), a sale before the first executed run at that earliest run (`pre_history`, the *pre-history* badge); `latest` (= `cost_bases`) still prices the unsold listings and the products table's cost-per-unit column; per-(run, pipeline) hull costs computed once, on demand; `Product.cogs` / `cost_units` / `runs_used` carry the window's vintages and the products table says which runs | The user: \"the ledger always uses the cost basis marked on the executed run at the time of sale — executing a new run doesn't go back and change that price\"; it did, so now it does not |
| Store every type, sell side only (v1.27.0) | The pull persists every sell-side row it sees; the Ledger filters to finals at read time; buys are read only to drive the transactions cursor | A pipeline added later sees its past sales; buys have no consumer (cost basis is the price snapshot, decision "Cost basis") |
| Owner normalisation, corp beats character (v1.27.0) | Character-feed rows flagged corporate are stored under the character's current corporation; the corp feed re-owns any row it can see (owner columns included); contracts are exact via `issuer_corporation_id`; `feed_overlap_suspects` is the tripwire that one sale carries one id on both feeds | A corp-wallet sale seen through the selling character's feed must not double under two owners |
| Sales pull placement (v1.27.0) | A second, independently guarded step of `POST /esi/refresh` after `save_esi_snapshot` has committed; `refresh_state` untouched; two-phase per owner × family × division (every ESI call, then one short write); `except Exception` around the step (the `_after_sde_import` precedent) | Neither step may lose the other's data; the write lock must never span a network call (a toggle click waited on `busy_timeout` otherwise) |
| Transactions coverage is one contiguous range (v1.27.0) | `oldest_id` / `newest_id` / `backfilled` per owner and division; `newest_id` moves only when the top pass joined the stored range; the backfill pass alone sets `backfilled`; capped and resumable per refresh | A capped walk that advanced the newest edge on a quiet page silently lost the rows between two refreshes (design critique, blocker) |
| ESI trouble per family (v1.27.0) | 420 / 5xx / transport = ESI down for the rest of the pull; 429 stops its rate group (`Retry-After`); 40 % pre-emptive per-group budget per refresh; scope pre-check before any call; role and dead-token fallback across the pool; contract items pick their token at fetch time, three attempts | A synchronous POST cannot afford `esi_request`'s per-call sleeps repeated across seven divisions; a removed character must not wedge the item backlog |
| Count sales honoured at read time (v1.27.0) | Rows keep accruing while an owner is off; the read side drops them (badge *sales off* on the ledger row, a degrade note) | Toggling a corp off must not hide sales its members' feeds still report under it |
| Windows calendar-aligned UTC (v1.27.0) | `until = today`, `since = until − (N − 1)` days, filter `date >= since 00:00:00Z`; buckets 1 / 7 / 30 days by span (≤ 31 / ≤ 182 / else — amends the brief's weekly-for-all: a 3-year `all` at weekly is 156 bars) | Filter, axis and bucket count must agree; today's sales must land on the last bar. Amended for N = 1 by the review 2026-12-05 row below (the last 24 hours, not since midnight) |
| Ledger charts: server-rendered SVG (v1.27.0) | `charts.py` computes geometry, `_chart.html` draws with tone classes only (accent primary, good / bad by sign, dim secondary — never amber), viewBox 380 × 180 in an auto-fit grid, native `<title>` tooltips, no library, no JS, no motion | Offline desktop app, the Token Purity Rule, and tests that assert on the rendered HTML |
| Ledger header vocabulary (2026-09-08) | Revenue · Cost of goods sold · Net income · Margin · Unrealized profit · Units sold · Contracts closed; "net income" is the page's word for net proceeds minus cost of goods sold (tables, charts, Top 10 alike); unrealized profit counts ONLY open sell orders and outstanding contracts at their listed prices, never hangar stock | User ruling: accounting vocabulary in the header; unrealized profit is what is on the market and not yet closed |
| Unrealized revenue, not profit (user ruling 2026-09-12) | The header stat reads **Unrealized revenue**: open sell orders' units remaining × listed price plus outstanding item-exchange contracts at their attributed price, gross — no fees, no cost basis, every product listed — and it is never coloured good/bad. Supersedes the 2026-09-08 row's "Unrealized profit" | The user found the profit figure wrong for the header: what is listed is revenue not yet banked, and it sits beside Revenue, which is gross; a listing's cost basis and fees belong to the sale when it happens |
| Structure book keeps every final's sell quote (2026-09-08) | `prices_refresh` adds every pipeline final (active or not, sub-caps included) to the structure pull's wanted set beside the capital finals and the inputs, whenever the book is pulled at all (structure buying on, or a capital final in an active pipeline — the gate is unchanged); Planning still quotes sub-caps from Jita | The Ledger judges an open order against the book it sits in, and most of the user's sub-capital orders sit at C-J6 — the book was already downloaded whole, only the rows were being discarded |
| ESI update refreshes prices too (2026-09-08) | `POST /esi/refresh` = snapshot → sales pull → the price refresh (`_refresh_prices_now`, the body ⟳ Refresh prices shares), each step guarded on its own — a price failure leaves the cache unchanged and says so in the flash; ESI down skips it | User request: one button; the Ledger's undercut verdicts and contract splits read the price cache |
| Ledger nav position (v1.27.0) | Dashboard · Pipelines · Planning · Invention · Index Runs · **Ledger** · ESI · Settings | Define → plan → run → sell, then the configuration pair |
| Provenance in `sales_pull`, not `esi_corp` (v1.27.0) | One row per owner × family × division with status, message, via, counts and the cursor; `upsert_esi_corps` unchanged | Three families need three role sets; the corp table's `*_via` columns are one per family and pruned with the corp |
| No station / structure name cache (v1.27.0) | The Ledger names the solar system through `location_system`; a structure the puller cannot dock at reads "—" with the id in the tooltip | Measure the unresolved volume on real data before adding a name table |
| Install check is advisory (v1.27.1, 2026-09-09) | Phase 7.6 annotates the converged plan (what to install now, what is short) and re-plans nothing: sizing, slots and buys stand, raw buys still cover the full planned jobs | User asked to VERIFY inventory against the plan and prioritise under shortage; feeding the rationing back into the MILP / raw sizing is a separate decision (freed slots, deferred buys) — the annotated plan stays the one source of truth |
| Availability for installs (v1.27.1) | on hand + in-flight output + this cycle's buys less their unsourced units (compressed-covered share included); never this cycle's build output or alchemy output | User wording "on hand + in production" and the codebase's stock definition; the pipeline's one-cycle lag means a stage never feeds its own cycle's consumers; an unsourced unit has no market to be bought from (review 2026-09-09) |
| Executed-run Profit tab counts the hulls started (user request 2026-09-09) | `costing.hull_cost`: `hulls_per_cycle` = the final's `install_runs × portion_size`, this pipeline's share pro rata to the cycle need where another pipeline consumes the final (`hulls_planned` keeps the plan's count; per-hull lines still divide by it); `ledger.cost_bases` is unchanged — the latest executed run is the basis even when it started no hull (user ruling the same day). **Amended 2026-09-29 (v1.29 revision 7):** started = (`install_runs`, else `runs_allocated`) × portion + `installed_qty` — the last re-plan before Mark executed usually follows the installs, leaving the final 0 runs. **Amended 2026-10-24 (user ruling):** that started figure is the FALLBACK only; Units are the hulls the `industry_job` record shows started inside the run's buying window — see "Executed-run Profit tab counts the hulls ESI shows installed" | "Mark executed" means the buys and installs the page listed are done — those installs are the install check's jobs, so the Units and cycle figures follow them; the cost basis is a per-hull figure at the latest prices the line bought at, which needs no hull started |
| Targets sized at the jobs' own rounding (user ruling 2026-09-09) | Phase 3.5 `_cycle_need`: the finals' requested output propagated top-down through the packing Phases 5–7 will install (per-job ceilings, uniform round-up, full reaction windows, whole copies) gives `cycle_need_qty`, the target / deficit / low-stock basis and the loop's proration shares; `merged_min_qty` stays the BOM figure for attribution; the composite extra-runs adder stays on top | The execution simulation showed a stage stocked to the merged BOM figure starts every cycle 1–3 % short of what its consumers' jobs draw (six one-run capital jobs each round up; reactions run full windows), so the install check could never reach zero; unlike the rejected "target = realized draw" (2026-09-05 review — a catch-up draw compounds down the chain), this is the STEADY draw, so nothing compounds |
| Finals with unpriced inputs rank after fully priced ones (review 2026-09-09) | The sort key: unpriced last, then `savings_unpriced_inputs > 0`, then return descending; the figure itself is kept and marked ≈ in the panel | A chain cost with a 0-priced leaf understates, so its return is inflated — ranking scarce stock on a figure the row's own badge disowns would starve a fully priced final |
| Finals ranked by return on cost (v1.27.1) | (net proceeds after sell fees − chain cost) ÷ chain cost at plan-time prices, unpriced last; each final in turn takes the most runs its remaining inputs feed. The sell reference is `Snapshot.sell_quotes` (the run route's `ledger.final_quote` per final — the capital structure's sell quote for capital-class hulls, which the plan's `prices` never hold), and the chain cost is stamped for every contender whether or not its own buy price is known; the figure is persisted (`install_return`) and never recomputed by the page | "Highest return" read as return on the ISK tied up, the Profit views' margin as a rate; greedy in rank order is what a person would do with a scarce component. The first real-data pass ranked every capital hull LAST as "unpriced" (Jita quotes none of them) — the user's biggest products — which is why the sell reference and the chain cost are sourced independently of the buy side |
| Intermediates rationed max-min fair (v1.27.1) | Progressive filling: consumers of a scarce input install the same share of their planned runs; a consumer bound tighter elsewhere hands its share back; whole-run floor, per-job re-check, top-up | "Keep the proper proportions" = the same fraction of the plan per sibling; strict pro-rata that ignored a sibling's other binding input would leave installable stock and slots idle for no benefit |
| Install packing mirrors Phase 7's sizing rule (v1.27.1, user rulings 2026-09-09) | An intermediate installs uniform jobs — `jobs = ceil(runs / plan per job)`, every job `ceil(runs / jobs)` long, rounded UP when the inputs allow, else the largest uniform count that fits; an exact-quantity ship or a saturating reaction installs full jobs at the plan's runs per job plus one remainder job, whole-copy rounding set aside; the draw is judged at that packing; `install_per_job` persists the count | The user: "last job remainders are only needed on ships; intermediates are all the job count with the remainder rounded up" — the same convention the plan itself sizes them with, and "round up when stock allows" chosen over a remainder job for the case where the round-up outruns the stock (at most jobs − 1 installable runs wait a cycle) |
| Slots of unstartable jobs are backfilled (user ruling 2026-09-09) | Phase 6: the install rationing at allocation-time availability says which allocated jobs stock cannot start; their slots go, in savings order (finals, unpriced, then savings per job), to contenders the pool starved for as many extra jobs as the leftover stock feeds; the starved jobs stay in the plan, so planned jobs may exceed the pool while startable jobs never do | The user, shown 474 startable of 540 reaction slots on run 20: "then there are free slots that can be filled" — chose backfilling over re-solving the MILP without the unstartable jobs (which would drop them from the plan and unsize their suppliers) |
| A loser's fallback buy is available at allocation time (v1.27.1) | `_allocation_availability` adds `_fallback_buy_of` (the Phase 7 sizing: uncovered need capped at the dearer rungs) to a priced non-final buildable's availability; the backfill may only convert the part of that buy no startable consumer draws | Without it composites over bought simple reactions read unstartable at allocation time, got backfilled around, and then started at the final check on top of the backfill — startable jobs over the pool; with it, and without the guard, a lower-savings loser's extra jobs ate the buy its higher-savings consumers were counted on |
| Alchemy in the slots of unstartable direct jobs (user ruling 2026-09-09; the contended/uncontended split superseded 2026-09-12 — below) | Phase 6.5's spare = slots − STARTABLE direct jobs; under a contended pool a swap drops the composite's own unstartable direct job where it has one (the alchemy jobs cost their full count) else a startable one (`jobs − 1` net, its inputs returned), and the alchemy jobs' fuel block must fit the leftover stock; the uncontended v1.4 rule and the savings ranking are unchanged. A first cut allowed only composites with unstartable jobs — on the user's data the free slots were other items' and every routed composite could start, so no alchemy ran | The user asked whether the freed slots would "allow alchemy to be reactivated", and that it "follows the original rules by ranking most savings and running those first" |
| Startable jobs capped at the pool (v1.27.1) | Phase 7.6 trims a pool's startable jobs down to it — backfilled jobs first, lowest savings next, finals last — and stamps `install_limited_by = −1` | The plan may list more jobs than the pool after the backfill, and a job can become startable only after Phase 7 sizes a buy; the run page must never tell the user to start more jobs than the pool holds |
| Cost vintages pass over unpriced runs; COGS is all-or-nothing (review 2026-09-09) | `CostVintages.at` skips a run whose hull cost totals 0 (planned before any price pull) for the priced run before it, pre-history for the earliest priced run; `Product.cost_of_units` is the vintage COGS only when EVERY priced unit sold got one, else None; the products row badges `latest unpriced` when the current basis prices nothing but the sales are costed; `_basis_for`'s plain-map branch dropped | Opus review: a zero-total vintage silently dropped units from COGS while their net stayed in — profit overstated, header and products disagreeing with the sales rows and charts; and `cost_of_units` gated on the CURRENT basis, throwing away vintage costs when the latest run was unpriced |
| Sale vintages by execution time (review 2026-09-09) | `at()` ranks eligible runs by `completed_at`, then run number, tie → lowest pipeline id (pre-history the same order ascending); `latest()` keeps the run-number rule for the products table and the unsold listings | "The run executed at the time of sale" is a time-ordered question; the production database holds a legacy out-of-order execution (run 37 after 38) |
| Pro-rata hull shares round up (review 2026-09-09) | `costing.hull_cost`: a pipeline's share of the hulls started is `ceil(started × planned / whole)`, capped at the plan. **Amended 2026-10-24:** the share of the hulls ESI shows installed (`share_installed`) rounds up the same way but is NOT capped — installs beyond the plan count; the planned share keeps its cap | `round()` turned 1 of 2 into 0 — a started hull read as none and the Profit tab badged `short` |
| Backfill sizes its extra jobs as Phase 7 will (review 2026-09-10) | `feedable` draws the extra jobs at `_sized_runs` — Phase 7's rule: saturating reactions at full windows, finals and exact-quantity ships at the runs still needed, everything else re-split uniform and rounded up across all the row's jobs — over the allocation-time model the rationing charged; `_fallback_buy_of` covers need at the same sizing | A Capital Drone Bay at 4 jobs of 9 runs with 37 needed was backfilled a fifth job as ONE run while Phase 7 re-split it to 5 × 8 = 40: the real extra draw was 4× what the fit test and the leftover bookkeeping assumed |
| Steady-state planner never backfills (review 2026-09-10) | `plan_steady_state` passes `backfill=False` through `plan_index_run` to `_allocate_slots` | The Slot Planner's what-if had 11 manufacturing jobs against a 10-slot pool — a what-if has no stock to backfill from and must allocate within the pool it was given |
| Route-only goo never gates alchemy (review 2026-09-10) | The startability test of the alchemy jobs covers only inputs that are plan rows (the fuel block, goo the chain already buys); goo no direct formula demands is added after the swaps and bought just in time | The gate read such goo through `_allocation_availability`, which returns on-hand for a type absent from the plan — 0 — so Solerium and every other route needing Scandium or Titanium was rejected however cheap, purely by an availability-lookup artifact |
| Runs persist the pools they were planned against (schema 11, review 2026-09-10) | `index_run.manufacturing_slots_available` / `reaction_slots_available` = `snapshot.slots_available` at plan time (settings less multi-cycle overhang); the strip measures the plan against them, older runs against the settings' pools; a slot-trimmed row badges `no slot` and the strip's panel pointer appears only when an input is short **Amended 2026-09-28 (revision 6):** the persisted pools are now the settings' pools unchanged — nothing is subtracted | With 480 multi-cycle jobs running past the next run the engine planned 21 jobs against a 20-slot pool while the page measured them against "/ 500" and never said the plan exceeded the pool |
| Profit-tab hull counts measured on the BUILD (review 2026-09-10) | `costing.hull_cost`: `hulls_planned` and `hulls_per_cycle` are both this pipeline's share of what the plan BUILDS (`runs_allocated × portion`, and `install_runs × portion` for the started figure), pro rata to the cycle demand and capped at `qty_attributable`, which stays the per-hull divisor alone; `install_runs` NULL falls back to the build, so a final holding no jobs reads 0 planned and 0 started. **Amended 2026-09-29 (v1.29 revision 7):** both figures add the row's `installed_qty` (NULL or absent → 0), the jobs installed this cycle before the last re-plan. **Amended 2026-10-24 (user ruling):** `hulls_per_cycle` reads the `industry_job` record where it reaches the run (`HullCost.hulls_from_esi`); the build-based started figure is the fallback; `hulls_planned` is unchanged | `qty_attributable` is the DEMAND attribution, so publishing it as the plan's count badged every slot-limited run `short on stock` although the check cut nothing, and — because NULL means both "planned before the check" and "no jobs on this row" — a final the allocator could not seat reported a whole cycle started, adding its cost and profit to the cycle totals |
| Alchemy never overwrites a demanded row (review 2026-09-10) | `_alchemy_pass` skips a route whose unrefined product is already a plan row | The pass ends by assigning `merged[unrefined_id]`, and the feedback loop then deletes that row each pass as an alchemy row: a pipeline selling one of the 17 unrefined products lost its request, cycle need and attribution silently, with no unmet flag and no cost basis |
| The steady built-scale bump is the rounding excess (review 2026-09-10) | `_steady_output_qty` measures `built − deficit_qty`, not `built − cycle_need_qty` | The deficit is what job sizing rounded up, so the difference is batch / whole-copy rounding alone. Measured against the cycle need it also carried the consumers' one-time stockpile fill, which scales with the request: where a pipeline final feeds another pipeline's intermediate the request climbed every pass (1,000 → 1,809 → 2,609 → 3,409 → 4,209) and the loop exited on its cap, overstating the Slot Planner's cycle. Pre-existing: the `merged_min` formula it replaced diverged identically |
| The slot-pool clause blames overhang only downward (review 2026-09-10) | The run strip explains a pool below the configured setting as multi-cycle overhang; a pool ABOVE it reads "the pool this run was planned against; Settings now reads N" **Superseded 2026-09-28 (revision 6):** with no overhang, a persisted pool differing from Settings reads "the pool this run was planned against; Settings now reads N" in both directions | Overhang can only reduce the pool, so comparing the run's persisted pool with today's setting rendered "500 of the 20 configured slots" after any settings change |
| The cap never overwrites a row's binding input (review 2026-09-10) | Phase 7.6 stamps `_LIMITED_BY_SLOTS` only where `install_limited_by` is still NULL; a row cut by BOTH a short input and the pool keeps the input, and the page's `short` badge keeps naming what to buy | The sentinel destroyed the one actionable fact on the row and blamed the pool for a cut stock had already made |
| The run page states what runs, not what caused it (review 2026-09-10) | The short-on-stock headline reads "N of the M planned jobs run this cycle"; the slot stats read "N run this cycle, what stock on hand, in-flight jobs, this cycle's buys and the pool together allow"; the row tooltips say "no more can run this cycle" beside the binding input | The install check rations in two steps and only the second survives on the row, so every figure the page reads is post-cap while the prose said "stock feeds N" — on a capped run that understated what stock fed (650 against 774) and pointed at a panel that could not explain the gap. Stating the outcome needs no second persisted figure |
| Alchemy is trimmed before direct jobs when a pool overflows (user ruling 2026-09-10) | The cap's order is backfilled jobs, then unpriced (every alchemy install), then priced by savings, finals last **Amended 2026-10-31 (ruling (g)):** for-sale alchemy jobs go first of all, lowest profit per slot first, before the classes above | Confirmed by the user when the review questioned it: alchemy is the opportunistic route, so it yields its slot first; a for-sale job is the most optional of all |
| One refresh control on the dashboard (user ruling 2026-09-11) | The dashboard's ⟳ Refresh prices button is removed; ⟳ Update from ESI is the only refresh there, and it already pulls prices as its third step. `POST /prices/refresh` and the Planning profit view's button stay | Two near-identical refresh controls side by side made the user choose between them for no gain. Prices-only belongs on the screen whose numbers move with quotes. Cost: the first-run flow needs a second (slower) ESI update after adding pipelines, since the first one ran before there was anything to price — README step 5 says so |
| Alchemy competes with the BUY price (user ruling 2026-09-11) | A routed composite the plan means to BUY is now an alchemy candidate, judged against its LANDED market price instead of a direct build it already lost; savings feed the same ranking. It frees no slot of its own, so its jobs cost their full count; its residual is the whole purchase, so it may take a partial bite where the per-type cap or the spare slots bind (a direct swap stays all-or-nothing). `alchemy_buy_qty` keeps the purchase credit apart from the build-shortfall credit so the same output is never counted twice | The 2026-09-07 audit found buy verdicts ignoring the cheaper alchemy route and no fix was made. On the author's line Ferrofluid was bought at 29,950 landed while its route costs 17,353 |
| Alchemy's free slots never depend on the pool being full on paper (user ruling 2026-09-12) | `spare = slots − startable direct jobs` always; the startability test for the alchemy jobs (fuel on hand) and "drop an unstartable direct job first" apply to every pool | The v1.27.1 rule branched on `allocated ≥ slots`: run 19 planned 523 of 540 with 79 unstartable, counted 17 spare, and left 79 reaction slots idle. Where every direct job can start the two counts agree; the one change there is that an alchemy job must be startable (fuel on hand or bought), as a direct reaction must |
| A built fuel block's shortfall is bought just in time — direct reactions first (user ruling 2026-09-12) | A priced fuel block the chain builds buys `this cycle's draw − stock − in flight − its other buys` (no margin); at allocation time its supply is unlimited. Chosen over earmarking bought fuel for alchemy only | The user asked for alchemy to buy fuel when stock runs low. Buying for alchemy alone let the install check share that fuel with fuel-starved direct reactions (the proportional rationing), so most alchemy jobs could not start; earmarking it would buy fuel for the ~10× less slot-efficient jobs while direct ones idled. With the whole shortfall bought, direct reactions take their fuel and alchemy runs in the slots still free. A blacklisted fuel block (the user's setup) was already bought for every job |
| Alchemy may replace the market-beaten share of a split row, never this cycle's draw (user ruling 2026-09-12) | A row that builds AND buys offers its `market_buy_qty` as a buy move beside the swap, against the landed price; any move (swap or buy) may shrink the purchase only while it covers this cycle's startable consumers' draw beyond stock; `alchemy_buy_qty` is credited against that share only | The share never reached the pass while the row held jobs (run 19: Ferrofluid 903,200 bought at 30.1k vs a 17.3k route). Output lands at cycle end and the install check never counts it, so replacing units consumers draw now would idle their slots; crediting the share's output against the build shortfall too under-bought the shortfall |
| Alchemy ranks on the units its jobs SUPPLY (2026-09-11) | The score is `savings_per_unit × min(residual, jobs × out_per_job) ÷ net slots` | A clamped buy replacement credited its whole residual while covering part of it, so it out-ranked honest candidates: Ferrofluid seized 20 slots for a claimed 2.67B and crowded out a better route; scored honestly it takes 4 for 0.55B and a second route wins slots |
| Job tables show the jobs to run now (user ruling 2026-09-09) | Runs/job ("· last N"), Jobs and Build qty on the Plan tab's job tables are the install figures, the plan's own in the tooltips; section stats and the Mfg / Reaction slots stats count the same jobs with "· plan N" beside them where stock feeds fewer; no separate Install now column or stat; the `short` badge and the short-on-stock panel stay | The user reads the job tables as the worksheet of what to install; a second column made them compare two numbers per row |
| Purchase lines override the plan snapshot; plan columns are never rewritten (user ruling 2026-09-23) | The run's `run_purchase` lines (derived from ESI since 2026-09-28) live in their own table and win inside `costing._run_snapshot`, so every reader of realized cost (the Profit tab, the Ledger's per-sale vintages) gets them for free. A run with no lines returns the pre-v1.29 rows by an early return | The realized cost of an executed run must be what was actually PAID — the user routinely beats the plan's quotes (buy orders delivered to C-J6, split prices). Rewriting the plan's own columns would destroy the estimate the plan is judged against, and reconstructing the plan's split arithmetically cannot reproduce an unsourced row bit-for-bit, so the identity rests on not touching it at all |
| Freight is per venue at the RUN's rates; a delivered price is already landed (user ruling 2026-09-23) | A hub line hauls at `index_run.freight_in_isk_per_m3`, a structure line at `structure_freight_in_isk_per_m3` (live settings where NULL), × packaged m³. The `delivered` venue adds no freight and never resolves a rate or a price basis | Freight is a venue fact, and the plan-time vintage is already the rule for inbound freight (2026-09-05). "Delivered" means someone else hauled it and the price says so; `Settings.freight_in_rate` hands back the HUB leg for any unknown venue, so asking it would silently charge Jita freight on a landed price |
| A partial purchase prices the remainder at the plan (user ruling 2026-09-23; basis widened 2026-09-28) | Bought units cost actual up to the purchase basis, the rest of the basis costs `price_snapshot` with the quantities split by the plan's own per-venue shares; units bought beyond the basis are stock and cost this run nothing | Buying happens over days and in pieces, so a run is routinely part bought when it is costed. The per-venue fill prices average to `price_snapshot` only when no unit went unsourced, so the snapshot is the honest remainder price |
| A compressed ore's purchases re-blend the raws it covers (user ruling 2026-09-23) | Realized costing rebuilds the covered raws' `effective_unit_cost` from the ores' realized landed cost at the shares the sourcing pass recorded, the refining tax left at the plan's; ESI lines on the ore feed it like any other | The user buys the ore, so that is where the price is paid; but a compressed row has no pipeline attribution at all, so its cost can only reach a hull through the raws. The tax is a function of the outputs, not of the ore price, so a re-priced ore keeps it. Persisting the pass's own shares and landed totals (schema 12) keeps the re-blend the engine's arithmetic instead of a reconstruction of it |
| Over-buying an ore is priced per unit (review 2026-09-23) | `costing._apply_purchases.ore_realized_landed` caps the lines' ISK at the plan's quantity (`× plan_qty / bought`) before adding the plan's refining tax, exactly as a direct buy's blended unit cost does | An ore bought in a round lot bigger than the plan asked for charged this cycle for the surplus, so buying 150 of 100 AT THE PLAN'S OWN PRICE raised the covered raws' realized cost ~8% and a genuinely cheaper over-buy read as no saving at all — while the same over-buy on a direct buy was a no-op. The surplus reaches the next plan as on-hand stock, so charging it here counted it twice |
| A sidecar bid is not a Max Buy Order plan quote (review 2026-09-23) | Under that basis a fallback-eligible type whose `buy` row carries no price is refetched regardless of age | The hub bid sidecar (written for revision 2's Buy tab cells, without a reader since 2026-09-28) shares the source string with the max-buy plan quote (A21) but is station filtered and never re-pulls region-wide: its NULL means "nobody bids at Jita 4-4", not "nobody bids in the region". Counted as fresh, it suppressed the v1.9 region-wide fallback for a raw leaf for the whole cache window after a basis switch, and the run planned it unpriced |
| Purchasing leaves the jobs page (user ruling 2026-09-24) | The run's first tab keeps jobs and stock only: its Buy section, Multibuy block, "structure components bought" sub-table, Compressed sourcing section and buy-list badges are gone, and the route stops passing them. It keeps the wallet facts (the Buy total stat, "exceeds wallets"), and the deficit-breakdown dialog was factored into `_deficit_dialog.html` so both pages can open it | With a Buy tab that shows what is bought and what is left, the same buy list in two places is two answers to one question — and the older one knows nothing of the purchases. The dialog moved rather than being lost: after the split, a bought-only row (a raw, a PI good, a fuel block, a structure component) would otherwise have had no "why this quantity" anywhere in the app |
| Run sub-tabs are named for what they are about (user ruling 2026-09-24) | **Industry Jobs · Buy · Stockpile · Profit**. The `?view=` values, routes, template names and `active` keys keep the old words `plan` / `buy` / `chain` / `profit`; the page titles and every piece of prose that pointed at "the Plan tab" or "the Chain tab" follow | "Plan" and "Chain" described the calculation, not the page: the first tab is now purely what to install this cycle, and the third is what is on hand and in flight. Renaming only the labels keeps every bookmark, link and test key working |
| Minerals, Moon Materials and Gas list the end-result raws, not the ore (user ruling 2026-09-24, supersedes the read-only sub-line of the 2026-09-23 compressed ruling) | In those three groups one row per raw at its whole cycle demand (`recommended_buy_qty + compressed_covered_qty`), no compressed-ore rows. The row set is BUILT, not filtered out of the plan's buy list, which excludes a fully covered raw. The ore is listed in that group's Multibuy instead, under `_buy_group`'s tally and tie rule so it appears in exactly one group **Amended 2026-09-29 (revision 8 R2b):** the ore is a line of Multibuy All only — no group renders it; the tally now only orders that block and says whose Purchased ISK its purchases join | The question the tab answers is "what did this material cost me this cycle", and the answer is one number per material whatever route supplied it. Mixing ore rows into a mineral table asked the user to add two lines together |
| Each group's Multibuy holds what is still to BUY (user ruling 2026-09-24; bought units since 2026-09-28) | Per group, one read-only textarea per market with each row's remaining units on the plan's own venue split (`web._reduce_shares`: a venue's buys come off its own share, the overflow off the other, then off the unsourced units); unsourced units appear in no block; the "After buying — reprocess" checklist (with the yields and tax it depends on) moved here from the jobs page. A group with nothing left to buy says so. Multibuy All above the groups pastes everything left in one block per market **Superseded 2026-09-28 (revision 6):** the blocks list the plan's own venue split exactly — `_reduce_shares` is gone; the re-plan on every ESI update is what shrinks the list as bought stock lands (see "Purchases are never subtracted from Remaining") **Superseded 2026-09-29 (revision 8 R2):** a group's Multibuy is ONE plain list of its rows' Remaining, the raw itself, not split by market and with no ore line or checklist; the per-market blocks and the checklist are Multibuy All's alone | The paste list is a shopping list, and a shopping list should shrink as you shop. Per group because the buying happens family by family; Multibuy All because pasting a dozen blocks for one Jita trip is a chore. "Keep it simple" (§6 of the revision-3 contract): the venue a purchase was made at decides which share it shrinks, never a re-walk of the ladders |
| Buying a covered raw direct displaces the ore, which is still bought whole (user ruling 2026-09-24) | `f_r = clamp((bought − direct)/covered, 0, 1)` — lines displace the direct remainder first, then the covered units, then (since 2026-09-28) the stock slice; each ore's shares are scaled by `(1 − f)` and re-normalised onto the raws that stayed on its route, and only when every covered raw leaves does the ore contribute nothing | A raws-only table lets the user buy more units than the plan buys direct, and the only sensible reading is "I bought those myself instead of reprocessing them" — cheapest units first. The ore does not get cheaper because one of its customers left, so its cost falls on the ones that stayed: ISK is deliberately not conserved across an ore's raws. Zero purchases still give `f = 0` and the same floats as before, which is what keeps an untouched run bit-identical |
| A covered raw names the group its ore was filed under (review 2026-09-24) | The row footnote and the covered badge say which Multibuy block holds the ore, not "this group's" **Superseded 2026-09-28 / 2026-09-29 (revisions 5 and 8 R2b):** the footnote is gone and no group lists an ore; the covered raw's "N via compressed" title names the ores and points at Multibuy All, the only place an ore is a line | B36 files an ore by tally, so an ore covering a mineral and a moon material sits in ONE of the two groups. The other group's row sent the reader to a block the ore is not in, and cannot be |
| A pre-v1.29 covered raw prices its direct remainder from its own plan side (review 2026-09-24) | `covered_cost` builds `plan_direct` with `blend_purchases((), plan)` instead of backing it out of `effective_unit_cost × demand − Σ share × landed`; the identity's slack stays in `residual` | Backing it out buried the ore's refining tax (and the inferred-share error) in the one term a raw purchase replaces, so buying a covered raw at the plan's OWN fill silently moved the row by the tax, on every run in the database |
| Purchases are recorded from ESI automatically (user ruling 2026-09-28, R1; supersedes the unshipped 2026-09-23 / 2026-09-24 hand-recording designs) | The Ledger pull keeps the wallet BUY transactions (`buy_transaction`) and the item exchanges the pool accepted (`buy_contract` / `buy_contract_item`); `buying.assign_purchases` derives every run's `run_purchase` lines from them. The Buy tab has no forms and records nothing itself | The user reviewed the hand-recording design as "too much": it asked the user to re-enter, row by row, what ESI already knows. The wallet and the contracts are the ledger ("the plan is advisory; ESI is the ledger"); reading them is the whole feature |
| A purchase belongs to a buying cycle, not a plan (user ruling 2026-09-28, R2; supersedes "purchases belong to the run they were recorded on", 2026-09-23) | An executed run (status `complete`) collects (the previous executed run's `completed_at`, its own `completed_at`]; the newest run while not executed collects from the last `completed_at` on; with no earlier executed run the window opens at the run's own `planned_start`. Superseded plans collect nothing and are CLEARED on every pass, so a purchase is on one run only. Bounds compare as parsed UTC datetimes. A late pull may add a purchase inside a closed window; reopen / re-execute moves the bound and re-matches. Before the first execution a re-plan starts at its own `planned_start`, so purchases under the superseded earlier plan land on no run (applied as ruled; the review's MIN(planned_start) alternative was not adopted) **Amended 2026-09-28 (revision 6):** re-plans are in place, and the first window opens at `COALESCE(index_run.opened_at, planned_start)` — see "One live run per buying cycle" | Re-planning is routine mid-cycle and must not strand what was bought; a cycle is the thing the purchases pay for. SQLite's `YYYY-MM-DD HH:MM:SS` sorts before ESI's `…T…Z` on the same day, so a text comparison would put a purchase on the wrong side of a same-day bound |
| Over-buying is stock; costing prices against what the cycle consumes (user ruling 2026-09-28, R3 and §5) | The purchase basis is `max(cycle_need_qty or merged_min_qty, recommended_buy_qty + compressed_covered_qty)`: bought units up to it cost actual (pro rata across lines), the rest of it the plan's price; units beyond it cost this run nothing. The Buy tab's Need stays the plan's buy quantity. Lines for types outside the plan are stored and counted, never costed **Amended 2026-09-28 (revision 6):** the Buy tab's "Need" is gone — the page reads Required · On Hand · Remaining · Purchased; Remaining is still the plan's buy quantity | Units bought past what this cycle consumes reach the next plan as on-hand stock through ESI, so charging them here would count them twice. The basis includes the stock the cycle draws, so a re-planned row with no buy is still priced. Need must not include that stock, or Remaining would tell the user to buy what is already in the hangar |
| Count buys per owner, honoured at read time (user ruling 2026-09-28, R4; review 2026-09-27) | `count_buys` on `pool_character` and `esi_corp`, default on, same toggle routes as `count_sales`. Wallet and contract feeds are read while either toggle is on; sells are written only under Count sales, buys always; `buys_enabled_owners` filters at matching time | The transactions cursor is shared, so a write-time skip would move it past buys that switching the toggle back on could never recover. Known limit: an owner that ran buys-only and is then switched to Count sales on does not recover sells from the id range read in between |
| No freight toggle; freight by where it was bought (user ruling 2026-09-28, R5 and R6) | Every Buy-tab figure is landed. A purchase's venue comes from its location by the Ledger's rule (`costing.sale_venue`: NPC station → hub rates, Upwell structure → structure rates, none → hub), hauled at the run's persisted rates **Superseded 2026-09-28 (revision 4):** the venue is `buying.purchase_venue` — Jita 4-4 → hub, the configured structure market → structure, any other location or none → `other` at the default inbound rate; see "A purchase at neither market hauls at a default inbound rate" | One basis on one page cannot mix order and landed figures. The location is the fact ESI gives; the venue rule already decides the Ledger's fees the same way |
| A bought contract's price is spread by reference price (user ruling 2026-09-28, R7; review 2026-09-27) | P = price − reward; `k = P / Σ p_i q_i` over the received items, p_i the cached Jita sell quote (region-wide rows dropped) else CCP's adjusted price, a blueprint copy never priced; each item `k × p_i`, an unpriced one 0 and badged; no priced item → `no_price`, not costed. Adjusted prices are cached for every type ever received on a bought contract. Frozen on the CONTRACT once every item is priced | A multi-item contract has one price and no per-item breakdown; reference prices are the only neutral split, and the allocation is exact (Σ = P). Without adjusted prices beyond the demand set, a 500M hull plus 1,000 Tritanium would cost the Tritanium ~500k each. A BPC's adjusted price is the original's and would swallow P. Freezing on the contract keeps a reopen from re-pricing history |
| Internal transfers and swaps are not purchases (review 2026-09-27; corporation rule narrowed 2026-09-28) | A wallet buy whose seller, or a contract whose issuer — or, when issued ON BEHALF of a corporation (`for_corporation`), whose issuer's corporation — is one of ours (`ledger.internal_ids`) is `internal` (ESI names the issuer's corporation on every contract, so a corpmate outside the pool selling personally is a purchase); a contract where the pool also gave items, or price − reward ≤ 0, is a `swap`. Both are listed under Purchases with the reason and write no line | The common "alt buys at Jita, contracts to the main at 0 ISK" gives k = 0 and records the units twice — the wallet buy plus the contract — halving the realized unit cost. Mirrors the Ledger's own `internal` flag |
| Recover the buys the Ledger used to drop (review 2026-09-27) | The open that creates `buy_transaction` resets every wallet-transactions cursor once, so the next pulls re-walk the wallets | Up to v1.28.1 the cursor already covered history whose buys were thrown away; without a reset the current cycle's pre-upgrade purchases would never arrive and Remaining would overstate, inviting a second purchase |
| A blueprint copy never holds a contract's price freeze back (review 2026-09-28) | `Allocation.complete` = every received item that CAN be priced is; a BPC (raw_quantity −2) counts as 0 for the freeze and stays flagged in `unpriced_items` | A BPC is never priced (C10.3), so a kit contract (BPC + minerals) never froze and re-split its price by the live quote ratio on every pass — an executed run's lines, its realized cost and the Ledger's cost vintages moved with the market long after it closed |
| Pre-plan purchases on a covered raw fill its stock slice first (review 2026-09-28) | Lines dated at or before the run's `planned_start` fill the slice (oldest first, capped at `stock_qty`, at their own landed price) and never count toward `f_r`; the rest follow direct → covered → stock **Still valid under revision 6 (2026-09-28):** the cut (`planned_start`) now moves on every ESI update, so after an update nearly every line of the cycle is pre-plan — correct, since the re-plan counted it as stock | A window can open before its plan (the newest plan's opens at the last execution; a superseded plan's purchases move on), and the plan nets on-hand units into the slice. Counting them toward `f_r` pushed the raw off an ore the plan still buys whole, so the ore re-normalised onto its siblings while the slice kept charging its share — the ore counted twice |
| Matching runs on every window change; a Buy-tab view matches only on changed inputs (review 2026-09-28) | `assign_purchases` also runs after planning a run, discarding one and removing a character (besides the ESI update, complete / reopen and the Count buys toggles); a superseded run's tab reads none of its lines; the view trigger fires only when the pass's inputs differ from the last successful pass | A re-plan left the old run's lines in place, so its tab showed Bought beside "collects no purchases"; a deleted character's buys kept costing runs; and every view of a run whose window holds no costed purchase took the write lock for a full pass |
| A sales-off owner's feed gaps are worded as purchases (review 2026-09-28) | With Count sales off and Count buys on (the upgrade default), the Ledger's degrade note for a wallet or contracts gap says the Buy tab's purchases may be missing, and how to stop the read | C7 reads those feeds for the buy side; the note blamed missing sales for an owner whose sales do not count |
| A purchase at neither market hauls at a default inbound rate (user ruling 2026-09-28, revision 4; supersedes the venue rule of the R5/R6 row above and "no location → hub") | `buying.purchase_venue`: Jita 4-4 → hub, the configured structure market → structure, any other station or structure, a contract handed over elsewhere, or no location → `other`, hauled at the new Settings rate `freight_in_default_isk_per_m3` (default 0, not seeded), persisted per run like its two siblings. A new `run_purchase` venue, a fourth `blend_purchases` bucket and a third freight leg "Inbound freight (other locations)"; the Buy and Profit tabs badge it *elsewhere* (the Buy tab names the solar system). The CHECK is widened by a one-time table rebuild at schema 12. A settings save re-runs the matching pass. **Interpretation pending user confirmation (contract A4 / A17, §11), not part of the ruling:** the rate covers every purchase, wallet buys included, not only contracts; and "C-J" is the configured structure market's id, not the C-J6MT system | The Jita and structure rates price two specific courier routes; a contract picked up in some other system, or a buy at another station, is neither. The user asked for contracts; the implementer applied it to every purchase because the rate is about where the goods sit, and read "C-J" as the market's structure id (a location's system is resolved only best-effort) — both to be confirmed. Known cost: while the rate is 0, buys at other stations and structures — which revision 3 charged the Jita / structure rate — carry no freight |
| Any bought compressed ore covers the raws it yields (user ruling 2026-09-28, revision 4) | The matcher writes a purchase of an ore the plan did not choose as one `delivered` line per raw (`via_type_id` = the ore): whole batches at the asserted yields, the ore's landed ISK (price × converted units + venue freight at the run's rates + the refining tax, ore only) split by landed plan value; the remainder under a batch stays an ore line outside the plan. Plan-chosen ores (surplus included), ice and a zero-yield kind are never converted. Per record, not per hangar stack. Frozen on an executed run once written (a contract's while its k holds). The Purchases section annotates it with units and landed ISK, the tax not shown apart | The user buys whatever ore a seller has, so leaving it "outside the plan" left its minerals on the buy list and priced at the ladder once refined. Doing it in the matcher means every reader — Remaining, Multibuy, Bought, realized cost — takes the ore in unchanged. Ice is out of scope and not refined at the ore yield. The per-record under-conversion is under one batch and keeps the freeze and the annotation per record. The lines keep only a landed price, so the tax is not recoverable for the annotation |
| A raw refined from an unplanned ore is never pre-plan (2026-09-28, revision 4) | `costing._pre_plan` returns False for a line with `via_type_id`, whatever its date **Superseded 2026-09-28 (revision 6):** hangar compressed ore now counts as its raws, so `_pre_plan` is a pure date test with no via special case (see "Hangar compressed ore counts as the raws it reprocesses into") | The plan ignores hangar compressed stock, so ore bought before `planned_start` was not netted into Need, unlike a pre-plan raw. Accepted over-reduction: ore refined BEFORE the plan had its raws netted, and Remaining drops by them until the next plan |
| An executed run's ore conversions are kept apart from its lines (review 2026-09-28, revision 4) | `run_purchase_refine` holds every executed run's refined lines per (record, ore); the freeze reads it beside the via lines, keeps a group while its record is not costed, and clears every non-executed run's rows | Reading the freeze only from the lines lost it whenever a pass stopped costing the record: a Count buys off/on round trip (two clicks) re-converted an executed run at the current yield, tax and prices and moved its realized cost and the Ledger's cost vintages. Same principle as the contract price freeze on `buy_contract`, which already outlived the toggle |
| One compressed tag per Buy-tab row (user ruling 2026-09-28, revision 5) | A covered raw's Item cell carries only the "N via compressed" badge, the ores it is reprocessed out of in its title — the "from … — not a row of its own" footnote is gone; the Bought cell folds every via-ore share into one "via compressed" badge, each ore's units and landed ISK in its title. Venue badges, the strip's count badge and Purchases are unchanged **Kept by revision 6** (the "Bought" cell is now named Purchased) | A raw covered by a dozen ores stretched the tables: the footnote made the Item cell taller than the row, and one `via <ore>` badge per ore widened the Bought cell. The tooltip keeps every fact the text carried (Tooltip Ledger Rule) |
| An executed run keeps the structure market it was planned against (review 2026-09-28, revision 4) | `index_run.structure_market_id` is persisted at plan time; an executed window classes its purchases against it (NULL: the live setting); the open run follows the live setting | Revision 4 made the venue depend on the live structure market, so switching it reclassed history: an executed run's buys at the old structure became `other`, hauled at the default rate (0 by default) instead of the run's persisted structure rate, and left its Null Sec Market Share, while their frozen via lines kept the old freight. The rates were already vintaged per run for exactly this reason (C2). The hub needs no vintage: every region's hub station is Jita 4-4 |
| One live run per buying cycle (user ruling 2026-09-28, v1.29 revision 6 R1) | **Partly superseded 2026-12-04: ⟳ Update from ESI no longer re-plans — only ▶ Plan / ▶ Re-plan does (see "Planning is its own button").** The open run (`buying.collecting_run_id`: the newest run while not executed — the same run the matcher files purchases under) is re-planned IN PLACE on every ⟳ Update from ESI and by ▶ Plan index run: `engine.plan_index_run(…, replace_index_run_id=)` keeps `index_run_id` and `run_number`, moves `planned_start` to the fetched_at of the snapshot the plan read (never later than now — costing's pre-plan cut must not pass purchases that snapshot never saw; review 2026-09-28), rewrites the run's items, pipeline attribution and invention rows in one transaction behind a guarded UPDATE (not complete, still the newest), and keeps its `run_purchase` / `run_purchase_refine` rows. A new run is created only when none is open (after Mark executed); executed runs are never re-planned; Reopen makes the newest executed run open again. `index_run.opened_at` (first planned) keeps the cycle's first buying window where it was. The ESI update's order is snapshot → sales / buys → prices → re-plan → matching; the re-plan is skipped with a flash note when no run is open, the snapshot did not refresh in that request, or there is nothing to plan from; both routes share one input builder (`_plan_inputs`). **Amended 2026-09-29 (revision 7):** the stop rule (review B1's default — skip once any final had a job started after the run was last planned) is gone; see the 2026-09-29 row below | Every tab should read the cycle as it stands now, from the stock, jobs and prices just pulled — a plan made hours ago tells the user to buy what is already in the hangar. One run per cycle keeps purchases, costing and the run number stable across re-plans (~1.6 s each). The guard sits inside the write because a Mark executed can land during the plan. `opened_at` exists because moving `planned_start` would otherwise empty the first window and drop the cycle's purchases from costing on an install with no executed run |
| Slot pools are always the configured pools (user ruling 2026-09-28, revision 6 R2; supersedes the 2026-08-20 multi-cycle slot netting) | `snapshot_from_state` returns the Settings pools unchanged; `_multi_cycle_overhang` and its horizon read are gone; `index_run.manufacturing_slots_available` / `reaction_slots_available` persist the settings' pools. The install check and the stock-aware backfill work against that pool. `esi_snapshot.job_ends` is still stored; the per-character `include_job_slots` toggle stays but only gates the active-job count (relabelled **Count active jobs**) | Jobs already installed this cycle drop out through stock — their output counts as in progress — so subtracting them from the pool as well counted them twice once the open run is re-planned mid-cycle. Consequence, intended: after part of the cycle is installed a re-plan's "jobs to run now" assumes every configured line is free; the Industry Jobs caption says so |
| Hangar compressed ore counts as the raws it reprocesses into (user ruling 2026-09-28, revision 6 R3) | At the top of `plan_index_run`, `industry.refined_equivalents` credits each raw with `batch_output(units // portion_size, m, yield)` per hangar compressed ore / moon ore / gas at the asserted yields — the matcher's convertible predicate, so never ice; not gated by the Settings toggles; one floor per material over the hangar total. The plan runs against a copy of the snapshot with the credit in `on_hand` (every reader sees one figure); `index_run_item.on_hand_qty` includes it and `on_hand_from_ore_qty` records it (an ALTER under schema 12). The Buy tab's On Hand and the Stockpile's On hand titles name it. `costing._pre_plan` returns to a pure date test | Ore bought but not yet refined is the minerals it will become; ignoring it told the user to buy those minerals again. Keeping the credit inside `on_hand_qty` leaves the deficit dialog, the install panel and the Stockpile identities valid unchanged. Known limit: an ore bought earlier in the cycle that the re-plan chooses again keeps its ore lines, and its credited raws' stock slice stays at the plan's effective cost |
| The Buy tab reads Required · On Hand · Remaining · Purchased (user ruling 2026-09-28, revision 6 R4; the user's request "make it Required, On Hand, Remaining, Purchased") | Row columns Item · Required · On Hand · Remaining · Purchased · Ladder · Δ; the strip and every group subtotal carry the same four. Required = `deficit_qty + on_hand_qty + in_progress_qty` while the deficit is positive, else `target_stock_qty` (`web._required_of`); On Hand = `on_hand_qty + in_progress_qty`; Remaining = `recommended_buy_qty + compressed_covered_qty`; Purchased = the cycle's lines, landed, with the units beyond `costing.purchase_basis` named as next cycle's stock. The strip's On Hand ISK is capped at each row's Required; in the strip's and each group's Required ISK a row the plan BUILDS counts only what it holds plus what it buys (review 2026-09-28 — at the ladder the built units would inflate Required by the market value of the build); Purchased stays landed. The raw Required title names the purchase margin as the Settings' current value, which the run does not persist. "Need" and "Bought" appear in no visible label; the ore sub-table reads Ore · Remaining · Purchased · Ladder · Δ (removed 2026-09-29, revision 8 R2b). Ladder · Δ are kept after the four named columns (a rename and reorder, not a removal) | The user reads the tab as a shopping sheet: how much the cycle takes, how much is there, how much is left, how much was bought. Required is derived so that Required − On Hand = Remaining exactly for a raw with a deficit (the sourcing pass splits the deficit into direct + covered); `cycle_need_qty` would have broken that on nearly every raw, since a raw's buy is sized on its target. Where they differ (stock above Required, a buildable's built share / alchemy / unmet units, unsourced units) the plan's figure wins and the title says why. The cap keeps a Tritanium hangar from dwarfing the strip |
| Purchases are never subtracted from Remaining (user ruling 2026-09-28, revision 6 R4; supersedes revisions 3–4's post-plan netting and revision 5's New stock column) | The page subtracts nothing from the plan: Remaining and every Multibuy block are the plan's buy on its own venue split. `web._reduce_shares`, the pre-plan / post-plan Remaining rule, the via-ore pre-plan exemption and revision 5's half-built New stock column, strip badge and helpers (`_new_stock`, `_new_stock_excluded`, `_units_since`) are removed; `web._plan_snapshot_cut` stays as the On Hand title's "as of". `costing.bought_cell` keeps its arithmetic; the page reads only its purchased figures, Ladder and Δ. **Known limit, the review's default (B2), pending the user's confirmation:** a purchase still in transit (a courier from Jita) is in no tracked system's assets, so every re-plan lists it again in Remaining and the Multibuy until it lands; the caption, the Multibuy text and an `in transit?` badge on the open run's rows with Purchased > 0 and Remaining > 0 say so | Every ESI update pulls the purchases and the stock together and re-plans from that stock, so anything bought that reached a tracked system is already off the plan's buy; subtracting the purchase as well counted it twice. Revision 5's column tried to explain the gap between the plan's on-hand and today's snapshot — with the plan kept live there is no such gap to explain |
| This cycle's installed finals count; no re-plan stop rule (user ruling 2026-09-29, v1.29 revision 7 — "the real fix"; supersedes revision 6's B1 default) | Final jobs started inside the current buying cycle are this cycle's wave; the plan sizes the rest; every ESI update re-plans the open run. The cut: `web._cycle_cut`, from `buying.buying_windows` (open run → its window's lower bound; none open → the last Mark executed; no run → None, the full wave). `esi.refresh_state` records `job_starts` as `{type_id: [[start_date, units], …]}` per manufacturing / reaction job, delivered jobs of the last 90 days included (`include_completed=true`; recorded there only); `engine._installed_this_cycle` sums the units started strictly after the cut, parsed on both sides; `engine._final_wave` gives Phase 4 and the feedback loop one remainder (`wave_left + max(0, component share or draw − free_stock)`); `installed_qty` is persisted on every row and keeps a consumer "holding jobs" for R7; whole-copy finals count the wave in whole copies and size the rest in exact runs; `costing.hull_cost` adds `installed_qty` to the executed run's hulls; Industry Jobs keeps a final with installs listed with an `installed N/M` badge. Known limits: finals installed after Mark executed (or within PC/CCP clock skew) count toward the new cycle, which under-plans, and the Profit tab counts them on both executed runs; on the first cycle, finals installed before the first ▶ Plan are planned again; with R2's configured pools a re-plan after the installs fill every line lists a slot-limited final's rest as jobs to run now and the executed run counts it as started (pending the user's ruling — **both Profit-tab limits resolved 2026-10-24**, see "Executed-run Profit tab counts the hulls ESI shows installed"; the relisting itself stands, §11). Fix pass the same day: `index_run_item.requested_qty` / `wave_qty` persist the wave the engine sized against, so the `installed N/M` badge and the deficit dialog agree with it for whole-copy finals | Revision 6 stopped re-planning once the finals installed because the plan ignored its own final jobs and would have planned the wave twice — which froze the live plan for the rest of every cycle. Counting this cycle's starts makes the re-plan correct instead of suppressed. Delivered jobs must count or an end-of-cycle update (a Hulk runs ~22.9 h of a 24 h cycle) re-plans the whole wave; the `_cycle_need` seed and the R7 predicate must not see the installs as lost demand, or a fully installed wave would drop every stage below it (a scratch plan went from 52,763 runs to 0) |
| The Purchased cell carries no tags (user ruling 2026-09-29, v1.29 revision 8 R1 — "for the purchased column, remove the tags") | The cell reads `<units> @ <average landed unit>` (or —) and nothing else; every source `web._line_sources` returns — Jita, the structure market, elsewhere (where), a contract (title or id, k, where handed over), the one via-compressed share (each ore's units and landed ISK) — is one ` · <units> <label> (<detail>)` clause of the cell's title, after the landed total, with the over-buy note last. The Item cell's badges (via compressed, unsourced, unpriced, alchemy route, built, not on the buy list, in transit?) and the Purchases section are unchanged | The badges stretched the column and restated what the Purchases section already lists record by record; the cell answers "how many, at what", the tooltip "from where" |
| A group's Multibuy is one plain list; compressed ore lives in Multibuy All alone (user rulings 2026-09-29, v1.29 revision 8 R2 + R2b — "the straight no compression, just the item list with no jita vs c-j6 differing lists"; "the only place that matters is the multibuy all") | Per group ONE read-only textarea (`web._group_multibuy`): one `name qty` line per row with Remaining > 0 at its Remaining, in the table's order — a covered raw at direct + covered, unsourced units included — no market split, no ore line, no reprocess checklist; "Multibuy — N items to buy". The per-group compressed-ore table (Ore · Remaining · Purchased · Ladder · Δ) and every context key that only fed it are removed; a group names an ore only in tooltips — a covered raw's "N via compressed" tag title (the ores the plan picked) and the Purchased title's via-compressed clause (an ore the pool bought that the plan did not pick, R1). Multibuy All is unchanged (two per-market blocks with the ore lines and the checklist). A plan-chosen ore's purchase stays in the strip's and its group's Purchased ISK exactly as before and is listed under Purchases; realized costing is untouched | The group list is a checklist of what each family still needs, as the materials themselves; the market split and the ore substitution are the plan's buying tactic, which Multibuy All carries once for the whole trip. Known cost: pasting a group's list buys a covered raw direct, at the raw's price — Multibuy All is the plan's cheaper route |
| The Buy tab's groups collapse under one Input Materials section (user ruling 2026-09-29, v1.29 revision 8 R3 — "the item group shall stay collapse under a main header of Input Materials") | One top-level `details.section` (`data-key="buy:inputs"`, open) headed "Input Materials — N groups · remaining <ISK>" wraps every group; each group is a nested `details.section` with an `h3.subhead` summary (row count + the four subtotals), rendered without `open` and marked `data-default="closed"`, keyed `buy:inputs:<label>`. base.html's section-state script stores "open" or "closed" on every toggle (as before); on load only the value that differs from the section's default takes effect — "closed" for a default-open section (as before), "open" for a `data-default="closed"` one. Page order stays strip → Multibuy All → Input Materials → Purchases | The tab opens on what to paste; the groups are the detail to drill into. New keys under `buy:inputs:` so an "open" stored under the old group keys (the script stored it whenever a user closed and reopened a group) cannot reopen a group that now defaults closed |
| A covered raw's direct purchases move it by what they change (pre-release review 2026-09-30, P1) | `_purchase_math.covered_cost` prices a v1.29 row's direct term as `direct_landed_isk + own.landed_unit × direct − plan_blend.landed_total`: the lines' blend against the plan's direct buy, as a delta against the same blend with no lines. A pre-v1.29 row, whose `plan_direct` IS that no-line blend, keeps the plain `own.landed_unit × direct` | The engine lands the unsourced part of a direct remainder at the hub rate whenever a Jita ladder exists ("Remainder at marginal"); `blend_purchases` splits the whole remainder by the filled units' hub/structure share. On a thin book split with the structure market the two differ by unsourced × m³ × (hub rate − share-weighted rate), and the old swap moved the row by all of it on the first unit bought (−42.8 M ISK on the review's Hulk case). Keeping the gap out of the lines' reach restores the documented no-op. Alternative not taken: haul the unsourced part at the hub rate inside `blend_purchases` (it would also change every plain row's blend). Known cost: the gap stands even once every direct unit is bought |
| A new run's planned_start is the snapshot it read, too (pre-release review 2026-09-30) | `engine._insert_run_row` stamps `planned_start` with the replace's expression — the Snapshot's `fetched_at`, or `datetime('now')` when there is none or it reads later than now — and `opened_at` with `datetime('now')`. A new run's `planned_start` can therefore precede its `opened_at` and the previous run's `completed_at` | The usual cycle turn (⟳ Update → Mark executed → buy → ▶ Plan) creates the run from the pre-execution snapshot; stamping now classed purchases made after Mark executed as stock the plan had netted, and an immediate second ▶ Plan moved the cut backwards. The buying windows read `opened_at`, so the first window still opens at the click |
| A stale plan from before v1.29 blames no skipped re-plan (pre-release review 2026-09-30) | **Superseded 2026-12-04: no update re-plans any more, so every stale plan reads the same and `stale_legacy` is gone.** When the open run is older than the newest ESI snapshot and its `opened_at` is NULL (no v1.29 build has planned or re-planned it), the Buy tab's caption, Remaining title and Multibuy All text say the plan was made before Magoo re-planned the open run on every ESI update (or that update could not re-plan it) and point at ▶ Re-plan or ⟳ Update; with `opened_at` set the skipped / failed wording stands | Every open run carried over from v1.28 is older than updates that never re-planned anything, so the first view after the upgrade named a skipped re-plan and a flash that never existed |
| Planning is its own button; the ESI update never re-plans (user ruling 2026-12-04 — "decouple the index run update from the ESI update. Make it a separate button on the index run page"; supersedes the update half of revision 6's R1) | `/esi/refresh` is the snapshot pull, sales pull, alchemy settle, price refresh, purchase matching and net worth capture — `_replan_open_run` is deleted. `POST /run` (unchanged: stored snapshot + price cache, no network, in place while a run is open) is drawn by one macro (`m.plan_button` over `web._plan_action`) on the Index Runs list, the open run's Industry Jobs and Buy tabs, and still on the dashboard. `web._stale_since` (newest `esi_snapshot.fetched_at` > `planned_start`) drives the "plan is behind the update of …" copy on those pages; the update's flash says "run N not re-planned — ▶ Re-plan run N on Index Runs applies this update" | The user chooses when the plan moves: an update taken to refresh the Ledger, prices or net worth no longer rewrites the buy list and jobs under them. Cost: between an update and the next ▶ Re-plan the open run's Remaining / Multibuy can list units already in the hangar, purchase matching reads the older plan, and a for-sale alchemy hold is created or resized only at the re-plan (the settle still runs on every update) |
| ▶ Update stock keeps the decisions; Re-Plan @ Today's $$$ re-decides behind a pop-up (user ruling 2026-12-11 — "there is a cost when I have to stop my index run and go buy new materials when I update"; "Instead of re-plan, make it update stock. The other button will be Re-Plan @ Todays $$$"; splits the ▶ Re-plan of 2026-12-04) | `POST /run` takes `mode`: `stock` re-plans the open run in place with its decisions taken at the run's saved price set (`index_run_price_set` → `engine.with_price_inputs`) and Phase 7.5 alone filled at today's book (`plan_index_run(fill_snapshot=)`); `prices` — the default — is the re-plan as it was and saves the set. `GET /run/preview` feeds the pop-up from a `persist=False` plan and writes nothing; Apply is the `mode=prices` POST. No stickiness inside a re-decision: Re-Plan @ Today's $$$ still prices owned inputs at the market | Rejected: counting owned inputs as free when comparing routes (on the 2026-12-11 replay it would have kept 46 Promethium Mercurite jobs worth 80 M each over 48 Ferrofluid jobs worth 120 M — about 2 B forgone; ~95% of the Mercury returns from the reprocess either way) and a percentage switching threshold (the user judges the trade in the pop-up instead of tuning a setting). Freezing the price INPUTS rather than pinning each decision keeps the engine's phases untouched and is what the replay measured |
| Executed-run Profit tab counts the hulls ESI shows installed (user ruling 2026-10-24 — "I want the profit tab on index runs to reflect the jobs that were actually installed"; installs beyond the plan's figure count too) | `costing.hull_cost`: `hulls_per_cycle` = this pipeline's share of the final units whose jobs the durable `industry_job` record (schema 13, §6) shows STARTED inside the run's buying window `(lo, hi]` (`buying.run_window` — the window its purchases are filed under), statuses active / paused / ready / delivered, never cancelled / reverted; pro rata to the cycle demand where another pipeline consumes the final, rounded up, NOT capped at the plan (`share_installed`); `hulls_planned` keeps the plan's count (`runs_allocated × portion + installed_qty`, capped as before); `HullCost.hulls_from_esi` says which figure Units are. Where `store.jobs_covered(lo, hi)` is false — the logged ESI pulls (`industry_job_pull`, each reaching 90 days back) do not chain over the whole window: a run executed before the record existed whose cycle the first pull's history did not reach in full, an idle gap longer than the history, a run executed after the last pull, a legacy inverted window — the old started figure (`install_runs` else `runs_allocated`, × portion, + `installed_qty`) stands and the tab says so. The ESI-sourced figure is "as of the last ESI update" (`store.last_job_pull`, shown in the note): installs after it and before Mark executed count once the next update records them (the same review). `esi.refresh_state` upserts every manufacturing / reaction job it sees (every status, so an earlier-active job stops counting once cancelled) through the `job_starts` filter and dedup; `installed_qty` / `job_starts` keep their planning role. The Profit tab: `short` badge + the plan's count on hover where fewer were installed, the plan's count on hover alone where more, and the "How this is computed" note names the figure's source. Resolves the two 2026-09-29 Profit-tab limits (a late install counting on both runs; the relisted rest of a slot-limited final counting as started). `SCHEMA_VERSION` 13 | The started figure was the install check's, which counts the plan's own buys as available, so a job the Industry Jobs tab listed counted as started whether or not it was installed — a real material shortfall never lowered Units — and a re-plan after a partial install relisted the rest as startable, bringing the count back to the plan's. The user's installs are an ESI fact (the plan is advisory; ESI is the ledger), and the same window rule that files purchases files jobs, so no hull counts twice. A durable record rather than the snapshot's `job_starts` because ESI forgets a job 90 days after it completes and the snapshot keeps five pulls; rather than re-stamping `installed_qty` at Mark executed because that would lose every job installed after the last update. Uncapped because a hull built is a hull built, at this per-hull cost; the Ledger sells what exists |
| Index Runs list: opening Buy total, revenue and profit per run (user ruling 2026-10-24 — "add to the index header page a revenue and profit total for each index run. I want the buy total to reflect how much needs to be purchased when the index was first made") | `index_run.opening_buy_total_isk` / `opening_buys_unpriced` (ALTERs under the unreleased schema 13) are the opening plan's `Σ recommended_buy_qty × price_snapshot` and unpriced count, stamped by `engine.plan_index_run`'s INSERT path only and never by the in-place replace; `/runs` shows them as Buy total (the live sum, badged `latest`, on runs opened before the columns) while the run's own pages and the wallet check keep the live figure. Two new columns, Revenue and Profit per cycle: an executed run's from its Profit tab's cards (`web._profit_cards`, factored out of `_run_profit_context`) through `costing.cycle_totals` — net proceeds at today's quotes and profit — with `N unquoted` where finals lack a quote; the open run's from Planning → Profit's what-if (`web._whatif_cards`, factored out of `planning()`), badged `est.`; a superseded plan's a dash, an executed run with nothing attributable a dash, a row whose costing raised a dash (logged — the list never fails as a whole); the realized tooltips say whether the units are the ESI job record's or the plan's started figure (`hulls_from_esi`), and name the Profit tab's stat, since the Ledger's "Revenue" is gross. Live on every load (0.4 s per executed run at 43 pipelines) | The list's Buy total was the live sum of the current plan, which the v1.29 in-place re-plans shrink as bought stock lands (run 2 read 2.56B beside run 1's 335.6B), so it no longer answered "what did this cycle ask me to buy"; the opening figure is not recoverable after the fact, hence a stamp at the INSERT. Revenue and profit reuse the two existing profit computations rather than a third definition, so the list, the Profit tab and Planning → Profit agree to the ISK (since 2026-10-31 the open run's row also carries its own for-sale hold at today's quote, which Planning → Profit — hulls only, no run to read — does not); the estimate for the open run because every row should carry a number and the what-if already exists |
| Alchemy blacklist (user request 2026-10-30 — "a blacklist for alchemy types so they will not be run", checkboxes under the alchemy settings) | `alchemy_blacklist (composite_type_id)`, keyed like `refdata.alchemy_routes`; a "Never run" grid of the 17 routes, each labelled by its unrefined product ("Unrefined Ferrofluid" — user wording 2026-10-30, no sub-label), inside the Settings form, saved with it behind a hidden `alchemy_blacklist_present` marker so a form served without game data never clears it. `_alchemy_pass` skips a blocked route before the candidate loop (no savings move, no for-sale job, no comparison stamped); `_add_alchemy_ids` prices nothing of its own; unrefined stock on hand still credits the composite | Keyed by the composite because that is the routes' key and survives SDE drift; stock credits kept because an item in the hangar is stock whatever the user thinks of the route; the marker because unchecked boxes never post |
| Alchemy for profit (user request 2026-10-30 — "fill any empty slots with alchemy runs ranked via profit selling the intermediates in jita", after the normal chooser and the alchemy steps) | A profit tail at the end of `_alchemy_pass` over the `spare` the savings moves left: every unblocked route is costed for SALE — net Jita proceeds per composite unit (`costing.net_proceeds_per_hull` over the HUB quote at the configured basis; user ruling 2026-10-30, the Profit tab's convention, over the best buy order) against the route's landed cost with recovered goo credited landed where the chain buys it, else at its own net proceeds — ranked by profit per slot and placed greedily under the ONE `max_alchemy_jobs_per_type` (user ruling 2026-10-30, over a second cap or none) and the savings moves' fuel test. Jobs are added for sale on the formula's unrefined row (`alchemy_profit_jobs`, `alchemy_sale_net_unit`, `alchemy_route_unit_cost`); the composite row is never credited. Needs Enable Alchemy. Industry Jobs tab: `for sale` badge, Savings / profit column, the sell share in the reprocess checklist, a Sell in Jita panel and a For sale stat. `SCHEMA_VERSION` 14 (settings flag + the run-item columns `alchemy_profit_jobs` / `alchemy_sale_net_unit` / `alchemy_route_unit_cost` / `held_for_sale_qty` / `held_from_credit_qty`, the tables `alchemy_blacklist`, `alchemy_hold` and `alchemy_hold_release` with its three indexes, and `industry_job.end_date` / `completed_date`) | The user asked for idle reaction slots to earn: the savings pass only ever converts coverage, so a pool with no cheaper route left stood idle. Additive and uncredited because the output is sold, not stocked — crediting it would shrink purchases this cycle's consumers draw and double-count against the deficit; the hub quote because it is what the Profit tab and Ledger already call revenue; one cap because the user already tunes it and the jobs are one formula's installs either way; recovered goo at net sale where the chain never draws it because a landed credit would price goo the user has to sell at what they would have paid to buy it **Amended 2026-10-31 (rulings (a), (h) below):** the tail's capacity nets this cycle's still-running reaction jobs out of `spare`, the Production Blacklist stops a for-sale route, a route with an unpriced bought input is skipped, and the stored route cost is kept across a re-plan that buys nothing of the route |
| For-sale hold (user ruling 2026-10-31 — "does the app know … that the sell in jita quantities need to not be included"; "it should only last for the index run it was built on plus one more") | `alchemy_hold` per (run, composite), written by every persisted plan from `engine._planned_holds` (replace, never add); `_apply_targets` hides each live hold's remaining units from the composite's unrefined credit in flight first and, for an executed run's hold only, then its hangar stock — an open run's jobs have not delivered, so its hold never eats existing chain stock — never the recovered goo, never more than is there (`held_for_sale_qty`); live = runs with `run_number ≥ MAX executed run_number` (`store.live_alchemy_holds`), so marking N+1 executed drops N's; reopen revives it; superseded / discarded runs never count **Superseded 2026-10-31 (review of the same day, rulings (a)-(h) below):** the hold is anchored to the job record (`holds.py`), the life is delivery-based, the bite is pool-then-hangar for live holds alike — see the rows below | Without it the planner read the sale pile as chain stock and under-built the composite for a cycle, then ran short once the pile sold. A hard two-run life bounds the opposite failure (a stale hold hiding real stock and over-building forever); on the user's numbers the 720 h jobs land near the end of run N and sell during N+1, so "plus one" is the natural bound. Replace-on-re-plan because the open run is re-planned on every ESI update. **The review showed every one of those premises failing on the real cadence**: the hold followed the plan's proposal (re-plans inflated it 34×, a quote swing deleted it with its sale history), the open run's own hold fed back into its re-plan (two plans alternating on every update), and the pile left the hangar for the market before any sale was observed |
| Hold released by observed sales, persisted per sale (2026-10-31) | `ledger.settle_alchemy_holds`: wallet sells and finished item-exchange contracts we issued (the Ledger's rules — Count-sales owners, no internal buyer, courier never; `attribute_contract` for the contract's price) dated after the oldest live hold's run opened, matched oldest run first and written to `alchemy_hold_release` with the sale's id, price and location (a sale over two holds = two rows); idempotent; run after the ESI update's sales pull, before a plan, and by the pages that read holds. A **Mark sold** form adds a 'manual' release — stock freed, no revenue **Amended 2026-10-31 (rulings (d), (e) below):** delivered holds only, a per-hold sale window, (sale, hold, composite) idempotency, by-hand marks replaced by the observed sale, an optional price on Mark sold; the pages never write | Read-time matching over the live holds alone double-counted: a sale that released run N's hold would re-release N+1's once N expired. Persisting the match makes every sale count once, keeps an expired hold's history for the Ledger, and needs no state beyond the sale ids the Ledger already stores. Chosen over a hold-level "sold" flag because partial sales are the norm |
| Ledger and Profit tab show alchemy for sale; the headline totals include it (2026-10-31) | Ledger: an **Alchemy sales** section from the release rows (net by venue, cost at the hold's route cost, profit; the units still held at today's quote) — in none of the finals' totals, charts or Top 10s. Profit tab (executed run): an **Alchemy for sale** table per composite (planned, sold + realized net, still held at today's net quote as an estimate, cost = planned × route cost, profit); `costing.cycle_totals(cards, alchemy)` folds its cost / proceeds / profit into the cycle figures and keeps `alchemy_*` apart for the "incl. X alchemy" sub-text; the Index Runs list's Revenue / Profit therefore include it (the open run's estimate adds its own hold at today's quote); Planning → Profit's what-if stays hulls-only **Amended 2026-10-31 (ruling (c) and the review):** Planned is the ESI-anchored `for_sale_qty` (the proposal only as a badged fallback), an expired remainder earns 0 and keeps its cost ("returned to stock"), units sold without an attributable price are valued at today's quote and badged, a live no-quote remainder's cost is left out, cost excludes by-hand unpriced units, releases are costed at their own `unit_cost`, and Planned = Sold + By hand + Still held on every surface | The user asked that the Ledger and Profit tab reflect alchemy for profit. Folded into the headline so "profit per cycle" is the cycle's whole profit, and named beneath so the per-hull figures stay legible; the what-if has no run and no hold to read. Cost of goods is the plan's route cost per unit (the figure the sale was judged by) rather than a lagged chain cost, since an alchemy route is a single stage priced landed at plan time. The 2026-10-24 ruling ("the Profit tab reflects the jobs actually installed") applies to the alchemy line as it does to hulls: the plan is advisory, ESI is the ledger |
| (a) The profit tail's capacity is the free lines (user ruling 2026-10-31, after the review) | `spare_tail = spare − reaction jobs started this cycle still active / paused / ready` (`store.running_jobs_started_after` over `industry_job`, the cycle cut as for installs; no cut yet → every running job); the formula's jobs started this cycle count toward the shared cap (`installed_jobs_started_after`). R2 (configured pools) is unchanged for every deficit-bounded consumer | R2's premise — installed jobs drop out through stock — is false for for-sale jobs, which have no deficit: on the production copy one post-install re-plan listed 582 for-sale jobs into a full pool and rewrote the hold to 6.36 M units (review #0, #49) |
| (b) A hold lives through delivery plus one full run (user ruling 2026-10-31) | `holds.py`: live while any for-sale job of the hold is in flight, then while at most ONE executed run completed at or after `delivered_at` (ESI's `completed_date`, `end_date` for older records); `expires_after` = the first such run + 1; Reopen of that run revives it; a superseded run's hold is expired, so Reopen refuses while a newer planned run exists | On the user's cadence (reactions installed the day before Mark executed, 720 h jobs, ~33-day cycles) a run's pile lands 2–4 days before the next run is marked executed, exactly when the run-number rule dropped it (review #121); a count over `index_run` needs no special case for delivery between runs |
| (c) An expired hold's remainder returns to stock (user ruling 2026-10-31) | Profit tab / Index Runs: estimate 0 for the unsold remainder once the hold expired, route cost kept, row badged "returned to stock" | The jobs ran and the chain got the units — the next run's smaller buy list shows the benefit; valuing them at today's quote forever double-counted (review #10) |
| (d) Mark sold takes an optional price (user ruling 2026-10-31) | `alchemy_hold_sold`: settle first, then spread the quantity oldest-first over the composite's delivered live holds whichever page posted it, one 'manual' row per hold with `unit_price` = the entered ISK per unit (realized revenue, no fee or freight term) or NULL (neither revenue nor cost); each row has an undo; a confirm names the target run; an observed sale of the same units later shrinks the manual rows instead of spilling | A by-hand mark without a price turned a recorded sale into a loss (review #31); the user works on the open run's page while the previous run's pile is what sells (review #101, #33) |
| (e) Observed sales release delivered holds only (user ruling 2026-10-31) | A sale counts against a hold iff the hold's for-sale jobs have delivered (`delivered_units > 0`), dated from the first delivery to the hold's expiry (a contract by `date_issued`), up to the delivered room not yet observed; units beyond stay unassigned as ordinary chain-stock sales; live or expired holds alike, oldest run first; one row per (sale, hold) with an upsert for a hold whose room grows | Chain-surplus sales were releasing the open run's hold before its pile existed, so the real pile later counted as chain stock (review #116, #9, #59, #63); a pile cannot be sold before it is delivered |
| (f) The route cost is re-stamped after fill pricing (user ruling 2026-10-31) | `engine._restamp_route_costs` after Phase 7.5: each for-sale row's inputs the plan BUYS outright at their rows' fill-priced landed average (`costing.ladder_landed_unit`), built rows at the Phase 1 landed quote, recovered goo the same way; ranking and candidate selection stay at the Phase 1 quote; the hold's `route_unit_cost` is frozen with its anchors once installs exist | On production the ladder premium was 3.9 % of the expected for-sale profit (review #120): a cost of goods that disagrees with the Buy tab is not what the plan pays |
| (g) For-sale jobs are cut first (user ruling 2026-10-31) | `_ration`: an alchemy row's for-sale runs are a third pass over what the chain's consumers left; the pool-overflow trim cuts for-sale jobs first, lowest profit per slot first; `alchemy_sale_split` already reads a cut as the for-sale share | A short goo ladder was cutting chain reactions in proportion to make room for optional for-sale jobs (review #20, #50, #87) |
| (h) The Production Blacklist stops for-sale routes too (user ruling 2026-10-31) | The profit tail skips a route whose unrefined product or composite `_blacklist_checker` rejects (per-item list or category); the Settings help says so | A type the user marked "buy, don't build" was still getting reaction jobs for sale (review #88) |
| Reopen and Discard respect the hold (review 2026-10-31) | `run_reopen` refuses while a newer PLANNED run exists ("discard run N+1 first"); `run_delete` refuses a run whose holds show a job installed after the row's anchor (a frozen row) or any release | A reopened run that is not the newest has no buying window, so its hold could neither be read from ESI nor expire; discarding a run with installs cascaded its sale history away and handed its installs to the next run's baseline as chain stock (review #113, #56) |
| Net worth: whole account, per-owner toggle (user ruling 2026-12-03) | Every authed character and member corporation, every asset everywhere; one **Count net worth** toggle per owner on the ESI tab, default on, honoured at capture AND at read time; a snapshot taken while an owner is off carries its value rows forward from the latest snapshot that has any (`networth._carry_uncounted`, review 2026-12-05) | The user asked for the whole account with a toggle to count each owner or not; reading the toggle over stored per-owner values keeps the graph free of cliffs when one is flipped. The carry keeps that true after off → updates → on: without it those snapshots held nothing for the owner and drew a dip of its whole worth that never healed; with it the stretch reads flat at its last recorded figures |
| Net worth: Jita sell for everything (user ruling 2026-12-03) | Jita 4-4's cheapest sell from one pull of The Forge's sell book; never CCP's average / adjusted price | The user's ruling ("jita sell for everything. Not average price"). The last-known-price carry is an implementation choice (§11) |
| Net worth: structure-market fallback (user ruling 2026-12-04) | A type with no Jita sell order takes the configured structure market's cheapest sell; on neither, 0 and listed as unpriced | Offered strict Jita-only instead, the user said "Keep the fallback" — capital hulls have no Jita market and would otherwise count 0 |
| Net worth: a snapshot is whole or not written (2026-12-03) | Any non-403 feed failure or a failed price pull aborts the capture; 403s are recorded as gaps | A partial sum would draw a false dip that never heals — a missing point is honest, a wrong one is not |
| Net worth: unrefined and compressed at refined value (user ruling 2026-12-05) | `networth.refine_recipes`: unrefined products and compressed ore / moon ore / ice / gas are valued at their reprocessing outputs × the Settings yields at Jita sell (ore less the reprocessing tax), not at their own listing | The user's ruling — these are held to be refined, and their own market quote (thin, or absent for unrefined products) misstates them |
| Net worth: a stored quote counts for 7 days (review 2026-12-05) | `networth.PRICE_MAX_AGE`: a `jita_sell` / `nw_structure` row prices a type only while its `fetched_at` is within 7 days of the capture; order Jita (this pull, else stored within the age) → structure (plan row or this update's pull, else stored within the age; a copied plan row keeps the plan's fetch time) → unpriced | The last known price never expired: a type listed once at Jita 4-4, even absurdly, kept that price for good and never reached the structure fallback. A week still bridges "the last order was bought out for a day" |
| Ledger: the 1-day view is the last 24 hours (review 2026-12-05) | `ledger.window_bounds`: for 1 day `since_ts` = now − 24 h (every windowed read filters on it), `since` = that instant's UTC date, label "last 24 hours", charts one bar per UTC date touched (two, said in the caption). 7 / 30 / 90 / 365 / all stay calendar-aligned exactly as before | Day-aligned, "1 day" was "since midnight UTC" — one hour of sales at 01:00 UTC — while the same drop-down entry on the Net Worth tab is a rolling 24 hours. The longer views keep day alignment so filter, axis and bucket count agree |
| Net worth: the capture reuses the sales pull's orders and contracts listings (review 2026-12-05) | One `esi.raw_capture` block spans the snapshot step and the sales step; the Ledger files each OPEN orders / contracts listing its fetcher returned whole (raw ESI rows) and `networth.gather` reads those before fetching. A listing cut short or never asked for is not filed and is fetched by the capture; a 429 there is still a failure, never a gap | The capture asked the same rate-grouped endpoints seconds after the Ledger did, without the 429 retry — one 429 and the whole-or-nothing capture wrote no snapshot. Reusing is fewer calls, not a looser rule: only a 403 is a gap |

---

| Special orders — no purchase for the pipelines' gap (user ruling 2026-12-17) | An order that takes a pipeline's working stock on a tight date leaves the pipeline short for that run: its jobs wait and the stock is rebuilt, "like spinning up". Only what the ORDER itself is short of is bought | The first build bought the pipelines' shortfall just in time so their jobs still started. The user did not want purchases appearing on the Buy list on the order's account ("don't automatically put it on the buy list") — a stable buy list matters more to how they work (they buy for weeks, install once) than a run of full pipeline output. It also removes a cost that sat in neither side's profit figure |
| Special orders — stock vs as late as possible (2026-12-17) | Build late: each stage starts in the latest run that makes the target; stock is taken only at the level the date forces, plus stock no pipeline needs | The stockpile is working stock (one cycle + the buffer): a unit an order takes while there is time to build it is a unit the standard line must rebuild or buy at once, for nothing |
| Special orders — buy vs build (2026-12-17) | An order's intermediate the market beats landed is bought, as standard work is | The 2026-08-20 / v1.26 rule stands for order shares: cheaper, and it frees slots |
| Special orders — a hull a pipeline also makes (2026-12-17) | Installs in the target run count to the order first; the pipeline gets the rest. The order's sale still shows in the Ledger as a pipeline sale | ESI cannot tell the order's jobs or sales from the pipeline's; the Ledger limit is accepted and documented |
| Special orders — sale fees (2026-12-17) | None: profit is sale price less cost | An order is handed over by contract or directly — the v1.33 contract rule |
| Special orders — reservations (2026-12-17) | A raised target on the row (`order_hold_qty`), not units hidden from stock | ESI counts a type, not units; the engine's one stock figure stays the hangar's, and a stage that never arrived shows as a deficit on the row it was meant for |
| Special orders — one row per item (2026-12-17) | An order's work is a tagged share of the run's merged row, not lines of its own | `index_run_item` is one row per type and the game's jobs are merged too; the Index Runs pages stay the one list |
| Special orders — blueprints (2026-12-17) | Decoupled from scheduling: the copy is assumed on hand when the hull job starts; invention demand lives on the Invention tab; bought-copy hulls are detected from the SDE (no market group on the blueprint, no invention source) with a per-line override | The user's spec; lab time and slots are not modelled anywhere |
| Special orders — a delivered order and the open run (review 2026-12-17) | The open run keeps planning a delivered order it already carries until it is executed; a cancelled order is released at once | The run's shares are the order's cost record and the netting of its hulls out of a pipeline's count; a re-plan that dropped them lost both (the cost of a delivered order fell to its blueprint alone). Refusing "delivered" until the run is executed was the alternative — a reopened run would still have lost the record |
| Special orders — hull jobs started early (review 2026-12-17) | Credited from ESI in the run that owes the hull: jobs started after the line was created, in a covered executed window, in a run with no standard demand for the type | Otherwise the owing run listed the hulls and bought their components again and the line stayed owed for good. The three guards keep a job from being someone else's: older than the order, unseen by ESI, or a pipeline's own |
| Special orders — the hull blueprint's ME / TE (review 2026-12-17; **superseded 2026-12-18**: the line carries its own, below) | ~~A line writes `blueprint_setting` only for a hull no standard chain holds, and an owned original's only when the user changes it~~ A line never writes `blueprint_setting` | An explicit setting beats the intermediate defaults for EVERY plan: a pin written for a Covetor order changed the Hulk line's Covetor jobs and outlived the order — "no orders, identical output" broken by an order that no longer existed |
| Special orders — every blueprint figure is the line's own (user ruling 2026-12-18) | Runs / BPC, ME, TE, the invention choice and BPC cost are columns of the line, entered on its row for EVERY hull — a pipeline's hull and a chain's stage included. Nothing is read from a pipeline after the hull is added (a new line copies the pipeline's figures once, as its starting point), and nothing is written on the pipeline or the blueprint. A plan runs the line's hull jobs at the line's figures: its own jobs on the row (`PlanItem.order_groups`: runs, jobs, ME per line; `_draw_calculator` draws them at the line's ME and the row's standard runs at the blueprint's), never sharing a job with standard runs; a row only an order builds takes the line's Runs / BPC and TE for its window | "I dont want it to pull from the pipeline input page. Make each input one that can be inputted on this page." The first build had a pipeline's hull follow the pipeline outright (one `blueprint_setting`, one merged row of jobs) — sound for the planner, but the order then could not be given its own copies, cost or research without editing the pipeline. Separate jobs is also what is installed: an order's copies and a pipeline's are different blueprints. Copying the pipeline's figures once keeps a new line's numbers where they were (verified on the user's capital order: cost and profit unchanged to the ISK shown) |
| Special orders — the plan builds what still fits (user ruling 2026-12-18) | A stage that can still start in the run being planned or later is built; only what the date leaves no time for (and stock does not cover) is a date-forced purchase. The "cheapest cut" comparison is removed (`orders._LinePlanner._cover`) | The first build bought an item itself, in the run it was needed, where that cost less over building than the purchases building it forced further down. On the user's orders that dated the purchase of 88 finished Neurolink Protection Cells in index 5 in place of their three missing inputs in index 4 — 1.67B cheaper, and not what the user expects of the plan: "As a rule, instead of buying the plan will try to build starting the latest possible. Shouldent it only give a list for the next index?" With the rule gone, everything the index runs cannot make is expressed where it can be acted on: on hand at the next index |
| Special orders — one build-ahead list for all orders (user rulings 2026-12-18) | One section, "To have ready by index N", for every open order together: the date-forced items with each order's share, buy cost against build cost, every job that builds them from raws (in steps, deepest first) and what those jobs buy, with one Multibuy. Worked out with the schedule, stored as one JSON row (`special_order_prebuild`), rendered as stored. The per-order dropdown of the same day is gone | "when I get large orders, I may decide to build the items from scratch outside of the index. I want a way to see what needs to be built initially that will allow the hulls to be completed on time" — and, asked whether per order: "should this be for all the orders back traced to the next index?" A batch of an input is built once for every order that needs it, and stock is handed out across orders in priority order, so only the sum is what is actually missing; the split by order stays on each row. JSON, not tables: it is a derived report rewritten whole with the ledger, read by one page |
| ~~Special orders — what an order has to buy to make its index is one list per order (user rulings 2026-12-18)~~ superseded the same day by the build-ahead list above | No dropdown per hull; one per open order — "Materials to buy to make index N" — listing ONLY the purchases the date forces, summed over its hulls by index and item, with today's cost and a Multibuy block per index. Raw inputs and intermediates the market beats building are counted in one line and never listed. `Stage.forced` (and the `forced` column of the ledger and of a run's shares) records which purchases the date forces | "I also dont need the drop down for each hull. I want a drop down showing the materials that need to be purchased to make the index deadline" — "for the entire order"; then, on seeing a first version that listed every purchase with the forced ones marked: "the materials to buy to make index is items that cant be built from raw's or the stockpiles in the planned index's. AKA I would need to purchase outside of the index planning to make it in time." The question while buying for a deadline is what the deadline itself makes you buy; raws and market-beaten intermediates are bought by every run whatever the date — listing them hid the answer. A market-beaten intermediate is left out even where there would be no time to build it either: the plan never builds it, so no date makes it a purchase. The scheduler knew which purchases the date forced (`forced_buys`) but kept only the count: the flag is that fact per stage |
| Special orders — a blacklisted hull (review 2026-12-17) | The order's units are built; the pipelines' draw on that row is still bought just in time | The exemption that lets the order build is the order's alone; left to the buildable rules the pipelines' units were built this cycle and their consumers installed nothing |
| Special orders — the target index is the order's (user ruling 2026-12-17) | An order is opened with a name, a nickname and ONE target index; its hulls are added afterwards and all share it. The target stays the index run the hull jobs go in — the ships come out during that cycle, which is the index the order is delivered in | The user thinks of an order as one delivery, not a date per hull, and asked to open it before choosing hulls. Asked whether "deliver at index 6" meant hull jobs in 6 or in 5, the user chose 6: no schedule shift. The line keeps a copy of the target (the store keeps it in step) so the planner reads what it always read |
| Special orders — a hull is set up like a Pipelines row (user ruling 2026-12-17) | Qty, Runs / BPC, ME, TE, the Invention select and BPC cost sit on the hull's row and save as they are changed; the BPC cost is the cost of ONE copy, spread over Runs / BPC. No blueprint "mode" to pick: the Invention select and the cost decide it | The user asked for the hull rows to work like the Pipelines page they already know ("invention dropdowns, bpc cost and so on"). The first build had a separate blueprint panel with a mode select and a cost per RUN — a second vocabulary for the same thing; per-copy cost with the same label as the Pipelines page avoids entering one figure two ways. Unlike a pipeline, an invention-capable hull starts invented (no decryptor): the request's Invention demand line must not wait for a click |
| Special orders — nickname (user ruling 2026-12-17) | The order's short tag on the run lists (`order: <nickname>`), the name where there is none; the full name is the tooltip and stays on the Special Orders tab | A descriptive order name is too long for a badge on every Industry Jobs and Buy row |
| Special orders — the install check serves an order's RUNS, not its rows (review 2026-12-18) | In the first pass only the runs that are an order's (its hull jobs still to start, the stages built for it); a shared row's standard runs go with the pipelines' — a final's by return, an intermediate's in proportion. A job on a row carrying an order's hull jobs holds the runs the line packed into it (`_runs_in_jobs`); a partial install walks the groups once (`_grouped_draw`) | Served whole, the Archon row's 6 pipeline hulls took Capital Drone Bays bought for the order and 7 of 10 ordered Nidhoggurs did not install — against "the order wins" and "nothing is bought for the pipelines' gap" |
| Special orders — an order's purchase is on top of the row's own (review 2026-12-18) | Phase 7 buys the order's units — capped at what this cycle's draw exceeds the stock by — without netting the row's own market purchase; the row's build-or-buy split walks the rungs behind the order's cheap units | The feedback loop had already taken those units off the row's deficit: netted again in Phase 7, one purchase served both and the row ended the cycle below target (7.5B under-bought on eight rows of one run) |
| Special orders — "the market beats building it" is as deep as the book (review 2026-12-18) | The scheduler buys the units the order books hold at or below the chain cost (`Pools.cheap`, per run, shared in priority order) and builds — or, where the date forces it, takes and buys — the rest | Ruling 2 keeps the v1.26 fill-aware rule for order shares; judged at the best quote, ~2,800 capital components were "bought" in later runs from books holding 64–134 units at that price, and nothing was built for them |
| Special orders — a reaction's full window is the row's rounding (review 2026-12-18) | A line asks a saturating reaction for the runs it needs; the plan row rounds to full windows once. A reaction only an order needs runs no full window | Sized per line, two lines each demanded a window's inputs: working stock taken and 48,714 Dysporite (1.21B) force-bought for windows no job would run |
| Special orders — estimates walk the order book (review 2026-12-18) | A purchase no plan carries yet is priced at the fill of the quantity the open orders together buy of the type in that run; the build-ahead list's cost to buy likewise; units the books do not hold are flagged (`thin market`) | At the best quote a 100-hull order of a thin item read 12.7% margin and planned at about 1% |
| Special orders — spare is what this run's standard jobs leave (review 2026-12-18) | Spare = stock above target plus the run's estimated standard draw (`_standard_draw`), not one steady cycle's | A claim on units the pipelines were about to use, held for an order 36 runs away, made the row rebuild them at once (1.07B of purchases) |
| ~~Special orders — hull jobs already started keep what they drew (review 2026-12-18)~~ Superseded 2026-12-19: "a line with hulls in build is planned whole" and "the sitting changes nothing", below | ~~For a due line's hulls installed this cycle the schedule neither takes nor buys their inputs again (`Pools.drawn`); the record of those inputs is the run's own, in proportion~~ | Re-planned after installing, a line asked for every component a second time — it took other lines' stock and put ~41B on the Buy list. Recorded as stock instead, the line's cost fell with the install |
| Special orders — the schedule follows the runs (review 2026-12-18) | Mark executed, Reopen and Discard work the schedule out again; the tab says when it is older than the last ESI update or a failed save; a delete marks the run that still lists the order (`orders_removed`) | The stored ledger described the run as it was: slipped hulls costed nowhere (13.9B), a build-ahead list for an executed index, and a deleted order's 254B of purchases left on a run with no banner |
| Special orders — the Invention tab and the pipelines' cost beside an order (review 2026-12-18) | An invented line shares a pipeline's section only where it invents the same way; a row the pipelines buy stays bought in their realized cost (`order_std_bought` persisted) | The line's copies were counted at the pipeline's runs per copy (5 for 40); a blacklisted hull an order built made the pipeline's cost drop the hull's price |
| Special orders — what is bought for an order stays bought (second check 2026-12-19) | The schedule is worked out against the hangar as the cycle found it: less the purchases since the run first carried an order (`run_purchase`, `index_run.orders_since`) that have landed — as far as the stock has grown past the highest it stood at a plan of the run (`orders_stock`) — and what is still to buy for an order is its purchase less those. A purchase on its way stays listed; stock with no purchase behind it is stock | The user's normal cycle (buy, ESI update, ▶ Update stock): a landed purchase read as pipeline stock — the line's "bought" became "taken from stock" and its cost fell by the whole premium of a date-forced purchase (116B of 981B), and the pipelines' gap came onto the Buy list in its place (5–10B more to buy after buying everything). Taken as landed as soon as recorded, a purchase still in transit made the rows re-make it |
| Special orders — a line with hulls in build is planned whole (second check 2026-12-19) | What the started hull jobs drew is added back to the stock the schedule sees (`_order_started`, `Line.started`); the line is covered as before the install and the part inside the jobs is marked (`started_qty`) | Shared out of the last plan's record instead, the record and the line's cost drifted with every ▶ Update stock (+364M over seven presses with 20 of 40 hulls in build), a line's own stock was handed out twice, and the job left to start came out a unit short per input |
| Special orders — Recalculate at the open run's prices (second check 2026-12-19; kept by user ruling 2026-12-20, question B) | While a run is open, ↻ Recalculate, an order save and the run-following refreshes work the schedule out at the prices that run was last decided at (`web._at_run_prices`, `engine.with_price_inputs`); only Re-Plan @ Today's $$$ moves it. The tab names those prices beside the build-ahead list and says when the price cache has been refreshed since — the lines' cost estimates are at today's (third check) | Once "the market beats building" counted units of book depth the two price sets disagreed on the user's own data with no price move, and the "not on the run yet" banner came back after every save |
| Special orders — an estimate is walked on top of the row's own purchases (second check 2026-12-19) | `order_estimate_totals` adds the open run's planned purchase of the row, and one cycle of the pipelines' need of a raw input in a run not planned yet | Walked for the orders' units alone, one thin input the pipelines also buy read 199M a unit where the plans paid 244M and more: Zirnitra ×100 showed +1.1% and planned at a loss |
| Special orders — smaller corrections (second check 2026-12-19) | The build-ahead list prices date-forced units behind the cheap ones and drops what has landed; an order's purchases on a row the pipelines build are blended over the orders' units; the Buy tab counts them as purchases of the plan; a deleted order's hulls return to the pipeline's count; the slot trim cuts a shared row's standard jobs in their own class; lines share a reaction window's slot; a delete marks the newest run; the out-of-date panel covers "no ESI update since the sitting", ignores lines with nothing left to schedule and survives a failed refresh after a delete | Each was reproduced on the real data or a constructed case by the independent check and its verifier |
| Special orders — the sitting changes nothing (third check 2026-12-19; **narrowed by the row on "this cycle's jobs" below: only jobs still in flight, since the run was first planned**) | The stock a schedule is worked out against is the hangar as the cycle found it for EVERY job of the cycle: what the jobs started since the cycle opened drew is added back (each job's own draw, from the ESI job starts), what they make is left out — an alchemy formula's credited output included — and the pipelines' pass and their draw estimate are measured against the same stock (`_jobs_this_cycle`, `_order_plan`, `_standard_draw`) | The user's sitting: every startable job installed, ESI updated, ▶ Update stock. The stages just installed for a later index were scheduled, and their inputs bought, a second time — Buy list 4.3B → 54.7B, 509 share rows changed (of 489 on the run), the build-ahead list back for the index just installed, every line's cost moved (all orders 990.8B → 972.2B) — and Mark executed froze that record. Now: shares, costs and the build-ahead list identical before and after |
| ▶ Update stock — a split it makes is kept, and what was bought is counted over the decision's own quantity (2026-12-19; found by the special-order review in the rule as shipped in v1.33.0) | A row ▶ Update stock splits for the first time has its split added to the run's price set (`store.add_run_price_splits`), and the cheap units a decided row's purchases took are counted over the quantity the decision walked, not today's smaller deficit (`_market_split`) | With no split on record the saved book was walked from the top at every press: Capital Capacitor Battery under the orders, 233 to buy and 227 to build, still asked for 123 after 337 were bought and built none. And a decided row whose bought share exceeded its build share bought the cheap units again once its purchase had landed (Capital Sensor Cluster: 18 more, none built); with no order at all, buying the whole list left 0.48B on three rows — now nothing |
| Special orders — "this cycle's jobs" are the ones still in flight, since the run was first planned (fourth to sixth round 2026-12-19/20, after the third, fourth and fifth check) | A job ESI shows delivered is history (`job_starts` entries of delivered jobs carry a third element; the wave rule counts them as before). The orders' cycle begins when the run was FIRST planned — the earlier of the run row's `opened_at` and the opening kept for the run's number (`run_opening`, written by every persisted plan; a Discard does not delete it), never before the last Mark executed; while no plan of the run has been made no job is set aside (`_order_cycle_cut`). The hull credit is taken first from the hull jobs that are not set aside. (Round four had the cycle begin at the open run row's `opened_at`: a run discarded and planned again after the sitting then lost every job of it — the fourth check's reproduction put 54B back on the Buy list. Round five took the last Mark executed unless ESI showed no job inside the executed run's own cycle: one stray, build-ahead or cancelled job in those weeks switched the Mark-executed-first handling off — the fifth check's reproduction: 107,668 units force-bought, 1,012.8B.) | Setting EVERY job since the cut aside took an item built ahead in the open run's cycle — the build-ahead list's own advice — back out of the stock (207 Capital Drone Bays built and in the hangar stayed on the list and on the Buy list), and with Mark executed clicked before the installs the executed run's stages came off the next run's stock twice (free stock 0, due lines scheduled late with 40B of forced purchases of units inside their own jobs) |
| Special orders — smaller corrections (third check 2026-12-19) | The Buy tab keeps a row an order buys on BUILT for Required ISK, the badge and over-buying, and counts only its purchases as the plan's; growth is measured past the stock's high-water mark; the purchases inferred from hull jobs in build are kept on the run; the rest of a partly started line is packed at the line's runs per job; the slot trim keeps an order's stage jobs at the length they install at; `mixed` is the install check's own word; the build-ahead list walks today's book from the top; the out-of-date panel ignores an order with no hull, does not claim "the sitting's stock" where the last update saw the jobs, and keeps a mark after any failed refresh (read whenever a schedule is on record); a delete marks every run that carries the order; the invention label counts owners by key and never lists a section's own; and after the third check: a for-sale hold's hidden credit is not taken off the stock again, the build-ahead cost credits what has landed to the earliest purchases, the Buy tab's Purchased total leaves out the pipelines' own purchases on a built row an order buys on (and says so), a pool cut stamps the jobs left, and a price set of another format is not named as the prices used | Each was reproduced on the real data or a constructed case by the second independent check and its verifier; estimates-4 of that check (installing hulls from a part-bought list raises the Buy list) turned out to be the slot-pool rule on a full pool and an install the hangar could not have fed — §11 (34) |
| Special orders — smaller corrections (fifth check 2026-12-20) | Of a composite's alchemy credit, ALL that a formula started this cycle accounts for is set aside, less only what the OPEN run's for-sale hold hides (`_cycle_credit`; the plan's own `holds.bites` are handed to the schedule); an alchemy formula in flight gives back what it drew; the Buy tab's row for a hull the pipelines buy beside an order reads Required as the pipelines' need plus the order's hulls and says whose purchase it is; a row whose order hulls are all installed quotes the plan's runs per job again; a price set with an infinity in it is refused like any malformed one | An older for-sale pile, delivered and reprocessed, has its hide taken out of the unrefined pool first — this cycle's chain formulas — and capped at what was left of the credit, the schedule set nothing aside: 316,703 Promethium Mercurite in flight read as stock on the user's data. The formulas' draw was never added back (their rows are added after the pass the orders are scheduled against), so after every sitting the orders read the fuel blocks low. A 2-hull order took the pipelines' 79 hulls out of Required ISK; the Special Orders page answered 500 for a set no build writes |
| Special orders — the rulings of 2026-12-20: what stays (questions A, B and D) | An ESI update never works the schedule out (A); ↻ Recalculate and order saves stay at the open run's saved prices (B); the scheduling rule stays — build late, stock only at the level the date forces — although a later target can then force more than an earlier one (D): the tight warning says so where it happens, and each open order shows what every index it could be moved to would force, the whole schedule worked out again (`orders.premiums`, `engine._order_target_options`, `special_order.target_options`) | A: the user presses ▶ Update stock after an update, which works it out. D: letting a later target take the finished item from stock was prototyped on the user's three orders and re-checked independently — the pipelines use that stock in the run before and cannot re-make it (the same orders take its inputs), so the purchase came back one run later on the finished parts (Beyond 1 at index 5: 16.4B less to buy over building in run 4, 60.6B force-bought in run 5, and a build-ahead list for the index already due); taken at once and held, it cost the pipelines that run's capital hulls (55 runs, 37B of margin). A line's own "earliest without buying" probe could not carry the advice: it read 5.8B where moving the order cost it 15.3B and another order 10.8B more |
| Special orders — the build-ahead list's items are off the Buy list, and the plan counts on them (user ruling 2026-12-20, question C; "Yes, keep counting") | What the date forces an order to get is asked for on the Special Orders tab alone. The run's plan counts on it — `PlanItem.order_ready_qty`, never inside `recommended_buy_qty` — in the slots, the feedback loop, the install check, the low-stock test and the fill; the Buy tab and the run page say how many items, and the list has a Multibuy of its own | The user builds such items ahead outside the cycle, or buys them from the list: on the Buy list as well they were bought twice (66B for one item). Netted out of the plan altogether, the order's jobs could not start, their slots went to the pipelines and 204B of other purchases took the list's place; taken off the purchase and nothing else, the orders' cost read 32.5B low. On the user's three orders the Buy list went from 845.4B on 178 rows to 589.3B on 151, every other figure of the plan, the schedule and the cost unchanged |
| Special orders — another order's ships are never an input (user ruling 2026-12-20, question E) | A pipeline's finished hulls may be taken as an input on a date-forced level, flagged `takes finished hulls`; the hulls started for the lines of orders still open are off the schedule's pools and off what the run's jobs may draw (`_OrderContext.ships`, `_job_stock`) | A Salvation line due now took the Archons built for the order beside it — each a capital hull, consumed without a word. The user would rather pull from the standard lines than buy |
| Special orders — bought stock stays costed as built; a missing install fee is the next run's (user ruling 2026-12-20, question F) | `costing._fee_filled`, in both walks (`hull_cost`, `order_line_cost`): read-time, nothing stored | Every "unpriced" mark on the Profit tab (4 lines × 40 pipelines × 2 runs) and on all the order lines came from run 1's four fuel-block rows, bought with no fee on record; it cannot recur (a bought buildable carries a fee since run 2). Pricing bought stock at what was paid was prototyped twice: the plan's fields read "bought nothing" once the purchases land and ▶ Update stock is pressed (178 buy rows → 1), and ESI's purchases cannot be assigned to the cycle they fed |
| Special orders — a ship nothing is known about starts at ME 0 / TE 0 (user ruling 2026-12-20, question G) | `engine.order_default_me_te`: the blueprint's setting, else 0 / 0 for a bought copy, else the chain's figure for a hull a pipeline's chain builds as a stage (the developer's reading of the ruling), else 0 / 0 | ME 10 entered for a blueprint that is really ME 0 buys a tenth too little and the hull jobs cannot all start; 0 / 0 for a researched one only buys too much |
| Special orders — the independent check of the rulings' build (2026-12-20) | An open order's ships are no chain stock of the row that holds them (`_chain_stock`, `_final_wave`), and hulls started early for a line not yet due are ships too; what jobs started this cycle are bringing of a type counts against its date-forced units — on the build-ahead list (`in_build`) and on the run's row (`order_in_flight_qty`); a pipeline's final on the list is not built again by its own row; the install check counts on ALL of the list's units; a late order's what-if row for its own index is the schedule as it stands; on an executed run the "to have ready" line, badges and tile are a record | Three checkers and three verifiers on the build of rulings C–G: 14 findings, 2 major. One changes the user's own plan from run 5 on (Beyond 1's 40 Archons no longer stand in for the Archons Beyond 3's Salvations are built from: about +21B on run 5's Buy list, and all 18 Salvations start at index 6 where 6 did); the others need build-ahead use or a shape the present orders do not have. Ruling E had kept an order's ships from every job and left them in the row's stock: a pipeline whose chain draws that hull neither used nor re-made them. Ruling C counted an outside build-ahead job's output twice while it was in flight — as stock on the row and as list units still to come — and the list went on asking for units already in build |
| Special orders — the second check, of the first check's own fixes (2026-12-20) | A stage the pipelines also make is packed as their row installs it (the row's Runs / BPC on the schedule's probe); what a job is bringing for the build-ahead list has drawn what it drew — the schedule is worked out again without that draw until the answer stands still (`_AHEAD_PASSES`); an open order's hulls stay its ships once every line is started (`_idle_order_ships`); the spare estimate and the purchase rules of a hull row the pipelines buy leave the ships out; on the pages an order says when its started hulls have left the hangar, `mark delivered` asks while they are in build, a row's tag names the units in build, the deficit dialog names the ships and an order's hold, and an executed run's panel and badges are a record. A THIRD check of that round (three checkers, three verifiers) then found the new hint crediting the wrong order on the user's own data — fixed: each line is read from the jobs of the run that started its hulls — and the row tags still sending the user to the list for units already bought (now: in build / to have ready / bought and in the hangar; a record on a closed run); the dialog's script is run in node by `tests/test_deficit_dialog.py`. Its other lanes (12 findings in all, 2 major) confirmed the round's claims on the user's cycle — the sitting changes nothing with the list had ready, the +1.119B of the stage-packing fix is exactly what the one-run jobs draw, no order hull is short through run 7 — and found two older defects off that cycle: with a hull's pipeline paused, a stage built of that hull was credited to a later line as early hull jobs — fixed (`_order_hull_settlement` takes a run's stage units off the pool) — and a stage on a row only the orders build is packed by the window where the row installs it on the hull line's copies — a rule for it was built and, after a FOURTH check (two checkers, two verifiers: 8 findings, 1 major) found three defects of its own in it, backed out and written up as limit (44). That fourth check also found the hint still blaming the wrong order, row tags calling units bought that the schedule no longer asks for after an order save (they say the schedule has moved on), and the dialog's whole-copies sentence on a wave that only an order's units raise. The loop that settles what is built ahead runs until it stands still. A FIFTH check (one checker, one verifier: 4 findings, none major) found the hint's replacement rule wrong again for two orders of one hull at one sitting: the hint no longer credits a shortfall to any one order (per hull type, shown on every open order that holds finished hulls of it, with what of it must be that order's own). A SIXTH (hint lane: 6 findings, none major, the numbers true on every state the index rule allows) had the badge's count worded as a floor, the netting of a run with no job record corrected, and the line started in two runs and the mixed-record case pinned. Documented, not changed: a sitting without the list ((22)), inputs bought on the run for an outside job and a job larger than the list ((10)) | Three checkers and three verifiers on the first check's fixes: 19 findings, 3 major. (1) Older, on the user's own orders: with the game's once-per-job rounding an Archon stage packed by the time window drew a few Capital Drone Bays more than the schedule had built, and one Nidhoggur of 60 and one Zirnitra of 100 started a run late — read as rationing slack until a verifier emptied the hangar on paper. Run 4's Buy list is 590.465B with the fix (was 589.346B). (2) Caused by the first check's own fix: an outside job's output counted against the list while its inputs were still added back; where the inputs are list items themselves the Buy list stood 30B higher until the job was delivered. (3) An order handed over and not marked delivered goes on reserving its hulls — which also keeps ANOTHER order's line from that hull type and has the row make them all again (40 Archons, some 60B): ruling E stands, the order now says so |
| Special orders — spare stock is claimed only within reach (user ruling 2026-12-20, question H) | A line takes stock no standard line needs — and a claim an executed run held for it — only from the last plan in which building the item instead would have to start (`orders.in_reach`: need − lead − the depth of the item's own chain ≤ N); a type outside every standard chain at any distance; a remembered claim its line's walk leaves unused lapses; where the rule would cost a line more than taking the stock (the orders' own jobs fill a slot pool and a build is pulled earlier) the line is planned without it (`orders._plan_line`) | Claimed for an order many runs away, the claim was held run after run, and a hold is a raised target: the pipelines re-made the stock at once and bought its inputs (the user's three orders moved to index 40: 939 units held, 0.43B of the next three Buy lists bought some 30 cycles early, the units idle until then). With ONE order far off and the others near the effect is larger: the old rule claimed for the far order the spare stock the near ones leave, and the next single run's Buy list was 12.7B (Beyond 3 the far one, at index 12 or 40 alike) to 21.0B (Beyond 1 the far one) higher — which order is far decides it, not how far; a shift in timing and composition, not a saving. Within the depth of the chain nothing changes — the user's orders at their real targets plan identically — and a far order leaves the standard plan as it is. "This run or the next only" (need ≤ N+1) was measured and dropped: it starts a deep item's inputs before the item itself may be claimed (0.108B bought a run earlier for orders at index 6). Under either form stock goes to the line whose need comes within reach first, whatever its order's priority, and is then held for it (§11 (30)). The draft was checked independently twice before it went in (2026-12-20: three minor findings on the rule and one on the docs, then five and two) — the walk without the rule, the claims that lapse and the tie-break on forced units come from those checks — and once more as applied (two nits, both wording) |
| Special orders — a cancelled order's started hulls go to the pipelines' books (user ruling 2026-12-20, question I: "Yes, books only") | `costing.hull_cost` leaves the HULL lines of cancelled orders out of what it nets from a pipeline's count (the order's hulls on the row — not what the run built as its stage, see the next row): the Profit tab's Units and profit and the Index Runs list count them as the pipeline's. Nothing else moves — `engine.order_started` still credits them to the line, a hull no pipeline makes stays plain hangar stock, no plan changes. With it: a cancelled order's heading shows what was spent and no profit; `reopen` asks first where runs started hulls for the order; both confirmations of the order form go through `dialog#confirm` | On an executed run cancel was delivered under another name: the 80 Archon, Phoenix Navy Issue and Moros Navy Issue hulls of the user's Beyond 1 stayed on the cancelled order's books and their pipelines read 0 built, `short` (run 4: 885 hulls / 75.9B against 965 / 128.3B), although they are sold as pipeline output and the Ledger books those sales as the pipelines' — and it depended on timing (cancelled before the run's last press, the pipelines had them). Also handing a hull no pipeline makes to another open order of it ("books plus the Nidhoggurs") was measured and not taken: 13.6B off the next run and 9.9B back on the one after, the other order still charged in full, and a reopen then takes the hulls back from an order that has built on them |
| Special orders — a stage is counted as far as the row built it; a cancelled order keeps its stage (independent check of ruling I's build, 2026-12-20) | `store.stage_built` — `installed_qty + deficit_qty − wave_qty` of the row, capped at its `build` shares — is the ONE figure `costing.hull_cost`, `engine._order_hull_settlement` and the Special Orders hint take off for a stage (`store.order_stage_built`). `hull_cost` nets it whatever the order's status; only a cancelled order's hull shares are released. The cancelled line's note, the `spent` title and the reopen question say "where a pipeline makes that hull"; the Profit card's over-plan note names a cancelled order as a reason; an order cancelled with no executed run reads `nothing started` | The share is what the SCHEDULE dated; on a pipeline's final the row nets it against its free stock and builds the rest (elsewhere the scheduler claims the stock itself, role `held`, and the share is the built part). Taken whole, a stage the hangar covered took the pipeline's own hulls off its Units with every order open (twelve unsold Archons: 0 of the pipeline's 6 counted, 927 hulls / 40.1B on run 5 against 933 / 43.3B) and a due hull line's jobs off its credit; released at a cancel, stage hulls already inside the order's hull jobs were counted as the pipeline's (+28 hulls, +14.4B on run 5). The row's own figures were chosen over a new column and over the run's allocated runs: they keep "the stage first" on a row short of slots or a short sitting (limit (9)) and leave a whole-copy overbuild with the pipeline. Not taken: netting each order's CREDITED hulls instead of its planned ones (limit (36): two orders of one hull in one run, a short sitting) — the count would then read the settlement for every card |
| Special orders — what a run built as a stage is recorded with the run; the page asks the RUN whose hulls a pipeline counts (second independent check of ruling I's build, 2026-12-21) | Mark executed writes `run_stage_built` — one record per plan row, written once (`store.stamp_run_stages`); `costing.hull_cost` reads the row's record before working the figure out, `store.order_stage_built` lays the records over what it works out. `web._order_hull_books`: of a line's started hulls, the ones a pipeline's count takes are those of runs the hull's own pipeline was attributable on (`index_run_item_pipeline`) — the cancelled line's note, the cancel message (it now counts them) and the reopen question follow it; a cancelled order no executed run recorded reads `nothing on record`; the short-count note on a Profit card names an order's hulls and input hulls. `tests/test_confirm_guard.py` runs the guard against a dialog that does not block, both event phases with the spinner listener, Escape and Enter | The stage figure was read from the orders' shares, which cascade away with the line: removing a line — the documented way to hand back part of an order — or deleting a delivered or cancelled order to tidy the list, after the consuming sitting, restated the executed run upward (18–28 hulls, 9.7–14.4B on run 5) and, where no pipeline built the stage type, credited the consumed units to a later line as early hulls. A column on the plan row was the other way to keep it; a table keyed by the row is additive and needs no scan. Recording at Mark executed (not at the delete) covers every way a line can go, and leaves an order deleted while the open run lists it with no record — its stage, built for nobody, is the pipeline's. Not done: telling a stage that was used from one still in the hangar (ESI cannot say whose hull job drew a hull) — a stage built in an executed run stays off the pipeline's count either way (limit (36)). Tried and taken out: bounding the figure by the stock the cycle found (the orders' hold less the free stock before the cycle's jobs), which would make a whole-copy leftover no stage at every press — with an order's own hull job drawing the same row that cycle the stock is not free, and the bound read 1 of a stage of 3; the whole-copy case stays limit (9). `pipeline_hull` had asked the pipeline table, so a pipeline added after the run — or paused when it was planned — made the page promise a count no card shows |
| Special orders — the third check of ruling I's build (2026-12-21): early hulls, shared rows, what a delete does to the books | `engine.order_hull_runs` says how many of a line's started hulls were started EARLY (`early`); `web._order_hull_books` → `(taken, plain, shared)`: early hulls are plain (no pipeline's chain held the hull in the run they started in — that is what makes them the order's), the rest are a pipeline's where the hull's own pipeline is attributed on the due run's row, and `shared` where another pipeline is attributed on that row too. The cancel message, the cancelled line's note and the reopen question hedge the count where `shared`; "no pipeline has this hull on its books for the run" replaces "was making"; the order's delete question and the line's remove question name the hulls a delete puts on the pipelines' books — "although handed over" for a delivered order; where hulls have started the open order's question no longer advises a cancel "to keep its figures" (a cancel moves the same hulls: it keeps the order's history), and both questions say "share" on a row two pipelines share (fourth check, the same day: wording only). `tests/test_confirm_guard.py` builds its dialog from base.html's own markup, finds nothing for a selector the markup does not have, and counts an exception in the guard as a failed case | Both lanes of the check would ship the round; these are its named changes. Early hulls had been asked of the DUE run, where the hull's pipeline can have a card that never counted them (paused in the run they started in); on a row another pipeline is attributed on, each pipeline that makes the hull counts its share of the installs, rounded up, and a chain that only draws the hull counts none — the cards move by a hull more than the order's count (two pipelines of the hull: the older pro-rata rule, their sum can pass what ESI shows by a hull) or by far fewer (a chain's share of the row is on no card); a pipeline deleted since has no card. Left as documented limits: the due run's Units read short by a line's early hulls while its order is open (`hull_cost` would have to read the settlement for every card), and a stage on a row no pipeline builds whose jobs were delivered and collected before a ▶ Update stock that came before Mark executed (limit (9)). Put to the user and RULED the same day (next row): deleting a DELIVERED order puts hulls that were handed over on the pipelines' books (run 4 of the review data: +80 hulls, +52.4B), and the delete question says it |
| Special orders — a deleted order's hulls are the pipelines' on the books, delivered or not (user ruling 2026-12-21: "What it does today is good") | Deleting an order, or removing a line, takes its shares with it, and `costing.hull_cost` nets only the hull units of lines that still exist — so the hulls runs started for it count as the pipelines' on the Profit tab and the Index Runs list from then on, whatever the order was: open, cancelled (they were there already) or DELIVERED. The delete and remove questions name them ("— although handed over" for a delivered order). What a run built as the order's stage stays off the pipeline's count, as at a cancel (the run's record). No code changed with the ruling; `test_a_deleted_orders_hulls_are_the_pipelines_whatever_it_was` pins it | Asked after the third check measured it: a delivered Beyond 1 deleted to tidy the list restates run 4 by +80 hulls / +52.4B — hulls that were handed to the customer. The other way was put to the user and not taken: keep a delivered order's hulls off the pipelines' books after a delete, by recording them with the run's row as the stage is. A delete means the order never was, and its hulls are the pipelines' output; keeping the order keeps them on its own books |
| Special orders — hulls on hand (2026-12-17) | Never claimed: an order always builds its hulls | The target index is defined as the run the hull job starts in; finished hulls of a pipeline are bound for sale |

## 11. Open Items

- ~~Capital ship handling~~ — resolved: exact-quantity builds, structure-market
  sell quotes, and a dedicated fee pair all exist (v1.5/v1.6 + 2026-08-15 row).
- ~~Market price source~~ — resolved: ESI throughout (adjusted prices, Jita
  4-4-filtered regional orders, v1.6 structure market).
- **Special orders — known limits** (2026-12-17): (1) a hull a pipeline
  also makes: the order's sale is read by the Ledger as a pipeline sale
  (accepted, user ruling 3); (2) an order that takes working stock costs
  the pipelines output: for that run their jobs start only as far as the
  remaining stock feeds them (by user ruling, nothing is bought in its
  place), and the line is only told so by its `takes pipeline stock`
  badge and the run's `limited by` flags — the lost hulls are not
  counted anywhere as the order's cost; (3) the order is costed the
  stock it takes at that stock's vintage, as a pipeline hull's inputs
  are — not at what re-making it later costs, and as the run it lags to
  BUILT it also where that run bought it (user ruling 2026-12-20: a
  missing install fee is the next run's, §7); (4) a line's own stock is
  the plan's record (`build` less `own` rows of executed runs), not a
  count of the hangar: a stage the user never installed shows as a
  deficit on the row it was meant for and is made up there. Only the
  hull job's own draw is settled against the job record — a run that
  starts fewer hulls than it owed leaves that share of the components
  the line's own and costs only the started share
  (`engine.order_hull_runs`); (5) an order
  hull that is also an intermediate of a standard chain is treated as a
  final for the one run it is due in (buildable, never bought, exact) —
  the standard share of that row follows; where the blacklist has the
  pipelines buy it, only the order's units are built and the rest is
  bought as usual (`order_std_bought`, review 2026-12-17); (6) the
  Invention tab's "too close" is one test (due in the run being planned,
  no copy on hand): lab time and lab slots are not modelled; (7) slot
  levelling only looks at the orders' own jobs — a pool the pipelines
  fill is the allocation's business, where the order's jobs go first;
  (8) a job longer than the window is not netted from later pools (the
  standing ruling R2), so an order's multi-cycle stage holds a slot the
  plan still offers; (9) hull jobs started early are recognised only
  where ESI can speak for them and nobody else could own them (§7) — an
  early job of a hull a pipeline's chain also holds, or one the logged
  pulls do not cover, is not credited: start an order's hull in the run
  that lists it, or move the line's target to the open run first. A line
  not yet due is only WARNED of its early jobs and keeps building its
  components until the target is moved. What a run built of the hull
  type as another line's stage comes off the pool first — what the ROW
  built of it (`store.stage_built`: a stage the row's free stock
  covered takes nothing off): where fewer
  jobs of the type went in than the run planned, the stage is taken to
  be whole and the hull jobs short — ESI cannot tell a stage job from a
  hull job of one type, so a stage share that was cancelled or never
  installed reads as hulls not started (sixth check 2026-12-20: 18
  stage Archons cancelled, the hull line read 22 of its 40 started),
  and the plan makes the difference again as hulls. The same reading
  takes whatever else went in past the pipeline's wave for the stage,
  up to its share: jobs the user added on the row, and — on a final
  built in whole blueprint copies whose stage the hangar partly
  covered — the rest of the copy, once a press after the sitting has
  re-rounded the wave (10-run copies, 6 requested, a stage of 18, 12
  in the hangar: two copies go in; the pipeline counts 14 of the 20
  where the run is marked executed straight after the sitting and 10
  where ▶ Update stock was pressed first — none of the user's finals
  that feed an order is built in copies). Two more of the kind (third
  check 2026-12-21, both older than ruling I): while its order is open,
  a line's hulls that were started EARLY come off the count of the run
  that owed them although its jobs were not among them — a pipeline
  that makes the hull reads short by them there (4 of its own in, 3
  early: 1 of 4) until the order is cancelled, or it or the line is
  deleted — the pipeline's own hulls then come back onto that run's
  count, and no message names them; and a stage on a row no pipeline builds, whose own jobs are DELIVERED
  and collected before a ▶ Update stock that comes before Mark
  executed, is hangar stock to that re-plan — the schedule claims it,
  nothing is recorded as built, and a later line of that hull is
  credited its units as hulls started early (install and mark executed
  at one sitting, as the cycle is meant, and it cannot happen); (10) the open run's record of a
  line is derived again at every re-plan — from the hangar as the cycle
  found it (§7: with what this cycle's jobs drew and without what they
  make, less the purchases that have landed). It rests on ESI's records.
  What was bought by an owner whose buys are not counted, or traded
  outside the market and contracts, is stock like any other: the line's
  record then says "taken from stock", its cost is the stock's vintage,
  and what the order took from the pipelines' stock comes back onto the
  Buy list as the pipelines' gap (units of it already inside hull jobs
  in build are taken as bought, and stay so while the jobs are in
  build). A purchase "has landed" as far as the stock has grown past
  the highest it stood at an earlier plan of the run, so one that lands
  while as much of the item leaves the hangar is not seen — the plan
  goes on listing it, and is short by what left. A job's draw is worked
  out from the blueprint figures on record and the job's run count: a
  copy whose ME is not the one entered, or a job of a type the plan
  does not hold (an alchemy formula the plan proposed is worked out
  from its route's own blueprint), moves the stock "as found" by the
  difference, and hull
  jobs of a due line are counted as the schedule packs them rather than
  job by job (a few units where they went in split differently). A plan
  that carries NO order's share forgets the run's purchase tracking, so
  an order added back in the same cycle reads what had landed for the
  earlier one as stock. Only jobs still IN FLIGHT are "this cycle's".
  One DELIVERED before the run is executed is in the hangar and counts
  as stock from the next plan on — built ahead, that is the point; for
  a job of the sitting delivered early it means the lines' records are
  worked out again from that stock: other lines may take it as stock or
  spare, shares, costs and purchases move, and an item can come onto
  the build-ahead list for the open index (the user's cycle delivers
  nothing before Mark executed). What a build-ahead job still in flight
  is bringing FOR THE LIST has drawn what it drew — not added back
  (second check 2026-12-20, §7); the rest of such a job, and any job of
  an item the list does not ask for, is read as a job of the sitting
  with its inputs added back (an input another line needs now can read
  as on hand until it is delivered), and an alchemy formula's draw is
  never split this way — one
  started BEFORE the run was first planned, between Mark executed and
  the next plan, is in flight like any older job: its output counts as
  stock at once; inputs
  BOUGHT on the run for a build-ahead job, seen landed by one plan and
  used by the job before the next, go on being read as a purchase in
  the hangar — the line that takes that input reads so much less stock
  of it, and where that input is itself on the build-ahead list the
  list asks for less of it than is needed, by what the purchase exceeds
  the stock left, until the run is executed (check of 2026-12-20: 711
  to 1,600 units short on three inputs of one outside job) — and the
  rows set out to build those units in-cycle, a run late for the date:
  on that job the Buy list stood 13.6B higher and the orders' cost
  14.0B higher, in flight and delivered alike, until Mark executed
  (third check). Bring the inputs of a build-ahead job in from outside
  the run's purchases where that is possible. A job that makes MORE
  than the list asks leaves the Buy list at its figure without the job
  until it is delivered (1,000 for 664: 19.9B above the delivered
  plan, which counts the 336 extra as stock): build what the list
  asks. Where the inputs of a due line's hull jobs were brought in
  outside the purchase record, the first ▶ Update stock after the jobs
  start still reads the previous plan's record and the second settles
  (0.08B, 40 rows on one constructed case). Mark executed BEFORE the installs — all of them, or part-way
  through a sitting: the late jobs are history for the next run as long
  as that run is first planned AFTER them (the orders' cycle begins at
  a run's first plan, which a Discard does not move — §7); with the
  next run planned BEFORE the last run's jobs go in — also where that
  plan is discarded again: its first plan stays — they are taken for
  the new run's sitting, and what they made for the lines comes off the
  stock twice: the new run force-buys units that are inside those jobs,
  and although its Buy list recovers once they are delivered, the
  forced purchases stay on its record and in the lines' cost. The way
  out is to Reopen the executed run and mark it executed again AFTER
  the installs: a first plan older than that Mark executed is
  forgotten, and the next run starts afresh. Either way they count as the
  new run's WAVE — the wave counts from the last Mark executed — and
  the lines due in the executed run are scheduled again, in build (the
  cut's own limit: install first, then Mark executed). On the very
  first run the wave counts from the run row's own opening, which a
  Discard does move: a first run discarded and planned again after its
  sitting has its finals planned a second time, as without an order;
  (11)
  marking an order delivered with hulls still owed stops it at the next
  run — the open run that carries it still lists what it owes; (12) an
  order's hull jobs are its own jobs on a row (2026-12-18), but the
  row's WINDOW — the job time and Runs / BPC the standard runs are
  packed at — is the row's one figure: on a row shared with standard
  jobs it stays the blueprint's TE and the pipeline's copies for the
  STANDARD runs (the order's jobs hold the runs their line packed into
  them — review 2026-12-18; a row only an order builds uses the
  line's);
  two lines of one hull on a row the orders alone build share the first
  line's TE and the tighter Runs / BPC; (13) the open run's Industry
  Jobs line for a shared hull shows the row's totals — the order's jobs
  and the pipeline's are one line, tagged, not two; (14) a line's cost
  for stages the open run already lists is that run's record until its
  next ▶ Update stock, so a figure changed on the order shows first in
  the build-ahead list (the schedule) and in the cost only after it;
  (15) the build-ahead list counts NO stock below the short items — an
  input on hand is the pipelines' next cycle, so a job listed there may
  be coverable from spare stock the list does not see; (16) its job
  sizes and times are an index run's (the planning window): built
  outside the cycle the same runs go faster over more slots in shorter
  jobs — the list gives the slot time, not a calendar date, and the app
  does not know when the next index sitting is; (17) it sizes exact runs
  from the blueprint's own ME / TE and the facility figures of each
  item's class — where the builds are done elsewhere the draws differ;
  (18) buying only SOME of the short items and building the rest is the
  user's sum: the job list is all of them built from raws; (19) where
  two orders' jobs want the same stock in one run the install check
  serves the hulls by their return and the stages by chain depth — not
  by the orders' own priority (the schedule hands stock out in priority
  order; the two only differ when stock falls short of the schedule);
  (20) the order books are today's for every run — the schedule assumes
  the cheap units are there again each run and does not count what the
  PIPELINES will buy of them in later runs; an estimate adds the
  pipelines' part as the NEWEST plan has it (a cycle that buys more of
  an input than usual still pays more), prices raws direct where a plan
  would cover part of them from compressed ore (it errs high there),
  and under ▶ Update stock the cheap units are the run's SAVED book —
  the row's own decided purchase of them is not taken off first; (21)
  the estimate of what a run's standard jobs draw (`_standard_draw`,
  what counts as spare) assumes every deficit is built, so it errs
  toward calling less stock spare — except for what the alchemy routes
  draw (their reaction rows are added later: fuel blocks can read spare
  by up to that draw);
  (22) the items on the build-ahead list are on NO Buy list and the
  index's plan counts on them (user ruling 2026-12-20): nothing on the
  run's own lists fails while they are not there — the install check
  reads them as it reads a purchase — so a list that is forgotten
  shows only at the sitting (the Buy tab and the run page count the
  items and link to the list; left out on the user's orders, 41 of 90
  order hulls could not start, and pipeline jobs that share an input
  with them). On a row the Buy list ALSO buys, a purchase that lands
  counts to the orders first: buying the Buy list's part first empties
  the list's line and puts the order's units on the Buy list instead
  (the two lists together are right either way; one such row on the
  user's data), and where an item has cheap units (the Buy list) and
  date-forced ones (this list), what lands counts against the cheap
  ones first. The Buy tab prices a shared row's own units at the row's
  fill over BOTH parts — the list's units are the tail of the walk, so
  the Buy list's read a little dear. An item being built ahead is OFF
  the list while its job is in flight — what jobs started this cycle
  are bringing of a type counts against its date-forced units, on the
  list (named under it as in build) and on the run's row, like a
  purchase that has landed (check of 2026-12-20) — and is stock once
  the job is delivered ((10)). The app cannot tell an outside job from
  one of the sitting: after a sitting that installed the item's own row
  but not the order's job that needed it, that row's jobs in flight
  read as the item on its way — and their draw as gone, so the schedule
  is worked out from the half-installed hangar for those units: the
  lines' records move, level by level — the jobs that sitting started
  of an INPUT of such an item are counted as on the way for the orders
  too and named on the in-build line, although the input was never on
  the list (the user's orders, the list not bought at all: three
  levels down — Carbon Fiber, Thermosetting Polymer, Oxy-Organic
  Solvents, Hypnagogic Neurolink Enhancer — 29 shares, 3.7B on the
  lines' costs; the Buy list and the list themselves about as they
  were). Only where the list was NOT had ready before the sitting: with
  it bought or built ahead nothing of it is still forced and the
  sitting changes nothing. What was bought for an outside job
  inside the buying cycle is read as the pipelines' stock while it is
  in the hangar. The plan counts on ALL of the list's units, also the
  part the order books do not hold — that part can only be built: with
  the list bought and not built, a job the short-on-stock panel reads
  as fed may lack it. Stock built ahead for one line's date-forced need
  can be taken as spare by an earlier line's later stage of the same
  item (the lines take stock in priority order), which leaves that much
  on the list although the earlier line could have built it in the run
  — one more delivery of that size clears it (1,503 units on the
  user's data); (23) an ESI
  update never works the schedule out again — the tab says so and
  ↻ Recalculate does (user ruling 2026-12-20: it stays so); (24) a
  later target can force MORE purchases than an earlier
  one (built late, a stage's deeper inputs are forced where the earlier
  date took the finished item from stock) — the rule stays (user
  ruling 2026-12-20, §10), the tight warning says so where it happens,
  and each order shows what every index it could be moved to would
  force: one order moved at a time, from the run being planned to one
  index past its longest chain (nine at most, its own always among
  them), the purchases over building at the quote ((27)) and the
  pipelines' stock at chain cost — not the hulls the pipelines lose by
  it. A line's own "earliest without buying" is a probe of that line
  alone, against the pools at its turn: moving the ORDER there can
  still force purchases, on it or on another order; (25) on a tight
  date an order may take a PIPELINE's finished hulls as an input (the
  line is flagged `takes finished hulls`), never another order's ships
  (user ruling 2026-12-20): the hulls started for the lines of orders
  still OPEN — and those started early for a line not yet due — are off
  the schedule's stock, off what the run's jobs may draw, and no chain
  stock of the row that holds them (a pipeline whose chain draws that
  hull re-makes what they stand in for). An order whose hulls were
  handed over but which is not marked delivered goes on reserving that
  many: no job may draw that many of the type — ANOTHER order's line
  built from that hull waits beside hulls standing in the hangar, and
  the row makes every one of them again (40 Archons, some 60B, on the
  user's orders: second check 2026-12-20) — and the pipeline's own
  stock of the hull reads short by them. The order says so (`N hulls
  not in the hangar — delivered?`, read from the last ESI update when
  it is newer than the last Mark executed — each line's hulls from the
  jobs of the run that started them (`web._order_hull_state`; third
  check 2026-12-20: matched against every unit of the type in build,
  an older order was told its finished hulls were still in build and a
  later one that its hulls had left). What has left is counted per
  hull TYPE — the hulls open orders have out of their jobs against
  what the hangar holds — and shown on EVERY open order with finished
  hulls of that type, up to its own number, with the other orders it
  may belong to: two orders' hulls of one type are the same item, and
  three rules in a row for crediting the shortfall to one order (oldest
  first, the latest sitting's first, the newer of one sitting) each
  told some order that its hulls had left while they stood in the
  hangar (third to fifth check 2026-12-20). So two orders can show the
  same missing hulls; marking the one that was handed over clears
  both. The badge says in its own words what is sure: an order's
  finished hulls less ALL the hangar holds of the type must be its own
  (`at least S hulls not in the hangar — delivered?`; plain `N hulls …`
  only where that is every hull the order has out of its jobs), and
  where none must be it reads `at least N hulls missing from the hangar
  — this order's or X's?` in the warn colour — every count a floor,
  never the most that can have left (sixth check 2026-12-20: "S to N"
  and "up to N" said the opposite). An order's own lines of one hull
  share what is in build of it; two ORDERS of one sitting are each
  given all of it, so with that sitting's jobs only partly out less
  than has left can show. A run's planned stage share of the hull is
  taken to be the part still running (as the settlement does, (9)): in
  a sitting half done — that run's stage hulls already delivered and
  used, its hull jobs of the type still running — the hint reads as
  many of the hulls in build as gone, until the jobs are delivered. A
  run whose jobs the logged pulls do not cover is read from what is in
  build of the type at all, less what the record has running in its
  own runs. Over all orders it is the least that can have left: a
  pipeline's own finished hulls of the type, and another line's stage
  hulls waiting in the hangar, stand in for missing ones — on the
  user's orders 57 of 90 hulls handed over showed; an asset list that
  lags the job list can show it for a hull just delivered; hulls
  started early for a line not yet due are not in it. The question on
  `mark delivered` names what the jobs of the line's own sitting still
  have in build, that run's stage jobs apart — it may be a pipeline's
  job of the same hull, or, where two orders' hulls of one type went
  in at one sitting, the other order's; with no job record for that
  sitting it is whatever is in build of the type once the hangar is
  counted): mark the order delivered when the hulls leave. Marked delivered while its hull jobs
  are still in build, they are stock from the next plan on and another
  line may take them (the button asks first). The ships stay set aside
  while the order is open, also once no line is owed a hull any more.
  The low-stock test of a row an order's hull is due on
  still counts the order's hulls the run is about to build; (26) the build-ahead job walk still judges
  "the market beats building it" by an input's quote, for any quantity
  — the books' depth is counted in the schedule and in the cost to buy,
  not in which inputs the walk stops at; (27) the "to be bought or built ahead to make it, … ISK over
  building if bought" warning prices that premium at the quote; (28)
  the row's own build-or-buy split walks the book behind ALL the cheap
  units the schedule gives the order, also where the stock covers part
  of the order's draw and fewer are bought — those rungs are bought by
  nobody until a plan decides again (the row builds a little it could
  have bought); a split the row first makes at an ▶ Update stock is
  kept from then on (§6 `index_run_price_set`), so a later change to the
  orders does not open it again before Re-Plan @ Today's $$$; (29) a
  capacity
  loser's fallback purchase is sized from the book each time: while the
  need is not met it is asked again (on the user's data, Sulfuric Acid
  with the reaction pool full); (30) spare stock is claimed only
  within reach — the depth of the item's own chain (user ruling
  2026-12-20): inside it the claim is still held and the row re-makes
  the units meanwhile, for as many runs as that chain is deep (on the
  user's data, 2 Ladar-FTL Interlink Communicators held four runs ahead
  of an order at index 8); out of reach the line plans a late build and
  its estimate costs the item as built, not as stock — a few tenths of
  a million ISK per hull where every order is far, up to about 30M per
  hull (some 2B an order) where one order is far and the others near,
  for the spare stock the near ones leave is no longer claimed for it
  (the near orders' estimates move as well: some 0.5B on Beyond 3 at
  the plan, under 0.1B once that run's purchases have landed);
  "earliest without buying" can move by a run when the claim opens,
  and the claim opens a run early where the item's deepest input is
  one the market beats (bought with no job before it); stock goes to
  the line whose need comes within reach FIRST, whatever its order's
  priority, and is then held for it (the user's orders all at index 9:
  Beyond 3's nearer need takes the 870 Sense-Heuristic Neurolink
  Enhancers the old rule gave Beyond 1 — 0.04B on the estimates);
  spare stock the pipelines use up before a far order comes within
  reach is built for it later; the rule is dropped for a LINE where it
  would cost that line more than taking the stock (judged line by line,
  at its turn — not for the schedule as a whole: where the orders' own
  jobs fill a slot pool, a line that keeps the rule spends slots a
  later line then lacks, and a line whose claim lapsed can find the
  freed units gone to another line when a later working pulls its own
  need within reach — either can be left a date-forced purchase the
  old rule did not make. The independent check's random chains, most
  with one- to three-slot pools: 5 lines and 3 schedules in 2,000
  worlds worse than under the old rule, 210 schedules cheaper; none
  with room in the pools, and none on the user's data); a claim still unused
  after 12 workings of the schedule (`engine._AHEAD_PASSES`; the
  claims only shrink and what is built ahead only grows, so this is
  a backstop) stays set aside for the plan;
  (31) the
  out-of-date panel does not see a change to the pipelines, the slot
  pools or a blueprint's figures — ↻ Recalculate takes them in; a
  refreshed price cache is named beside the build-ahead list while a
  run is open, and only Re-Plan @ Today's $$$ takes it into the
  schedule (with no run open, ↻ Recalculate does); (32) on the Invention tab a line that stands alone (it
  invents another way than the pipeline) is served after every
  pipeline's stockpile target, a line that shares a section before it;
  (33) the forward table's reaction slots are summed line by line
  (lines sharing a reaction the pipelines also run share its jobs, so
  the run's own count can be lower); a reaction only the orders run,
  and every manufacturing stage, is counted line by line in the
  schedule too, where the run's row packs the lines' runs together;
  (34) after a sitting the plan has the slot pools free again — they
  are the configured pools at every plan (user ruling R2) — so a row
  the pool had left unbuilt gets jobs: on the user's data Sulfuric
  Acid, bought for want of a reaction slot (2.4B), turns into a build
  after the sitting and its raws (1.7B) come onto the Buy list; and
  with the manufacturing pool full of an order's hull jobs, each one
  installed mid-cycle hands a pipeline job its slot in the plan
  (Archon ×400, one installed: +0.7B of purchases); (35) an order's
  purchase on a row the pipelines build is priced at the pro-rata
  average of ALL the cycle's purchase lines on the row, whatever their
  date — also lines from before the run first carried an order, which
  the schedule counts as stock; (36) cancelling an order after its run
  was executed hands its started hulls to the pipelines' BOOKS (user
  ruling 2026-12-20): the Profit tab and the Index Runs list restate
  at the click — run 4 of the user's orders +80 hulls, +52.4B — and
  back again on reopen, at the pipelines' cost per hull, not the
  order's; a `short` badge on a pipeline whose own jobs did not go in
  goes with it (Units 40 against 6 planned). On a run with no ESI
  update since its Mark executed the count is the plan's figure, which
  never passes what the plan sized: the hulls show in full after the
  next ⟳ Update from ESI. Only the order's HULLS move — and only
  those a pipeline has on its books for the run that started them (a
  pipeline paused when the run was planned, added since or deleted
  since counts none of them, and none started a run early: plain
  hangar stock). Where another pipeline is attributed on the hull's
  row, each pipeline that MAKES the hull counts its share of the row's
  jobs, rounded up, and one whose chain only draws the hull counts
  none: the cards move by a hull more than the order's count (two
  pipelines of one hull — their sum can pass what ESI shows by a hull,
  the older pro-rata rule, with or without an order) or by far fewer
  (a chain's share of the row is on no card: of 1,000 released hulls
  on a row a Hulk pipeline's chain draws a fifth of, 800 reach the
  hull's card) — the page says "share" there, not a count. DELETING an
  order or a line does the same as cancelling, at any time — also to a
  DELIVERED order, whose hulls were handed over (the review data's
  run 4: +80 hulls, +52.4B on the pipelines' books at the delete —
  kept as it is by the user's ruling of 2026-12-21); the
  delete questions name the hulls a pipeline's books take (not the
  pipeline's own hulls that a line's EARLY hulls had kept off the due
  run's count — limit (9) — which come back at the same click), and
  keeping a delivered order keeps them off. What a run
  built as its stage (a hull that goes into its hulls) stays off the
  pipeline's count, also where the order is cancelled before the
  sitting that would have used it and the units stand in the hangar —
  and where the order, or the line, is DELETED after the run was
  executed (the run recorded the figure; ESI cannot say whether the
  order's own jobs had drawn the hulls by then). The record is the
  row's: a run reopened and planned again after such a delete has none,
  and an order deleted while the open run still lists it leaves none —
  what that run goes on to build of its stage is the pipeline's; a run
  executed before the record existed hands the stage back with the
  shares.
  With two orders of one hull due in one run and fewer jobs in than
  both asked, the count nets the open order's PLANNED hulls, not the
  ones credited to it: cancelling the order credited first leaves the
  difference out of that run's figures for good (the other order's
  missing hulls are built in a later run and counted there; one
  pipeline never counts more than ESI shows). The plan is untouched: a
  hull no pipeline makes stays plain hangar stock (only DELETING the
  order passes it to another open order of that hull, as early hull
  jobs), and where the released hulls feed another order's stage they
  stay in the cancelled order's "spent" figure and are costed as built
  on the other (its run tag says they were built). Reopening a closed
  order makes its started hulls its ships again — the open run plans
  again what counted on them (+21.1B on the user's run 5), and once
  the next run is executed a stage that drew them is short for two
  indexes; the button asks first, it does not refuse. Cancelling while
  the run is still open and re-planning before Mark executed drops the
  run's record of the order: its page reads `nothing on record` where
  no executed run recorded anything for it — also when hulls went in
  for it at the sitting and that re-plan dropped it before Mark
  executed (they are on the pipelines' books or plain hangar stock, and
  the Profit card's note names the cancelled order) — and otherwise the
  executed runs' record with the blueprint cost (until that re-plan
  the open run's lists still carry it). Handing back part of an order means deleting
  the line — lowering a quantity hands nothing back, and every started
  hull stays reserved while the order is open; (37) two lines of one hull with different
  ME: installs are credited to the earlier line first, so with the
  later line's copies installed first the run lists the job still to
  start at the other line's ME; (38) the build-ahead list's cost to buy
  takes a purchase to be off the run's saved book when it was made
  before the prices were saved — one made between the last price
  refresh and that moment is still on it, and the cost then reads a
  little low; (39) a purchase line with no date counts as bought since
  the run first carried an order (the app writes none: ESI's lines are
  dated); (40) a Reopen whose schedule refresh failed is said as "a
  change since could not be worked into it" — the panel does not name
  the index the schedule on record was worked out for; (41) the
  build-ahead list's cost to buy takes what has landed to be the
  EARLIEST purchases: where a purchase made after the run's prices were
  saved lands before an earlier one (two hauls, two markets), what is
  left is walked from too high up the saved book and reads low until
  the earlier one lands — the hangar cannot say which purchase a unit
  came from; (42) of a composite's alchemy credit the schedule sets
  aside what a formula started this cycle accounts for, less what the
  OPEN run's for-sale hold hides of formulas still in flight — the job
  record does not say which formula units are the chain's, so with a
  for-sale hold and chain formulas of one route in flight the split is
  the hold's figure. A PILE hides none of it — an older hold's, or the
  open run's own once its for-sale formula is delivered; its hide still
  comes out of the unrefined pool first (v1.31), so with the pile
  reprocessed and this cycle's chain formulas in flight the run page's
  On hand / in-flight split of that composite is off by the hide — the
  total, and what the orders read, are right; (43) a new line of a ship
  with nothing on record starts at ME 0 / TE 0 (user ruling
  2026-12-20): for a researched blueprint the plan draws about a tenth
  too much until the figure is typed on the row; a hull a pipeline's
  chain builds as a stage starts at that chain's figure instead (the
  developer's reading of the ruling); (44) with NO pipeline building a
  hull type that is one open line's hull and another line's stage in
  the same run (the hull's pipeline paused or absent), the schedule
  packs the stage by the time window while the row — the orders' alone
  — installs it on the due hull line's Runs / BPC: with the game's
  once-per-job rounding the stage's jobs draw a few components more
  than the run before built for them (the user's orders with the
  Thanatos pipeline paused: 2 to 6 units of 15 capital components; one
  Nidhoggur of 60 a run late, and one Zirnitra of 100). With the
  pipeline active its row gives the packing and nothing is short. On
  such a row of a sub-capital hull on multi-run copies the stage is
  rounded up to whole copies in the run that hull line is due (five
  Ravens on a 10-run copy beside a one-Raven stage: 15 runs). A rule
  that gave the stage the hull line's copies in every run was built
  and backed out on 2026-12-20: its own check found it rounding the
  stage up in runs where the hull line was not due, flipping the
  packing once the hull line was fully started, and overriding a due
  line's own figure on its row.
- **Net worth — known limits** (2026-12-03; the structure fallback was
  confirmed by the user 2026-12-04): (1) a type with a sell order at
  neither Jita nor the structure market (supercapitals, most blueprint
  originals) counts 0; (2) a courier the
  owner issued is valued at its collateral — ESI lists no items for it;
  (3) the Forge book is read page by page while it changes, so an order
  that moves between pages mid-pull can be missed (the cheapest order
  of a liquid type is never the only one); (4) a corporation job that
  appears in a character's feed lands on the character when that
  corporation is neither counted nor readable; (5) there is no
  backfill and no pruning — one row set per update, for good; (6) the
  Jita pull adds a few hundred requests to every update; (7) an owner
  switched off and back on reads flat at its last recorded figures over
  the time it was off — it was not pulled, so what it really held then
  is unknown; (8) a type no pull quotes any more keeps its last stored
  quote for 7 days from that quote's own fetch (`networth.PRICE_MAX_AGE`,
  Claude's choice of bound, review 2026-12-05) — up to a week of a price
  nobody offers, then the structure's quote or unpriced; (9) one
  capture's feeds are read minutes apart — assets, jobs and wallets by
  the snapshot step, the open orders and contracts listings by the
  sales step (reused since review 2026-12-05; a listing the capture
  fetches itself is later still) — so an item put on a sell order or
  into a contract between the two reads is counted under both Assets
  and Sell orders / Contracts in that one snapshot (its point stays as
  recorded; the next snapshot is right).
- **Multi-activity items** — items producible via both manufacturing and
  reaction are not yet disambiguated.
- **Compressed candidates after an upgrade** (2026-09-06) — a candidate
  competes only once a price refresh has stored its ladder, so a run
  planned on a pre-v1.25 price cache shows no compressed rows and
  nothing in the UI says why; the release notes say to refresh prices
  first. A hint on the run page when the toggles are on but no
  candidate had a ladder at plan time is still to do.
- **System cost indices** — currently user-asserted per item class (the
  v1.22 `invention` and `copying` lab classes included); pulling live
  values from ESI `/industry/systems/` remains unimplemented.
- ~~T3 / relic invention~~ — resolved 2026-08-31: multi-source targets get
  a source picker; relics are consumed per attempt, priced landed, bought
  on the plan.
- ~~In-flight invention jobs~~ — resolved v1.23: activity-5/8 jobs credit
  their output blueprint into in-progress, and the Invention tab nets BPC
  stock and in-flight attempts before sizing; lab jobs still contend for
  no slot pool.
- **Invention fee constants** — ~~the 2% EIV fee base
  (`JOB_FEE_EIV_FRACTION`)~~ verified in-client 2026-09-05 (with the SCC
  surcharge and the NPC facility tax); the relic fee base (2% of the
  invented blueprint's product manufacturing EIV — decision 2026-08-31)
  and the lab cost indices still await in-client verification.
- **ETag/Expires response caching** — confirmed open (2026-08-20); would
  speed refreshes and cut the error-limit budget draw.
- **Deployment** — how the user runs it day to day (local script, service,
  packaged executable).
- **Compressed sourcing scope** (v1.25) — ice products are not covered; the
  Planning tab's what-if views and the Invention tab stay single-quote (no
  ladder depth); ~~realized cost of a covered raw is the plan-time blend, not
  the executed fill~~ — resolved for what ESI shows was bought: since v1.29
  a covered raw is re-blended from the ores' purchase lines (§2 feature
  20). An ore with no purchase matched still costs the plan-time blend.
- **Fill pricing edges** (v1.25) — the merged walk takes stored (expensive)
  C-J6 rungs before Jita's unstored 301st order; a remainder whose last rung
  was a C-J6 rung is priced at that rung under the Jita freight rate when
  the item has a Jita ladder (2026-09-05: settled, see the R5 decision —
  the remainder is unsourced unless Jita's stored book was truncated).
- ~~Aggregate profit reporting~~ (ISK/hour across pipelines over time) —
  resolved 2026-09-07 by the Ledger tab (v1.27.0): revenue, estimated
  profit and units over 7 / 30 / 90 days / all, charted and ranked.
- **Ledger follow-ups** (v1.27.0) — journal-based ACTUAL fees
  (`transaction_tax` links to a transaction, `brokers_fee` to nothing;
  the journal reaches 30 days); ~~per-sale-date cost vintages instead of the latest executed run~~
  (resolved 2026-09-09, v1.27.1: `ledger.CostVintages` costs each sale at
  the latest run executed on or before it); station / structure names for the Where
  column; the ESI facts to verify on the first live pull: filled orders
  arriving as `expired` with nothing remaining, `from_id` inclusivity and
  page size, how far back the transactions endpoint reaches, whether a
  rate group is per token or per application, whether an item exchange
  ever reports `finished_issuer` / `finished_contractor`, assembled hulls
  as singleton items (`quantity 1`, `raw_quantity −1`), and the corporation
  contracts endpoint's role requirement.
- **Buy tab follow-ups** (v1.29 revision 3, 2026-09-28) — verify on the
  first live pull that an item exchange accepted on a corporation's behalf
  reports the corporation's id as `acceptor_id` (ESI has no acceptor-side
  `for_corporation`; otherwise it is recorded as the character's); a
  purchase of an item the plan BUILDS is recorded and shown but moves no
  hull (realized costing still expands the build — known limit, §7 Phase
  7.5); the hub
  best-buy sidecar (`market.HUB_BUY_SOURCE` rows, `cached_hub_best_buy`)
  lost its only reader and awaits removal with its tests.
- **Buy tab revision 4 — confirm with the user** (contract A4 / A17,
  2026-09-28): the relayed request was "contracts that are not Jita or C-J
  should have their freight default to [the] freight default setting".
  The build reads it as (a) "C-J" = the configured structure market's
  structure id, so a contract handed over at another structure in C-J6MT
  (a corp Sotiyo) hauls at the default rate, not the structure rate; and
  (b) every purchase, wallet buys at other stations and structures
  included, not only contracts — which, with the default at 0, makes
  those buys freight-free where revision 3 charged the Jita / structure
  rate. Both are one-line changes in `buying.purchase_venue` if the user
  meant otherwise.
- **Buy tab revision 6 — confirm with the user** (contract review B1 /
  B2, 2026-09-28; both built as the review's recommended defaults):
  (a) ~~**the re-plan stop rule**~~ — resolved 2026-09-29 (v1.29
  revision 7, user ruling "the real fix"): the stop rule is gone; final
  jobs started inside the current buying cycle are this cycle's wave,
  the plan sizes the rest, and every ESI update re-plans the open run
  (§7 Phase 4, Decision Log). (b) **purchases in
  transit** — a Jita buy on its way to the structure is in no tracked
  system's assets, so every re-plan lists it again in Remaining and the
  Multibuy until it lands; the only mitigation is copy and an
  `in transit?` badge. The user must accept the regression or ask for a
  transit model.
- **Known limits of the alchemy for-sale hold** (review and rulings
  2026-10-31, §7 Phase 6.5): (1) installs of a formula after the first
  install session are read savings-first against the frozen
  `chain_units` — a savings top-up installed after the for-sale batch, or
  for-sale jobs installed after a partial savings install and a plan
  change, are misread by that many jobs (the one-session install flow is
  unaffected); (2) listed chain surplus of a held composite counts as the
  pile while a pile is in the hangar; (3) the profit tail's fuel gate
  still treats a priced built fuel block as unlimited — an over-drawn
  block shows as unsourced units on the Buy tab and the install check
  trims the for-sale jobs, never the chain's; (4) recovered goo of an
  off-chain route's unrefined pile in flight is not credited (review #51),
  and the for-sale goo's deeper rungs stay inside the chain row's blended
  price (#93, the one-blended-price ruling); (5) Count-sales and
  internal-buyer rules apply at match time, not at read time (#29); (6)
  `ledger.listed_units` counts the units in outstanding courier contracts
  only once their items are on file, and the sales pull fetches items for
  item exchanges alone — so a pile hauled by courier bites the hangar
  until it is listed; fetching courier items is a pull-side change;
  (7) a contract bundling a pipeline final with held composites is
  "mixed" for the finals' Ledger (the final's share books as units
  only, as any bundle with a non-final always did) while the
  composites' shares settle pro rata by quote — the finals' view does
  not treat held composites as attributable (test audit 2026-10-31);
  (8) on an executed run whose window the pull log does not cover, a
  for-sale job installed after the last pull is missing from the hold
  until the next update — the record is read where it shows any
  for-sale job of the window and the plan's figure stands in only
  while it shows none (§7 Phase 6.5); (9) a hold on a composite that
  is any pipeline's final (installed before the pipeline existed — the
  tail never lists one) is never released by observed sales, which
  belong to the finals' Ledger: Mark sold frees it; (10) a want-to-buy
  contract we ACCEPT (the buyer issued it; `buy_contract`) is not a
  Ledger sale and releases no hold — Mark sold; (11) the pile sold as
  the UNREFINED product (never reprocessed) matches no composite sale,
  so the hold keeps hiding composite units until Mark sold or expiry.
- **Known limits of ▶ Update stock** (2026-12-11): (1) the saved
  prices age — the decisions are never revisited until Re-Plan @ Today's
  $$$, however far the market has moved (the buttons' tooltips and the
  flash carry the decision's date); (2) a type priced when the run was
  decided keeps that state — an input that had a price but no ladder
  then is still judged without one, and a for-sale route that was
  unprofitable then stays out; (3) a purchase with no stored ladder at
  either venue keeps its saved single quote on the Buy tab (the fill has
  nothing to walk); (4) the pop-up compares against the plan on the
  page, so while that plan is behind the newest ESI update its figures
  include the stock that update brought (it says so); (5) purchases in
  transit are still relisted by either button until ESI shows them in a
  tracked system (the item below); (6) the pop-up gives the for-sale
  alchemy's worth and each flip's saving per unit at today's prices,
  not one total gain for the re-plan — a slot-allocation change is
  visible only through the purchase lines, and a sourcing change only as
  the pop-up's note; (7) sourcing is NOT a frozen decision: ▶ Update
  stock runs the whole Phase 7.5 pass on today's book, so which
  compressed ore covers a raw, and which market fills a line, can change
  between presses for the units still to buy — with a purchase in
  transit that can list a different ore for units already bought;
  (8) a split row's cap reads the units INSTALLED of it this cycle from
  the ESI job record: jobs started before the cycle cut, or a record
  that does not reach them, leave the decided build standing in full;
  (9) the for-sale stat reads "—" when the re-plan leaves no spare
  reaction slot (the tail never runs, so no route is priced); (10) a
  row ▶ Update stock splits for the first time keeps that split like
  one made when the run was decided (2026-12-19) — also once what
  raised its need (a line's quantity, a special order) has gone back:
  the row then builds what it might have bought — and on a full pool
  that moves other rows' jobs and purchases too — until Re-Plan @
  Today's $$$, the only reset; (11) a row whose need GROWS after its
  decided purchase has landed (a line raised, an order added) lists
  the growth to buy at the saved book's cheap rungs — which its own
  purchases have already taken — instead of building it: the cap reads
  how far the deficit has shrunk, not the purchase record. Re-Plan @
  Today's $$$ decides it on the real book.
- **Unpriced contract releases are still estimated net of market fees**
  (review 2026-12-11): a run's Profit tab values alchemy units sold in a
  contract with no attributable price at today's Jita quote NET of the
  hub fee pair, although a contract sale pays none since the ruling of
  2026-12-11. An estimate on a rare row (bundled or swap contracts);
  left as it was.
- **Busy lines after the installs — confirm with the user** (review of
  v1.29 revision 7, 2026-09-29): slot pools are the configured pools
  (ruling R2, 2026-09-28), so once the cycle's installs fill every line a
  re-plan still lists a slot-limited final's or reaction's rest as jobs
  to run now (Hulk ×8 on 6 manufacturing slots, all 6 installed: 2 more
  listed) and its inputs replace the fallback purchases on the Buy tab.
  Since 2026-10-31 (ruling (a)) the alchemy profit tail alone nets this
  cycle's still-running reaction jobs out of its capacity — for-sale jobs
  have no deficit to drop out through; R2 stands for every other consumer.
  ~~`costing.hull_cost` counts the listed rest as started on the executed
  run (8 hulls, 6 started)~~ — resolved 2026-10-24: the Profit tab counts
  what ESI shows installed (6), the plan's figure only where the job
  record does not reach the run (feature 19). Revision 6's stop rule hid
  the relisting for finals.
  The fix the review proposes — net this cycle's still-running jobs, per
  activity, out of the pool a re-plan with a cycle cut sees (demand
  leaves through in-progress / `installed_qty`, occupancy through the
  pool: different resources, so not the double count R2 guarded
  against) — reopens R2 and is not built;
  `tests/test_live_run.py::test_a_slot_limited_final_relists_its_rest_against_the_configured_pool`
  pins the relisting (and the Profit tab's 6 of 8) so a ruling on the
  pool flips it deliberately.
