"""
MODULE 3 - GUROBI MODEL AND PLAN EXPORT (owner: Michael)

Takes the shipment data (Module 1) and the candidate tours (Module 2), lets the solver
pick the cheapest legal plan, and writes the plan file the checker reads.

The model is written once and handed to either solver:
  --solver gurobi  (default) needs a full Gurobi licence; the pip licence stops at 2,000 variables
  --solver highs   free and open source (pip install highspy), through the adapter in lp.py

Six-step class pattern: indices -> addVars -> setObjective -> addConstrs (one family
per rule) -> optimize -> check status -> read .X

Run:
  python -m repositioning.model data/project2_main.xlsx results/plan_main.xlsx
  python -m repositioning.model data/project2_main.xlsx results/plan_main.xlsx --solver highs
Options for the penalty analysis: --excess-mult 2  --late-mult 0.5  --time-limit 3600
"""
import argparse, time
from collections import defaultdict
import pandas as pd

from .data import load_instance, shipment_table, shipment_times
from .tours import SETTINGS, build_tours


LATE_CAP = 12.0        # main file: an empty may be ready at most 12 h after the deadline
EARLY = {False: 48.0, True: 6.0}   # a move is tied to a shipment if it drops at most this many h
                                   # before the deadline (simplified: 48, main: 6). An empty that
                                   # arrives earlier is used as own stock: same plan, same cost.


def q(t):
    """Absolute hours -> quarter-hour step (14.25 h -> 57)."""
    return int(round(4 * t))


# ---------------------------------------------------------------------------
# Ways to cover each shipment (computed before the model, like a coverage table)
# ---------------------------------------------------------------------------
def coverage_options(inst, ships, moves):
    """Each option w = (shipment, kind, ref, ready, late_cost, timeline).
    kind 'own': an empty already at the origin, reserved at ready time s.
    kind 'move': the empty dropped by move m, ready at its drop end.
    Simplified: ready = deadline only. Main: also every quarter hour up to 12 h late (R2, R4)."""
    late = inst["late_allowed"]
    opts = []
    for j, s in ships.iterrows():
        D, rate = s["deadline"], s["late_rate"]
        slots = [D + 0.25 * i for i in range(int(4 * LATE_CAP) + 1)] if late else [D]
        for r in slots:
            t = shipment_times(inst, j, r)
            if t["release"] <= inst["H"]:                               # R5
                opts.append((j, "own", None, r, rate * (r - D), t))
        ok = ((moves["to"] == s["origin"]) & (moves["drop_end"] >= D - EARLY[inst["is_main"]])
              & (moves["drop_end"] <= D + (LATE_CAP if late else 0)))
        for m, e in moves.loc[ok, "drop_end"].items():
            t = shipment_times(inst, j, e)
            if t["release"] <= inst["H"]:
                opts.append((j, "move", m, e, rate * max(0.0, e - D), t))
    return opts


# ---------------------------------------------------------------------------
# Build the model
# ---------------------------------------------------------------------------
def solver_api(solver):
    """The four things the model needs from a solver library: Model, quicksum, BINARY, MINIMIZE."""
    if solver == "gurobi":
        import gurobipy as gp
        return gp.Model, gp.quicksum, gp.GRB.BINARY, gp.GRB.MINIMIZE
    if solver == "highs":
        from . import lp
        return lp.Model, lp.quicksum, lp.BINARY, lp.MINIMIZE
    raise ValueError(f"unknown solver {solver!r}: use 'gurobi' or 'highs'")


