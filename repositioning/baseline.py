"""
NEAREST-EMPTY BASELINE

The rule, with every tie-break, so anyone can rerun it and get the same plan:
 1. Take shipments in deadline order (absolute hours); ties by shipment_id.
 2. If a free empty is at the origin by the deadline, use it: no move. If several,
    the one free the longest, then the lowest trailer_id.
 3. Otherwise try source facilities from nearest to farthest by lane distance to the
    origin (ties: facility_id). At each source, try its free empties in order of
    when they became free (ties: trailer_id). For each, try days from the deadline
    day back to Day 0 (latest first), and on each day the tractors in tractor_id
    order that have no tour yet that day. The tractor leaves at shift start, or later
    if the empty is not free yet. Take the first combination that obeys every tractor
    rule and yard limit and drops by the deadline. One move per tractor shift.
 4. Main file only: if nothing drops by the deadline, take the combination with the
    smallest lateness (up to 12 h, same tie-breaking order) and charge the late penalty.
Excess empties are never managed by the rule; on the main file they are just charged.

Run: python -m repositioning.baseline data/project2_main.xlsx results/baseline_main.xlsx
"""
import sys, math
from collections import defaultdict
import numpy as np
import pandas as pd

from .data import lane, load_instance, opening_hours, shipment_table, shipment_times
from .tours import follow_tour, price

LATE_CAP = 12.0


def q(t):
    return int(round(4 * t))


