# Routing Algorithm Research, Proofs, and Ablation Experiments

This document summarizes the literature review, mathematical proofs, deterministic benchmarks, and ablation results behind the routing improvements on branch `feat/routing-algorithm-improvements` in `plugins/autorouter/engine/native/astar.py` and `plugins/autorouter/engine/native/router.py`.

All deterministic benchmarks run with `KICAD_AUTOROUTER_NO_REGISTER=1` and `KICAD_AUTOROUTER_WORK_RATE=85000` (fixed search-work clock so results do not vary with machine speed or load).

## 1. Research & Literature References

- **PathFinder Negotiated Congestion** — L. McMurchie and C. Ebeling, *"PathFinder: A Negotiation-Based Performance-Driven Router for FPGAs,"* Proc. ACM FPGA '95, pp. 111–117. DOI: [10.1145/201310.201328](https://doi.org/10.1145/201310.201328).
  - Core idea: combine base wire cost, present congestion penalty, and accumulated historical congestion cost (`history`) across rip-up rounds so contending nets negotiate alternative paths instead of oscillating.
- **AIR / VTR 8 Lazy Timing-Driven Routing** — K. E. Murray, S. Zhong, and V. Betz, *"AIR: A Fast but Lazy Timing-Driven FPGA Router,"* / VTR 8, ACM TRETS 2020. DOI: [10.1145/3388617](https://doi.org/10.1145/3388617), code: [verilog-to-routing/vtr-verilog-to-routing](https://github.com/verilog-to-routing/vtr-verilog-to-routing).
  - Highlights how exact admissible lookahead and low-overhead search expansion loops dominate runtime in negotiated routing.
- **TritonRoute (OpenROAD Detailed Router)** — A. B. Kahng, L. Wang, and B. Xu, *"TritonRoute: The Open-Source Detailed Router,"* IEEE TCAD 40(3), 2021. DOI: [10.1109/TCAD.2020.3003234](https://doi.org/10.1109/TCAD.2020.3003234), code: [The-OpenROAD-Project/OpenROAD/src/drt](https://github.com/The-OpenROAD-Project/OpenROAD/tree/master/src/drt).
  - Multi-layer preferred-direction / wrong-way cost modeling, via transition penalties, and localized search-and-repair rip-up around congested pin access regions.
- **CUGR (3D Routability-Driven Global Routing)** — J. Liu, C.-W. Pui, F. Wang, and E. F. Y. Young, *"CUGR: Detailed-Routability-Driven 3D Global Routing with Probabilistic Resource Model,"* Proc. DAC 2020. DOI: [10.1109/DAC18072.2020.9218646](https://doi.org/10.1109/DAC18072.2020.9218646), code: [cuhk-eda/cu-gr](https://github.com/cuhk-eda/cu-gr).
- **FastRoute 4.0** — Y. Xu, Y. Zhang, and C. Chu, *"FastRoute 4.0: Global Router with Efficient Via Minimization,"* Proc. ASP-DAC 2009. DOI: [10.1109/ASPDAC.2009.4796542](https://doi.org/10.1109/ASPDAC.2009.4796542).
- **PCB Autorouters**:
  - [FreeRouting](https://github.com/freerouting/freerouting) (shape-based push-and-shove PCB autorouter).
  - [OrthoRoute](https://github.com/bbenchoff/OrthoRoute) (GPU-accelerated PathFinder Manhattan-lattice PCB autorouter for KiCad).
- **Dense PCB Escape Routing**:
  - T. Yan and M. D. F. Wong, *"A Correct Network Flow Model for Escape Routing,"* Proc. DAC 2009. DOI: [10.1145/1629911.1630001](https://doi.org/10.1145/1629911.1630001).
  - H. Kong, T. Yan, and M. D. F. Wong, *"Optimal Simultaneous Pin Assignment and Escape Routing for Dense PCBs,"* Proc. ASP-DAC 2010. DOI: [10.1109/ASPDAC.2010.5419881](https://doi.org/10.1109/ASPDAC.2010.5419881).
- **Upstream Issue Context**: [hulryung/kicad-autorouter#56](https://github.com/hulryung/kicad-autorouter/issues/56) (scoped single-net routing budget / enclosed-outlet escape contention).

## 2. Exact Admissible & Consistent 3D Anisotropic Heuristic

Previously, `astar.py:_route` used a pure 2D isotropic octile distance:
$$h_{2\text{D}}(x, y) = 10 \max(\Delta x, \Delta y) + 8 \min(\Delta x, \Delta y)$$
ignoring layer transitions ($C_{\text{via}} = \max(0, \text{via\_cost} \cdot 10)$), preferred-direction penalties (`AGAINST_STRAIGHT = 15` vs `STRAIGHT = 10`), and uniform `layer_extra` surcharges.

### 2.1 Single-Layer Anisotropic + `layer_extra` Potential

For each layer $L \in \{0, \dots, N-1\}$, define its guaranteed per-step minimum surcharges:
$$e_L = \begin{cases} \max(0, \lfloor \text{layer\_extra}[L] / \text{relief\_share} \rfloor) & \text{if } \text{relief} \neq \text{None} \\ \max(0, \text{layer\_extra}[L]) & \text{otherwise} \end{cases}$$
$$e^d_L = \begin{cases} \max(0, \lfloor (18 \cdot e_L + 5) / 10 \rfloor) & \text{if } e_L > 0 \\ 0 & \text{otherwise} \end{cases}$$
(matching `diag_extra` / `relief_diag` integer rounding in `astar.py`).

Let the minimum straight along-preferred, straight against-preferred, and diagonal move costs on layer $L$ be:
$$s_L = 10 + e_L, \qquad a_L = 15 + e_L, \qquad d_L = 18 + e^d_L$$
Assign axis costs according to `horizontal[L]`:
$$(X_L, Y_L) = \begin{cases} (s_L, a_L) & \text{if horizontal}[L] \\ (a_L, s_L) & \text{otherwise} \end{cases}$$
and define the distance to target set $T$ on layer $L$ for displacement $(\Delta x, \Delta y) = (|x - t_x|, |y - t_y|)$ (or distance to bounding box `goal_bounds`):
$$\phi_L(x, y; T) = \min_{t \in T} \begin{cases} X_L \Delta x + (d_L - X_L) \Delta y & \text{if } \Delta x \ge \Delta y \\ Y_L \Delta y + (d_L - Y_L) \Delta x & \text{if } \Delta y > \Delta x \end{cases}$$

**Triangle inequality check (consistency on every 8-connected move):**
For any $e_L \ge 0$, write $e^d_L = \lfloor (18 e_L + 5) / 10 \rfloor \in [1.8 e_L - 0.5, 1.8 e_L + 0.5]$:
- $d_L - \max(X_L, Y_L) = 3 + e^d_L - e_L \ge 3 + 0.8 e_L - 0.5 = 2.5 + 0.8 e_L > 0$, so $d_L > \max(X_L, Y_L)$: zig-zagging diagonals never undercut a straight move.
- $(X_L + Y_L) - d_L = 25 + 2 e_L - (18 + e^d_L) \ge 7 + 0.2 e_L - 0.5 = 6.5 + 0.2 e_L > 0$, so $d_L < X_L + Y_L$: an L-step never undercuts a diagonal move.

Therefore $\max(X_L, Y_L) < d_L < X_L + Y_L$ holds strictly for every integer $e_L \ge 0$. Because $\phi_L$ is exact shortest-path distance in the unconstrained 8-connected graph with step costs $(X_L, Y_L, d_L)$, and every actual in-layer move pays at least that step cost plus non-negative `turn_cost`, `lane_guard`, `rip_penalty`, and `history` costs, $\phi_L$ satisfies:
$$\phi_L(u; T) \le c(u, v) + \phi_L(v; T)$$
for every legal in-layer edge $(u, v)$.

### 2.2 Multi-Layer 3D Lower Bound

Define the global routable minimum axis/diagonal step costs across routable layers $R = \{L : \text{routable}[L]\}$:
$$X_{\text{glob}} = \min_{L \in R} X_L, \quad Y_{\text{glob}} = \min_{L \in R} Y_L, \quad d_{\text{glob}} = \min_{L \in R} d_L$$
(falling back to $(10, 10, 18)$ if $R = \emptyset$), and let $\phi_{\text{glob}}(x, y; T_{\text{all}})$ be the corresponding metric over all goal anchors $T_{\text{all}}$. Note $\phi_{\text{glob}}(x, y; T_{\text{all}}) \le \phi_L(x, y; T_L)$ whenever $L \in R$ and $T_L \subseteq T_{\text{all}}$.

Let $G = \{L : \exists g \in \text{goals on layer } L\}$ be the set of goal layers, `can_via = allow_vias and nlayers > 1`, and:
$$k_L = \begin{cases} 1 & \text{if } |G| > 1 \\ 2 & \text{if } |G| = 1 \end{cases}$$
The 3D heuristic for cell $u = (L, x, y)$ is:
$$h(L, x, y) = \begin{cases} 2^{50} & \text{if } L \notin G \text{ and not can\_via} \\ \phi_{\text{glob}}(x, y; T_{\text{all}}) + C_{\text{via}} & \text{if } L \notin G \text{ and can\_via} \\ \phi_L(x, y; T_L) & \text{if } L \in G \text{ and (not can\_via or (via\_goals\_only and } |G|=1\text{))} \\ \min\!\big(\phi_L(x, y; T_L),\; \phi_{\text{glob}}(x, y; T_{\text{all}}) + k_L C_{\text{via}}\big) & \text{otherwise} \end{cases}$$

**Why the $k_L = 2$ cap is necessary on single-goal layers:**
If source and goal both lie on Layer 0 (`horizontal[0]=True`) separated by $\Delta y = 200$ (`dx = 0`), staying on Layer 0 costs $200 \times 15 = 3000$, whereas taking 2 vias through orthogonal Layer 1 (`horizontal[1]=False`) with `via_cost = 25` ($C_{\text{via}} = 250$) costs $250 + 200 \times 10 + 250 = 2500 < 3000$. Capping by $\phi_{\text{glob}} + 2 C_{\text{via}}$ keeps $h$ exact and admissible in both the 0-via and 2-via regimes.

**Consistency across all 4 via transition cases $(u = (L, x, y) \to v = (L', x, y),\, c = C_{\text{via}})$:**
1. $L \notin G,\, L' \notin G$: $h(u) = \phi_{\text{glob}} + C_{\text{via}} = h(v) \le C_{\text{via}} + h(v)$.
2. $L \notin G,\, L' \in G$:
   - If $h(v) = \phi_{\text{glob}} + k_{L'} C_{\text{via}}$: $h(u) = \phi_{\text{glob}} + C_{\text{via}} \le C_{\text{via}} + h(v)$.
   - If $h(v) = \phi_{L'}(x, y; T_{L'})$: since $\phi_{\text{glob}}(x, y; T_{\text{all}}) \le \phi_{L'}(x, y; T_{L'})$, $h(u) = \phi_{\text{glob}} + C_{\text{via}} \le C_{\text{via}} + h(v)$.
3. $L \in G,\, L' \notin G$:
   - If `use_via_cap` is true: $h(u) \le \phi_{\text{glob}} + k_L C_{\text{via}} \le \phi_{\text{glob}} + 2 C_{\text{via}} = C_{\text{via}} + (\phi_{\text{glob}} + C_{\text{via}}) = C_{\text{via}} + h(v)$.
   - If `via_goals_only and |G| == 1`: no via to non-goal $L' \notin G$ is legal.
4. $L \in G,\, L' \in G$: then $|G| > 1$ so $k_L = k_{L'} = 1$, giving $h(u) \le \phi_{\text{glob}} + C_{\text{via}}$ and $h(v) \ge \phi_{\text{glob}}$ (actually $h(v) \le \phi_{\text{glob}} + C_{\text{via}}$ and $h(v) \ge \phi_{\text{glob}}$), so $h(u) \le C_{\text{via}} + \phi_{\text{glob}} \le C_{\text{via}} + h(v)$.

**Goal condition:** for any goal $g = (L, x, y)$, $L \in G$ and $(x, y) \in T_L$, so $\phi_L(x, y; T_L) = 0$ and hence $h(g) = 0$.

### 2.3 Edge Cases Handled

- **Goal-derived targets with shared global `4 x 4` spatial sub-boxes (strict admissibility and cross-layer consistency for Steiner/multi-cell goals)**: When `goal_bounds is None`, per-layer anchor sets $T_L$ and the global target $T_{\text{all}}$ are built unconditionally from `goals` (with no `len(goals) <= 64` cutoff), guaranteeing $h(g) = 0$ and strict admissibility even when callers hold multi-layer Steiner track/via cells or multi-cell pads whose `anchors` list is a strict pad-centre subset. Whenever `len(all_g) > 16`, a single shared global `(g_min_x, g_min_y, g_step_x, g_step_y)` `4 x 4` partition grid is computed from `all_g` and reused for both `all_g` and every `g_by_layer[l_idx]` with `> 16` points (yielding at most 16 tight bounding sub-boxes). This guarantees $\bigcup \tilde{T}_{L'} \subseteq \bigcup \tilde{T}_{\text{all}}$ and $\phi_{\text{glob}} \le \phi_{L'}$ everywhere, preserving cross-layer via consistency $h(u) \le C_{\text{via}} + h(v)$ even without reopening closed states.
- **Disjoint source-side proxy anchors (`_fanout_search` / `test_fanout_bounds.py`)**: Only when `raw_anchors` is non-empty, disjoint from `goals`, and either `via_goals_only` is set or `raw_anchors` is a subset of `sources`' `(x, y)` coordinates are those proxy anchors preserved verbatim.
- **`near_end` / `via_lead` geometric separation**: `near_end` derives its separate pure 2D octile distance `h_2d(cx, cy)` from `global_target` so adding `via_step` or `AGAINST_STRAIGHT` never tricks `via_lead` into allowing a via too close to a cross-layer goal pad.
- **Symmetric neck-entry width transition (`Router._commit`)**: Entering `neck_region` from full-width copper terminates the full-width segment strictly outside `neck_region` and starts the `conn.neck` segment across the boundary step, matching exit transitions and ensuring full-width segment caps never violate clearance against copper that only `neck_owners` cleared. `_blockers` and `_remember_conflict` use the matching per-cell `neck_routed`/`routed` lookup.
- **Explicit coupled-pair `min_via_spacing` (`_try_pair_once`)**: Passes `min_via_spacing = max(ceil(PAIR_VIA_STRETCH_NM + 2 * flare), drill_spacing)` on coupled-pair layer-change searches so `astar.route` enforces the flare/stretch constraint directly instead of depending on an inadmissible subset anchor or `set` iteration order.
- **High-`g` plateau tie-breaking `(f, -g, idx, move)`**: Because the tight anisotropic heuristic creates large equal-`f` plateaus (and ties an against-preferred step `g = 15` hugging a QFP pin row against a 45° diagonal escape `g = 18`), breaking ties by largest `g` expands straight to the goal and avoids unnecessary pin-row hugging. On `tests/test_fanout_bounds.py`, expansions dropped from `5001 -> 681 (+g) -> 341 (-g)` (the exact shortest-path length).

Exhaustive edge-consistency and randomized Dijkstra-oracle equivalence tests live in `tests/test_astar_3d_heuristic.py`.

## 3. Benchmarks & Ablation Results

### 3.1 Real Fixture: `tests/fixtures/obd2-adapter.kicad_pcb`

Measured with `scripts/improve_bench.py --work-rate 85000 --no-images`, `scripts/conventions.py`, and `scripts/compare-benchmarks.py`:

| Stage | Routed | Open (`unconnected_after`) | DRC Errors | Rule Errors | Length (mm) | Vias | Search Expansions | Route Seconds | `compare-benchmarks.py` |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---|
| 0. Baseline (`be2b9ec`) | 4 | 1 (`GND`) | 0 | 0 | 71.5 | 0 | 45,230 | 0.4 | baseline |
| 1. Exp 1 (3D + aniso, `+g`) | 4 | 1 (`GND`) | 0 | 0 | 71.1 | 0 | 25,583 (-43.4%) | 0.3 | pass |
| 2. Exp 1 + Exp 2 (inner-loop opt) | 4 | 1 (`GND`) | 0 | 0 | 71.1 | 0 | 25,583 (-43.4%) | 0.2 | pass |
| 3. Exp 1 + Exp 2 + 3a (neck consistency) | 4 | 1 (`GND`) | 0 | 0 | 71.1 | 0 | 25,583 (-43.4%) | 0.7* | pass |
| **Final (Exp 1 + 2 + high-`g` + 3a + 3d + 3c-rollback + strict goal targets)** | **4** | **1 (`GND`)** | **0** | **0** | **71.1** | **0** | **25,305 (-44.1%)** | **0.4** | **pass** |

*\*Wall-clock variance on short sub-second runs reflects background CPU scheduling; deterministic expansion counts are exact under `KICAD_AUTOROUTER_WORK_RATE=85000`. Earlier revision `0c1a9999` recorded 5,172 expansions on `obd2-adapter.kicad_pcb` when pad-only `b_anchors` overrode multi-cell `goals` (see audit fix); deriving targets strictly from `goals` preserves admissibility and restores the shorter 71.1 mm path at 25,305 expansions (-44.1% vs baseline).*

Conventions check on final output: `passives: 1, exits: end 1 (50%), side 1 (50%); foreign track under: 0`, `acute_corners: 0`, `off_45: 0`, `doubled_back: 0`, `dangling: 0`.

### 3.2 Synthetic Suite A (`astar_multilayer`, 48 Queries)

4-layer `220 x 180` grid with alternating preferred directions, deterministic obstacle walls with gaps (`random.Random(42)`), covering cross-layer (`L0->L3`, `L0->L2`, `L1->L3`, `via_cost=25/40/60`), against-preferred (0-via and 2-via regimes), mixed-layer multi-goal, `goal_bounds`, `layer_extra` (uniform and with `relief`), and `via_goals_only`:

| Stage | Found | Total Cost | Expansions | Delta vs Baseline | Wall (s) | Exp/s |
|---|---:|---:|---:|---:|---:|---:|
| 0. Baseline (`be2b9ec`) | 46/48 | 137,724 | 2,645,047 | — | 16.28 | 162,439 |
| 1. Exp 1 (3D + aniso, `+g`) | 46/48 | 137,729 | 1,357,223 | -48.7% | 8.95 | 151,580 |
| 2. Exp 1 + Exp 2 (inner-loop opt) | 46/48 | 137,729 | 1,357,223 | -48.7% | 7.60 | **178,575** (+17.8% vs Exp 1) |
| **Final (+ high-`g` `-g` tie-break)** | **46/48** | **137,705** | **1,341,328** | **-49.3%** | **6.91*** | **194,092*** |

*\*`Exp 2` achieved 178,575 exp/s on quiet CPU; the final run showed slightly higher host variance while executing 15,895 fewer expansions and lowering total path cost by 19 vs baseline (due to `turn_cost=2` being non-Markovian on `(idx)` without move state in `closed`).*

Per-group expansions (Baseline -> Final):
- `cross`: `1,085,280 -> 447,912` (**-58.7%**)
- `mixed`: `201,913 -> 90,644` (**-55.1%**)
- `bounds`: `297,808 -> 159,797` (**-46.3%**)
- `against`: `403,228 -> 222,428` (**-44.8%**)
- `layer`: `510,912 -> 281,882` (**-44.8%**)
- `via`: `145,906 -> 138,665` (**-5.0%**)

### 3.3 Synthetic Suites B (`qfp_congested_escape`) & C (`enclosed_outlet_negotiation`)

#### Kept Progression (Suites B & C)

| Stage | QFP Routed | QFP Exp | QFP Ripped | QFP Undone | QFP Vias | QFP WL (mm) | QFP Overlaps | ENC Routed | ENC Ripped |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 0. Baseline (`be2b9ec`) | 26/32 | 1,250,636 | 77 | 17 | 22 | 261.70 | 0 | 9/10 | 8 (ripped `PAIR_P`!) |
| 1. Exp 1 (3D + aniso, `+g`) | 25/32 | 341,715 | 73 | 14 | 19 | 244.49 | 0 | 9/10 | 8 |
| 2. Exp 1 + Exp 2 | 25/32 | 341,715 | 73 | 14 | 19 | 244.49 | 0 | 9/10 | 8 |
| 3. Exp 1 + 2 + 3a (neck consistency) | 25/32 | 341,715 | 73 | 14 | 19 | 244.49 | 0 | 9/10 | 8 |
| 4. Exp 1 + 2 + high-`g` + 3a + 3d | **27/32** | 365,019 | 75 | 12 | 26 | 280.44 | 0 | 9/10 | **7** (`PAIR_P` safe) |
| **Final (+ 3c `rips` rollback)** | **27/32** | **298,597 (-76.1%)** | 80 | 23 | **25** | **261.38** | **0** | **9/10** | **7** (`PAIR_P` safe) |

#### Isolated Experiment 3 Ablations (Measured on Exp 1 + Exp 2 + 3a, `+g` Tie-Break)

| Variant | Decision | QFP Routed | QFP Exp | Ripped | Undone | Vias | WL (mm) | ENC Ripped | Reason |
|---|---|---:|---:|---:|---:|---:|---:|---:|---|
| `3a_only` (neck consistency) | **KEPT** | 25/32 | 341,715 | 73 | 14 | 19 | 244.49 | 8 | Fixes `astar.extra` vs `passable` & `_blockers`/`_remember_conflict` mismatch inside `neck_region` (`test_soft_history_neck_and_turn_cost`). |
| `3d_filter_only` (`_rippable` in `_blockers`) | **KEPT** | 25/32 | 344,931 | 73 | 14 | 20 | 245.35 | **7** | Fixes bug where a soft route touching its own pad cell overlapped by a protected `pairs` net ripped that protected net. |
| `3c_rollback_only` (`self.rips` rollback on `_undo_rip`) | **KEPT** | 25/32 | 355,219 | **51** | 14 | **18** | **237.90** | 8 | Prevents undone rip-ups from silently burning `rip_limit` while retaining `history`. Combined with high-`g` + 3a + 3d, cut QFP expansions 365k -> 298k (-18.2%), WL 280.44 -> 261.38 mm, vias 26 -> 25 at 27/32 routed. |
| `3b_sort_only` (constrained-first `ripped.sort`) | **REJECTED** | **23/32** | 372,251 | 47 | 14 | 19 | 228.69 | 8 | Regressed QFP completion by -2 nets and increased expansions +8.9%. |
| `3b_hist_only` (`step = HISTORY_STEP * (1 + rnd)`) | **REJECTED** | 25/32 | 362,064 | 73 | 14 | 19 | 244.49 | 8 | Zero completion gain, +6.0% expansions. |
| `3b_rippen_only` (round-escalating `rip_penalty`) | **REJECTED** | 25/32 | 366,343 | 73 | 14 | 19 | 244.49 | 8 | Zero completion gain, +7.2% expansions. |
| `3b_hist_plus_rippen` | **REJECTED** | 25/32 | 387,112 | 73 | 14 | 19 | 244.49 | 8 | Zero completion gain, +13.3% expansions. |
| `3c_rollback_and_retry` (immediate 2nd soft search on `_undo_rip`) | **REJECTED** | 25/32 | **868,163** | 61 | **62** | 18 | 242.88 | 8 | Zero completion gain, +154% expansions, 4.4x undone attempts. |
| `3d_filter_plus_3c_rb_retry` | **REJECTED** | 25/32 | 868,163 | 61 | 62 | 18 | 242.88 | 7 | Same +154% expansion blow-up. |
| `3d_filter_3c_3b_rippen` | **REJECTED** | 25/32 | 810,654 | 63 | 60 | 19 | 243.94 | 7 | +137% expansions, zero completion gain. |
| `3d_filter_3c_3b_hist` | **REJECTED** | 25/32 | 813,868 | 61 | 63 | 18 | 242.88 | 7 | +138% expansions, zero completion gain. |
| `3d_filter_3c_3b_both` | **REJECTED** | 25/32 | 913,216 | 63 | 60 | 19 | 243.94 | 7 | +167% expansions, zero completion gain. |

Why escalating `history`/`rip_penalty` and immediate `_undo_rip` retries did not help here: raising congestion penalties without loosening `rip_limit` or geometry forces soft A* to detour farther around movable copper rather than finding genuinely lower-contention corridors, and retrying immediately after an undo doubles soft search cost on already-boxed pins while leaving the underlying rip-up acceptance rule unchanged. By contrast, exact 3D anisotropic lookahead, high-`g` plateau tie-breaking, neck-region consistency, non-ripping protected-group filtering, and `self.rips` rollback on undo each address a concrete mathematical or correctness defect with measurable gains.

### 3.4 KiCad demo boards

Eleven routed boards from KiCad's own [`demos`](https://gitlab.com/kicad/code/kicad/-/tree/master/demos), stripped of tracks and routed with `scripts/improve_bench.py --time-limit 4 --work-rate 85000 --wall-cap 0 --no-images --no-creepage`. Opens and errors are KiCad's DRC on the refilled result; errors the stripped board already had are left out.

| Board | Connections | Open, `be2b9ec` | Open, this branch | New errors, `be2b9ec` | New errors, this branch |
|---|---:|---:|---:|---:|---:|
| CM5_MINIMA_3 | 212 | 13 | 13 | 0 | 0 |
| One-Air-Max | 341 | 10 | **7** | 199 | 199 |
| StickHub | 133 | 33 | 33 | 0 | 0 |
| complex_hierarchy | 84 | 86 | **3** | 0 | 0 |
| ecc83-pp | 14 | 0 | 0 | 0 | 0 |
| ecc83-pp_v2 | 14 | 0 | 0 | 0 | 0 |
| interf_u | 169 | 34 | **33** | 6 | **2** |
| kit-dev-coldfire | 479 | crash | **50** | crash | 0 |
| multichannel_mixer | 177 | 2 | 2 | 1 | 1 |
| pic_programmer | 86 | 2 | **1** | 0 | 0 |
| sonde xilinx | 48 | 1 | 1 | 0 | 0 |

Two of these are bug fixes, not search gains: `complex_hierarchy` has teardrops (each net with one was taken for a plane net and left unrouted), and `kit-dev-coldfire` has a renamed copper layer (KiCad aborted the process when a tuning pattern named it). Without those two, opens go 95 -> 90. Track length and vias are not better: +0.6% length and +31 vias (+3.0%) over the nine boards both versions finish, `complex_hierarchy` aside.

## 4. Reproduction Commands

```bash
# Synthetic multi-layer A*, 32-pin QFP, and enclosed-outlet suites
KICAD_AUTOROUTER_NO_REGISTER=1 KICAD_AUTOROUTER_WORK_RATE=85000 \
  /usr/bin/python3 -u scripts/bench_routing_algorithms.py --json /tmp/kicad-synth-final.json

# Public fixture benchmark & layout-conventions audit
KICAD_AUTOROUTER_NO_REGISTER=1 KICAD_AUTOROUTER_WORK_RATE=85000 \
  xvfb-run -a /usr/bin/python3 scripts/improve_bench.py \
  --reference tests/fixtures/obd2-adapter.kicad_pcb \
  --plugins plugins --out /tmp/kicad-bench-after --work-rate 85000 --no-images
/usr/bin/python3 scripts/conventions.py /tmp/kicad-bench-after/routed.kicad_pcb \
  --json /tmp/kicad-bench-after/conventions.json

# Matched regression comparison against baseline
/usr/bin/python3 scripts/compare-benchmarks.py \
  --case obd=/tmp/kicad-bench-0-baseline/metrics.json,/tmp/kicad-bench-after/metrics.json \
  --out /tmp/kicad-bench-compare.json

# Focused tests for new invariants
KICAD_AUTOROUTER_NO_REGISTER=1 /usr/bin/python3 -u tests/test_astar_3d_heuristic.py
KICAD_AUTOROUTER_NO_REGISTER=1 /usr/bin/python3 -u tests/test_negotiated_ripup.py
```