def build_model(inst, ships, tours, moves, excess_mult=1.0, late_mult=1.0, solver="gurobi"):
    Model, quicksum, BINARY, MINIMIZE = solver_api(solver)
    m = Model("empty_repositioning")
    main = inst["is_main"]

    # ---- Step 1: indices --------------------------------------------------
    F, J, R = inst["F"], list(ships.index), list(tours.index)
    T = range(q(inst["H"]))                    # quarter hours; step t = interval [t/4, t/4 + 0.25)
    opts = coverage_options(inst, ships, moves)
    W = range(len(opts))                       # coverage options
    W_of_j = defaultdict(list)                 # options of each shipment
    W_of_move = defaultdict(list)              # options that use the empty of move m
    for w, (j, kind, ref, *_rest) in enumerate(opts):
        W_of_j[j].append(w)
        if kind == "move":
            W_of_move[ref].append(w)

    # ---- Step 2: variables ------------------------------------------------
    z = m.addVars(R, vtype=BINARY, name="z")        # tour r is driven
    x = m.addVars(W, vtype=BINARY, name="x")        # shipment covered by option w
    U = m.addVars(F, T, lb=0, name="U")                 # usable, unpromised empties
    P = m.addVars(F, T, lb=0, name="P")                 # physical empties
    L = m.addVars(F, T, lb=0, name="L")                 # loaded trailers in the yard
    E = m.addVars(F, T, lb=0, name="E") if main else None   # empties above the allowance

    # ---- Step 3: objective ------------------------------------------------
    tour_cost = quicksum(tours.at[r, "cost"] * z[r] for r in R)
    late_cost = quicksum(late_mult * opts[w][4] * x[w] for w in W if opts[w][4] > 0)
    loaded = ships["loaded_cost"].sum()                  # same in every plan
    obj = tour_cost + late_cost + loaded
    if main:
        beta = inst["facilities"]["excess_penalty_cad_per_trailer_hour"] * excess_mult
        obj += quicksum(0.25 * beta[g] * E[g, t] for g in F for t in T)
    m.setObjective(obj, MINIMIZE)

    # ---- Step 4: constraints ---------------------------------------------
    # (1) every shipment covered exactly once, by own stock or by one moved empty   R1, R2
    m.addConstrs((quicksum(x[w] for w in W_of_j[j]) == 1 for j in J), name="cover")

    # (2) a moved empty serves at most one shipment, and only if its tour runs       R1, R6
    tour_of = moves["tour_id"]
    m.addConstrs((quicksum(x[w] for w in W_of_move[mv]) <= z[tour_of[mv]] for mv in W_of_move),
                 name="link")

    # (3) one tour per tractor per day                                               R10
    groups = tours.groupby(["tractor", "day"]).groups
    m.addConstrs((quicksum(z[r] for r in groups[k, d]) <= 1 for (k, d) in groups), name="one_shift")

    # Events: (yard, quarter hour) -> list of linear terms, plus fixed numbers
    dU, dP, dL = defaultdict(list), defaultdict(list), defaultdict(list)
    cU, cP = defaultdict(float), defaultdict(float)
    NT = len(T)
    def at(t):
        return q(t) if q(t) < NT else None      # events at or after the horizon end are dropped

    for g, n in inst["trailers"].groupby("facility_id").size().items():
        cU[g, 0] += n; cP[g, 0] += n           # initial empties (available_from = 0)
    for mv, rw in moves.iterrows():           # every move of every candidate tour
        zr = z[rw["tour_id"]]
        dU[rw["from"], at(rw["hook"])].append(-zr)               # hook starts: not usable
        dP[rw["from"], at(rw["hook"] + 0.25)].append(-zr)        # leaves the yard
        dP[rw["to"], at(rw["drop_start"])].append(zr)            # in the yard from drop start
        promised = quicksum(x[w] for w in W_of_move.get(mv, []))
        dU[rw["to"], at(rw["drop_end"])].append(zr - promised)   # usable unless promised
    for w, (j, kind, ref, ready, lc, t) in enumerate(opts):
        o, d = ships.at[j, "origin"], ships.at[j, "destination"]
        if kind == "own":
            dU[o, at(ready)].append(-x[w])                       # reserved at its ready time
        dP[o, at(t["load_start"])].append(-x[w])                 # stops being an empty
        dL[o, at(t["load_start"])].append(x[w])                  # being loaded
        dL[o, at(t["loaded_depart"])].append(-x[w])              # carrier leaves
        dL[d, at(t["service_start"])].append(x[w])               # dropped and unloaded
        if at(t["release"]) is not None:
            dL[d, at(t["release"])].append(-x[w])
            dP[d, at(t["release"])].append(x[w])                 # an empty again
            dU[d, at(t["release"])].append(x[w])

    def prev(X, g, t):
        return X[g, t - 1] if t > 0 else 0

    # (4) usable empties: balance, never negative (lower bound 0)                    R6
    m.addConstrs((U[g, t] == prev(U, g, t) + cU[g, t] + quicksum(dU[g, t]) for g in F for t in T),
                 name="usable")
    # (5) physical empties: balance                                                  R7
    m.addConstrs((P[g, t] == prev(P, g, t) + cP[g, t] + quicksum(dP[g, t]) for g in F for t in T),
                 name="physical")
    # (6) loaded trailers in the yard: balance                                      R9
    m.addConstrs((L[g, t] == prev(L, g, t) + quicksum(dL[g, t]) for g in F for t in T), name="loaded")
    # (7) yard capacity, always hard                                                 R9
    cap = inst["facilities"]["trailer_capacity"]
    m.addConstrs((P[g, t] + L[g, t] <= cap[g] for g in F for t in T), name="capacity")
    # (8) allowance: hard on the simplified file, charged on the main file           R8
    allow = inst["facilities"]["empty_allowance"]
    if main:
        m.addConstrs((E[g, t] >= P[g, t] - allow[g] for g in F for t in T), name="excess")
    else:
        m.addConstrs((P[g, t] <= allow[g] for g in F for t in T), name="allowance")

    return m, {"z": z, "x": x, "U": U, "P": P, "L": L, "E": E, "opts": opts}