def run_baseline(inst):
    ships = shipment_table(inst).sort_index().sort_values("deadline", kind="stable")   # deadline, then id
    F, NT = inst["F"], q(inst["H"])
    fac = inst["facilities"]
    P = {g: np.zeros(NT) for g in F}          # physical empties per quarter hour
    Lc = {g: np.zeros(NT) for g in F}         # loaded trailers per quarter hour
    where = {}                                # trailer -> (site, free since)
    for tr, row in inst["trailers"].iterrows():
        where[tr] = (row["facility_id"], float(row["available_from"]))
        P[row["facility_id"]][q(row["available_from"]):] += 1
    busy = set()                              # (tractor, day) already used
    tours, moves, srows = [], [], []

    def change(arr, g, t0, t1, d):
        arr[g][q(t0):min(q(t1), NT)] += d

    def fits_yards(changes):
        """Apply tentative changes, check capacity (both files) and allowance (simplified), undo if bad."""
        for arr, g, t0, t1, d in changes:
            change(arr, g, t0, t1, d)
        ok = True
        for _, g, t0, t1, d in changes:
            if d > 0:
                a, b = q(t0), min(q(t1), NT)
                if (P[g][a:b] + Lc[g][a:b] > fac.at[g, "trailer_capacity"] + 1e-9).any():
                    ok = False
                if not inst["is_main"] and (P[g][a:b] > fac.at[g, "empty_allowance"] + 1e-9).any():
                    ok = False
        if not ok:
            for arr, g, t0, t1, d in changes:
                change(arr, g, t0, t1, -d)
        return ok

    def shipment_changes(j, t):
        o, d = ships.at[j, "origin"], ships.at[j, "destination"]
        return [(P, o, t["load_start"], inst["H"], -1),            # stops being an empty
                (Lc, o, t["load_start"], t["loaded_depart"], 1),
                (Lc, d, t["service_start"], t["release"], 1),
                (P, d, t["release"], inst["H"], 1)]                 # an empty again

    for j, s in ships.iterrows():
        D, o = s["deadline"], s["origin"]
        # step 2: own stock at the origin
        local = sorted((since, tr) for tr, (site, since) in where.items() if site == o and since <= D)
        done = False
        for since, tr in local:
            t = shipment_times(inst, j, D)
            if fits_yards(shipment_changes(j, t)):
                where[tr] = (s["destination"], t["release"])
                srows.append({"shipment_id": j, "covered_by": "own stock", "trailer": tr, "ready": D, **t})
                done = True
                break
        if done:
            continue
        # step 3 (and 4 on the main file): nearest source, then trailer, then day, then tractor
        sources = sorted((f for f in F if f != o), key=lambda f: (lane(inst, f, o)[0], f))
        best = None                                           # (lateness, order, option)
        order = 0
        for f in sources:
            cands = sorted((since, tr) for tr, (site, since) in where.items() if site == f)
            for since, tr in cands:
                days = range(int(D // 24), -1, -1)
                if inst["late_allowed"]:
                    days = list(days) + [int(D // 24) + 1]
                for day in days:
                    for k, row in inst["tractors"].iterrows():
                        if (k, day) in busy:
                            continue
                        d_open, _ = opening_hours(inst, row["home_depot_id"])
                        start = 24 * day + max(row["shift_start_hour"], d_open)
                        dep = max(start, math.ceil(4 * (since - lane(inst, row["home_depot_id"], f)[1])) / 4)
                        res = follow_tour(inst, row, day, dep, [(f, o)])
                        if res is None:
                            continue
                        mv, ret, drive, bob, tow = res
                        hook, dstart, dend = mv[0][2], mv[0][3], mv[0][4]
                        late = max(0.0, dend - D)
                        if late > 0 and (not inst["late_allowed"] or late > LATE_CAP):
                            continue
                        order += 1
                        if best is not None and (late, order) >= (best[0], best[1]):
                            continue
                        t = shipment_times(inst, j, dend)
                        if t["release"] > inst["H"]:
                            continue
                        ch = [(P, f, hook + 0.25, inst["H"], -1), (P, o, dstart, inst["H"], 1)] + shipment_changes(j, t)
                        if not fits_yards(ch):
                            continue
                        for arr, g, t0, t1, dd in ch:     # undo; re-applied if this one wins
                            change(arr, g, t0, t1, -dd)
                        best = (late, order, (f, tr, day, k, row, dep, res, t, ch))
                        if late == 0:
                            break
                    if best is not None and best[0] == 0:
                        break
                if best is not None and best[0] == 0:
                    break
            if best is not None and best[0] == 0:
                break
        if best is None:
            raise RuntimeError(f"baseline found no way to cover {j}")
        f, tr, day, k, row, dep, (mv, ret, drive, bob, tow), t, ch = best[2]
        for arr, g, t0, t1, dd in ch:
            change(arr, g, t0, t1, dd)
        busy.add((k, day))
        rid = f"B{len(tours) + 1:04d}"
        tours.append({"tour_id": rid, "tractor": k, "driver": row["driver_name"], "depot": row["home_depot_id"],
                      "day": day, "depart": dep, "return": ret, "drive_hours": drive, "duty_hours": ret - dep,
                      "bobtail_km": bob, "towing_km": tow, "n_moves": 1, **price(row, dep, ret, bob, tow, 1)})
        moves.append({"move_id": f"{rid}-1", "tour_id": rid, "seq": 1, "tractor": k, "trailer": tr,
                      "from": f, "to": o, "hook": mv[0][2], "drop_start": mv[0][3], "drop_end": mv[0][4],
                      "covers_shipment": j})
        where[tr] = (s["destination"], t["release"])
        srows.append({"shipment_id": j, "covered_by": f"{rid}-1", "trailer": tr, **t})

    tsheet = pd.DataFrame(tours).set_index("tour_id")
    msheet = pd.DataFrame(moves).set_index("move_id")
    sh = pd.DataFrame(srows).set_index("shipment_id").loc[sorted(r["shipment_id"] for r in srows)]
    base = shipment_table(inst)
    for c in ["origin", "destination", "deadline"]:
        sh[c] = base.loc[sh.index, c]
    sh["late_penalty"] = sh["late_hours"] * base.loc[sh.index, "late_rate"]
    sh["loaded_service"] = base.loc[sh.index, "loaded_cost"]
    sh = sh[["covered_by", "trailer", "origin", "destination", "deadline", "ready", "late_hours", "late_penalty",
             "load_start", "loaded_depart", "service_start", "release", "loaded_service"]]
    allow = fac["empty_allowance"]; beta = fac["excess_penalty_cad_per_trailer_hour"]
    exc_h = sum(0.25 * np.clip(P[g] - allow[g], 0, None).sum() for g in F)
    exc_c = sum(0.25 * beta[g] * np.clip(P[g] - allow[g], 0, None).sum() for g in F) if inst["is_main"] else 0.0
    summ = {"bobtail": tsheet["cost_bobtail"].sum(), "empty_towing": tsheet["cost_towing"].sum(),
            "duty_time": tsheet["cost_duty"].sum(), "move_fees": tsheet["cost_fees"].sum(),
            "loaded_service": sh["loaded_service"].sum(), "late_penalty": sh["late_penalty"].sum(),
            "excess_penalty": exc_c}
    summ["total_cost"] = sum(summ.values())
    summ.update({"bobtail_km": tsheet["bobtail_km"].sum(), "towing_km": tsheet["towing_km"].sum(),
                 "shipments_on_time": int((sh["late_hours"] <= 1e-9).sum()), "late_hours": sh["late_hours"].sum(),
                 "excess_trailer_hours": exc_h if inst["is_main"] else 0.0,
                 "covered_by_own_stock": int((sh["covered_by"] == "own stock").sum()),
                 "empty_moves": len(msheet), "tractor_shifts": len(tsheet), "two_move_tours": 0,
                 "solver": "nearest-empty rule (no solver)"})
    return tsheet, msheet, sh, pd.Series(summ, name="value")


def main():
    from .model import write_plan        # same plan format as the model, so the checker reads both
    if len(sys.argv) != 3:
        sys.exit("usage: python -m repositioning.baseline DATA.xlsx OUT.xlsx")
    out = run_baseline(load_instance(sys.argv[1]))
    write_plan(sys.argv[2], *out)
    print(out[3].to_string())


if __name__ == "__main__":
    main()