# ---------------------------------------------------------------------------
# Solve with Gurobi and read the answer
# ---------------------------------------------------------------------------
def solve(m, v, time_limit):
    """Solve with whichever solver built m, then read the answer (after checking the status)."""
    from . import lp
    if isinstance(m, lp.Model):
        m.optimize(time_limit=time_limit, mip_gap=1e-4)
        info = {"solver": m.version,
                "status": {lp.OPTIMAL: "OPTIMAL", lp.TIME_LIMIT: "TIME_LIMIT"}.get(m.Status, m.status_text),
                "note": m.status_text, "runtime_s": round(m.runtime, 1)}
        optimal, time_limit_hit = lp.OPTIMAL, lp.TIME_LIMIT
    else:
        import gurobipy as gp
        from gurobipy import GRB
        m.Params.MIPGap = 1e-4
        m.Params.TimeLimit = time_limit
        t0 = time.time()
        m.optimize()
        info = {"solver": "Gurobi " + ".".join(map(str, gp.gurobi.version())),
                "status": {GRB.OPTIMAL: "OPTIMAL", GRB.TIME_LIMIT: "TIME_LIMIT"}.get(m.Status, str(m.Status)),
                "runtime_s": round(time.time() - t0, 1)}
        optimal, time_limit_hit = GRB.OPTIMAL, GRB.TIME_LIMIT
    # always check the status before reading any value
    if not (m.Status == optimal or (m.Status == time_limit_hit and m.SolCount > 0)):
        raise RuntimeError(f"No plan to report: solver status {info['status']}")
    info.update(objective=m.ObjVal, gap=m.MIPGap, variables=m.NumVars, binaries=m.NumBinVars,
                constraints=m.NumConstrs)
    vals = {k: {i: var.X for i, var in v[k].items()} for k in ["z", "x", "E"] if v[k] is not None}
    return vals, info


# ---------------------------------------------------------------------------
# Plan: name the physical trailers, then write the sheets
# ---------------------------------------------------------------------------
def extract_plan(inst, ships, tours, moves, v, vals, info):
    opts = v["opts"]
    chosen = [r for r in tours.index if vals["z"][r] > 0.5]
    used = moves[moves["tour_id"].isin(chosen)].copy()
    picked = [opts[w] for w, val in vals["x"].items() if val > 0.5]
    by_ship = {o[0]: o for o in picked}
    promise = {o[2]: o[0] for o in picked if o[1] == "move"}       # move -> shipment

    # Replay in time order; at the same moment trailers arrive before any is taken.
    ev = [(row["available_from"], 0, "arrive", (row["facility_id"], tr)) for tr, row in inst["trailers"].iterrows()]
    ev += [(rw["hook"], 1, "hook", mv) for mv, rw in used.iterrows()]
    ev += [(rw["drop_end"], 0, "drop", mv) for mv, rw in used.iterrows()]
    ev += [(o[3], 1, "reserve", o[0]) for o in picked if o[1] == "own"]
    free = defaultdict(list)                 # yard -> [(since, trailer)]
    tr_move, tr_ship = {}, {}
    while ev:
        ev.sort(key=lambda e: (e[0], e[1]))
        t, _, kind, data = ev.pop(0)
        if kind == "arrive":
            free[data[0]].append((t, data[1]))
        elif kind == "hook":
            f = used.at[data, "from"]; free[f].sort()
            tr_move[data] = free[f].pop(0)[1]
        elif kind == "drop":
            tr = tr_move[data]
            if data in promise:
                j = promise[data]; tr_ship[j] = tr
                ev.append((by_ship[j][5]["release"], 0, "arrive", (ships.at[j, "destination"], tr)))
            else:
                free[used.at[data, "to"]].append((t, tr))
        elif kind == "reserve":
            o = ships.at[data, "origin"]; free[o].sort()
            tr_ship[data] = free[o].pop(0)[1]
            ev.append((by_ship[data][5]["release"], 0, "arrive", (ships.at[data, "destination"], tr_ship[data])))

    used["trailer"] = [tr_move[mv] for mv in used.index]
    used["covers_shipment"] = [promise.get(mv, "") for mv in used.index]
    used["tractor"] = [tours.at[r, "tractor"] for r in used["tour_id"]]
    used = used[["tour_id", "seq", "tractor", "trailer", "from", "to", "hook", "drop_start", "drop_end",
                 "covers_shipment"]].sort_values(["hook", "tractor"])
    tsheet = tours.loc[chosen].copy()

    srows = []
    for j in ships.index:
        jj, kind, ref, ready, lc, t = by_ship[j]
        srows.append({"shipment_id": j, "covered_by": "own stock" if kind == "own" else ref,
                      "trailer": tr_ship[j], "origin": ships.at[j, "origin"],
                      "destination": ships.at[j, "destination"], "deadline": ships.at[j, "deadline"],
                      "ready": ready, "late_hours": t["late_hours"], "late_penalty": lc,
                      "load_start": t["load_start"], "loaded_depart": t["loaded_depart"],
                      "service_start": t["service_start"], "release": t["release"],
                      "loaded_service": ships.at[j, "loaded_cost"]})
    ssheet = pd.DataFrame(srows).set_index("shipment_id")

    beta = inst["facilities"]["excess_penalty_cad_per_trailer_hour"]
    E = vals.get("E", {})
    s = {"bobtail": tsheet["cost_bobtail"].sum(), "empty_towing": tsheet["cost_towing"].sum(),
         "duty_time": tsheet["cost_duty"].sum(), "move_fees": tsheet["cost_fees"].sum(),
         "loaded_service": ssheet["loaded_service"].sum(), "late_penalty": ssheet["late_penalty"].sum(),
         "excess_penalty": sum(0.25 * beta[g] * val for (g, t), val in E.items())}
    s["total_cost"] = sum(s.values())
    s.update({"bobtail_km": tsheet["bobtail_km"].sum(), "towing_km": tsheet["towing_km"].sum(),
              "shipments_on_time": int((ssheet["late_hours"] <= 1e-9).sum()),
              "late_hours": ssheet["late_hours"].sum(),
              "excess_trailer_hours": sum(0.25 * val for val in E.values()),
              "covered_by_own_stock": int((ssheet["covered_by"] == "own stock").sum()),
              "empty_moves": len(used), "tractor_shifts": len(tsheet),
              "two_move_tours": int((tsheet["n_moves"] == 2).sum()),
              "candidate_tours": len(tours), **info})
    return tsheet, used, ssheet, pd.Series(s, name="value")


def write_plan(path, tsheet, msheet, ssheet, summary):
    with pd.ExcelWriter(path) as xw:
        tsheet.to_excel(xw, sheet_name="tours")
        msheet.to_excel(xw, sheet_name="moves")
        ssheet.to_excel(xw, sheet_name="shipments")
        summary.to_frame().to_excel(xw, sheet_name="summary")


def prepare(data_path):
    inst = load_instance(data_path)
    ships = shipment_table(inst)
    tours, moves = build_tours(inst, SETTINGS["main" if inst["is_main"] else "simplified"])
    return inst, ships, tours, moves


def main():
    ap = argparse.ArgumentParser(description="Plan a week of empty-trailer moves.")
    ap.add_argument("data", help="input workbook, e.g. data/project2_main.xlsx")
    ap.add_argument("out", help="plan workbook to write, e.g. results/plan_main.xlsx")
    ap.add_argument("--solver", choices=["gurobi", "highs"], default="gurobi")
    ap.add_argument("--excess-mult", type=float, default=1.0, help="scale the excess-empty rate")
    ap.add_argument("--late-mult", type=float, default=1.0, help="scale the late rates")
    ap.add_argument("--time-limit", type=float, default=3600, help="seconds")
    a = ap.parse_args()

    t0 = time.time()
    inst, ships, tours, moves = prepare(a.data)
    print(f"{len(tours):,} candidate tours built in {time.time() - t0:.0f} s")
    m, v = build_model(inst, ships, tours, moves, a.excess_mult, a.late_mult, solver=a.solver)
    vals, info = solve(m, v, a.time_limit)
    tsheet, msheet, ssheet, summary = extract_plan(inst, ships, tours, moves, v, vals, info)
    write_plan(a.out, tsheet, msheet, ssheet, summary)
    print(summary.to_string())
    print(f"plan written to {a.out}")


if __name__ == "__main__":
    main()
