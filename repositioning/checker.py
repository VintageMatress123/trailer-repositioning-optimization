"""
INDEPENDENT FEASIBILITY CHECKER (owner: Sabina)

Reads only the workbook and an exported plan. It imports nothing from the model,
the tour builder or the baseline, and it never looks at a solver status. From the
plan it rebuilds:
  - each tractor's timeline (shift, depot hours, opening hours, driving, duty, one
    shift per day, one trailer at a time, home depot)
  - each trailer's location over time (hooked only where it is and once it is free;
    never in two activities at once)
  - the ready time, loading, loaded trip and release of every shipment, recomputed
    from the actual ready time
  - the three yard counts every quarter hour: usable empties, physical empties
    (allowance) and occupancy (capacity)
  - the cost by component, compared with what the plan claims
Main file: late hours and excess empty-trailer hours are PERMITTED if charged
correctly; anything else is a VIOLATION (over capacity, a trailer used before it is
there, a broken shift, a wrong charge or a release that was not moved).

Run: python -m repositioning.checker data/project2_main.xlsx results/plan_main.xlsx
"""
import sys, math, time
from collections import defaultdict
import numpy as np
import pandas as pd

EPS = 1e-6


class Workbook:
    def __init__(self, path):
        wb = pd.read_excel(path, sheet_name=None)
        par = wb["parameters"].set_index("parameter")["value"]
        self.fac = wb["facilities"].set_index("facility_id")
        self.dep = wb["depots"].set_index("depot_id")
        self.trk = wb["tractors"].set_index("tractor_id")
        self.shp = wb["shipments"].set_index("shipment_id")
        self.trl = wb["trailer_state"].set_index("trailer_id")
        self.H = 24 * int(par["horizon_end_day"])
        self.hook, self.drop = float(par["hook_hours"]), float(par["drop_hours"])
        self.late_ok = int(par.get("late_allowed", 0)) == 1
        self.excess_ok = int(par.get("excess_allowed", 0)) == 1
        self.lanes = {(r.origin_id, r.destination_id): (float(r.distance_km), float(r.drive_hours))
                      for r in wb["lanes"].itertuples()}

    def lane(self, a, b):
        return (0.0, 0.0) if a == b else self.lanes[(a, b)]

    def hours(self, site):
        r = self.fac.loc[site] if site in self.fac.index else self.dep.loc[site]
        return float(r.open_hour), float(r.close_hour)

    def inside_open(self, site, t, dur):
        """Is [t, t + dur] inside one opening interval? (ending exactly at closing is fine)"""
        o, c = self.hours(site)
        if o == 0 and c == 24:
            return True
        d = math.floor(t / 24 + EPS)
        return 24 * d + o - EPS <= t and t + dur <= 24 * d + c + EPS

    def first_open(self, site, t, dur):
        """Earliest moment >= t at which [s, s + dur] fits an opening interval (quarter-hour scan)."""
        s = t
        for _ in range(24 * 4 * 5):
            if self.inside_open(site, s, dur):
                return s
            s = math.floor(s * 4 + 1 + EPS) / 4
        return None


def check(data_path, plan_path):
    t_start = time.time()
    wb = Workbook(data_path)
    plan = pd.read_excel(plan_path, sheet_name=None)
    tours = plan["tours"].set_index("tour_id")
    moves = plan["moves"].set_index("move_id")
    ships = plan["shipments"].set_index("shipment_id")
    claim = plan["summary"].set_index(plan["summary"].columns[0])["value"]
    V, permitted = [], []                    # violations, permitted-and-charged items
    cost = defaultdict(float)
    km = defaultdict(float)

    # ---------------- 1. tractors ----------------
    for (k, d), grp in tours.groupby(["tractor", "day"]):
        if len(grp) > 1:
            V.append(f"tractor {k} double-booked: {len(grp)} shifts on day {d}")
    for r, tr in tours.iterrows():
        k = tr["tractor"]
        if k not in wb.trk.index:
            V.append(f"{r}: unknown tractor {k}"); continue
        row = wb.trk.loc[k]; depot = row["home_depot_id"]; day = int(tr["day"])
        if tr.get("depot", depot) != depot:
            V.append(f"{r}: tour does not start at {k}'s home depot {depot}")
        do, dc = wb.hours(depot)
        start = 24 * day + max(row["shift_start_hour"], do)
        end = 24 * day + min(row["shift_end_hour"], dc)
        if tr["depart"] < start - EPS:
            V.append(f"{r}: {k} leaves at {tr['depart']} before its shift/depot opens ({start})")
        mv = moves[moves["tour_id"] == r].sort_values("seq")
        pos, t, drive, bob, tow, holding = depot, float(tr["depart"]), 0.0, 0.0, 0.0, False
        for m, x in mv.iterrows():
            kmh = wb.lane(pos, x["from"]); bob += kmh[0]; drive += kmh[1]; t += kmh[1]
            if x["hook"] < t - EPS:
                V.append(f"{m}: hook at {x['hook']} before {k} can reach {x['from']} ({t})")
            if not wb.inside_open(x["from"], x["hook"], wb.hook):
                V.append(f"{m}: hook at {x['hook']} while {x['from']} is closed")
            kmh = wb.lane(x["from"], x["to"]); tow += kmh[0]; drive += kmh[1]
            arrive = x["hook"] + wb.hook + kmh[1]
            if x["drop_start"] < arrive - EPS:
                V.append(f"{m}: drop at {x['drop_start']} before arrival at {x['to']} ({arrive})")
            if not wb.inside_open(x["to"], x["drop_start"], wb.drop):
                V.append(f"{m}: drop at {x['drop_start']} while {x['to']} is closed")
            if abs(x["drop_end"] - x["drop_start"] - wb.drop) > EPS:
                V.append(f"{m}: drop does not take {wb.drop} h")
            if x["from"] not in wb.fac.index or x["to"] not in wb.fac.index:
                V.append(f"{m}: trailers can only move between facilities")
            pos, t = x["to"], float(x["drop_end"])
        kmh = wb.lane(pos, depot); bob += kmh[0]; drive += kmh[1]
        if tr["return"] < t + kmh[1] - EPS:
            V.append(f"{r}: returns at {tr['return']} before it can reach {depot} ({t + kmh[1]})")
        if tr["return"] > end + EPS:
            V.append(f"{r}: {k} returns at {tr['return']} after shift end / depot close ({end})")
        if drive > row["max_drive_hours"] + EPS:
            V.append(f"{r}: {k} drives {drive} h > {row['max_drive_hours']}")
        duty = tr["return"] - tr["depart"]
        if duty > row["max_duty_hours"] + EPS:
            V.append(f"{r}: {k} on duty {duty} h > {row['max_duty_hours']}")
        cost["bobtail"] += bob * row["bobtail_cad_per_km"]
        cost["empty_towing"] += tow * row["towing_cad_per_km"]
        cost["duty_time"] += duty * row["duty_cad_per_hour"]
        cost["move_fees"] += len(mv) * row["move_fee_cad"]
        km["bobtail"] += bob; km["towing"] += tow

    # ---------------- 2. shipments: recompute every time from the actual ready time ----------------
    stime = {}
    for j, s in wb.shp.iterrows():
        if j not in ships.index:
            V.append(f"{j}: not served"); continue
        p = ships.loc[j]
        D = 24 * s["day"] + s["deadline_hour"]
        if p["covered_by"] != "own stock":
            if p["covered_by"] not in moves.index:
                V.append(f"{j}: covered by unknown move {p['covered_by']}"); continue
            mvr = moves.loc[p["covered_by"]]
            if mvr["to"] != s["origin_id"] or mvr["trailer"] != p["trailer"]:
                V.append(f"{j}: move {p['covered_by']} does not bring trailer {p['trailer']} to {s['origin_id']}")
            ready = float(mvr["drop_end"])                 # actual ready time = drop finished
        else:
            ready = float(p["ready"])                      # reserved at its ready time
        if abs(ready - p["ready"]) > EPS:
            V.append(f"{j}: plan says ready {p['ready']}, actual ready {ready}")
        late = max(0.0, ready - D)
        if late > EPS:
            if not wb.late_ok:
                V.append(f"{j}: missed deadline, ready at {ready} > deadline {D}")
            else:
                permitted.append(f"{j}: {late:.2f} late hours charged at {s['late_penalty_cad_per_hour']}/h")
        cost["late_penalty"] += late * s["late_penalty_cad_per_hour"]
        ls = wb.first_open(s["origin_id"], max(D, ready), s["loading_hours"] + wb.hook)
        dep = ls + s["loading_hours"] + wb.hook
        arr = dep + wb.lane(s["origin_id"], s["destination_id"])[1]
        ss = wb.first_open(s["destination_id"], arr, wb.drop + s["unloading_hours"])
        rel = ss + wb.drop + s["unloading_hours"]
        if rel > wb.H + EPS:
            V.append(f"{j}: finishes at {rel}, after the horizon {wb.H}")
        for col, val in (("load_start", ls), ("loaded_depart", dep), ("service_start", ss), ("release", rel)):
            if abs(p[col] - val) > EPS:
                V.append(f"{j}: {col} should be {val} given ready time {ready}, plan says {p[col]}")
        if abs(p["late_hours"] - late) > EPS or abs(p["late_penalty"] - late * s["late_penalty_cad_per_hour"]) > 0.01:
            V.append(f"{j}: late hours/penalty misreported ({p['late_hours']}, {p['late_penalty']}) vs ({late}, "
                     f"{late * s['late_penalty_cad_per_hour']})")
        cost["loaded_service"] += s["loaded_service_cost_cad"]
        stime[j] = (ready, ls, dep, ss, rel, s["origin_id"], s["destination_id"])

    # ---------------- 3. trailers over time ----------------
    NT = int(round(4 * wb.H))
    phys = {g: np.zeros(NT) for g in wb.fac.index}       # physical empties
    load = {g: np.zeros(NT) for g in wb.fac.index}       # loaded trailers (being loaded / unloaded)
    usable = {g: np.zeros(NT) for g in wb.fac.index}     # usable, unpromised empties
    def add(arr, g, t0, t1, d=1):
        a, b = int(round(4 * t0)), min(int(round(4 * t1)), NT)
        if b > a: arr[g][a:b] += d
    ev = defaultdict(list)                                # trailer -> events
    for m, x in moves.iterrows():
        ev[x["trailer"]] += [(x["hook"], 1, "hook", m), (x["drop_end"], 0, "drop", m)]
    for j, p in ships.iterrows():
        if j in stime:
            ev[p["trailer"]] += [(stime[j][0], 1, "use", j), (stime[j][4], 0, "release", j)]
    for tr in set(ev) - set(wb.trl.index):
        V.append(f"unknown trailer {tr}")
    for tr, row in wb.trl.iterrows():
        site, since, state = row["facility_id"], float(row["available_from"]), "free"
        pstart = since                                    # physically here since
        for t, _, kind, ref in sorted(ev.get(tr, []), key=lambda e: (e[0], e[1])):
            if kind == "hook":
                x = moves.loc[ref]
                if state != "free" or site != x["from"] or since > t + EPS:
                    V.append(f"{ref}: trailer {tr} hooked at {x['from']} at {t}, but it is "
                             f"{state} at {site} (usable from {since})")
                add(phys, site, pstart, t + wb.hook); add(usable, site, since, t)
                state, site = "moving", None
            elif kind == "drop":
                x = moves.loc[ref]
                site, since, state, pstart = x["to"], t, "free", x["drop_start"]
            elif kind == "use":
                ready, ls, dep, ss, rel, o, d = stime[ref]
                if state != "free" or site != o or since > ready + EPS:
                    V.append(f"{ref}: trailer {tr} must be free at {o} by {ready}, but it is {state} at "
                             f"{site} (usable from {since})")
                add(phys, o, pstart, ls); add(usable, o, since, min(ready, ls))
                add(load, o, ls, dep); add(load, d, ss, rel)
                state, site = "loaded", None
            elif kind == "release":
                ready, ls, dep, ss, rel, o, d = stime[ref]
                site, since, state, pstart = d, rel, "free", rel
        if state == "free":
            add(phys, site, pstart, wb.H); add(usable, site, since, wb.H)
        elif state == "moving":
            V.append(f"trailer {tr} hooked but never dropped")

    # ---------------- 4. yard counts every quarter hour ----------------
    excess_h = 0.0
    for g in wb.fac.index:
        cap, allow, beta = wb.fac.at[g, "trailer_capacity"], wb.fac.at[g, "empty_allowance"], \
            wb.fac.at[g, "excess_penalty_cad_per_trailer_hour"]
        occ = phys[g] + load[g]
        bad = np.where(occ > cap + EPS)[0]
        if len(bad):
            V.append(f"{g}: yard holds {int(occ[bad[0]])} trailers at {bad[0] / 4} > capacity {cap}"
                     f" ({len(bad)} quarter hours over)")
        over = np.clip(phys[g] - allow, 0, None)
        if over.sum() > EPS:
            if not wb.excess_ok:
                V.append(f"{g}: {int(phys[g].max())} physical empties > allowance {allow}")
            else:
                excess_h += 0.25 * over.sum()
                cost["excess_penalty"] += 0.25 * beta * over.sum()
    if excess_h > 0:
        permitted.append(f"{excess_h:.2f} excess empty-trailer hours charged")

    # ---------------- 5. cost by component, against what the plan claims ----------------
    cost["total_cost"] = sum(cost[c] for c in ["bobtail", "empty_towing", "duty_time", "move_fees",
                                               "loaded_service", "late_penalty", "excess_penalty"])
    for c, val in cost.items():
        if c in claim.index and abs(float(claim[c]) - val) > 0.01:
            V.append(f"cost '{c}': plan claims {float(claim[c]):.2f}, checker computes {val:.2f}")
    return {"verdict": "ACCEPTED" if not V else "REJECTED", "violations": V, "permitted": permitted,
            "cost": dict(cost), "km": dict(km), "excess_hours": excess_h,
            "late_hours": sum(max(0.0, stime[j][0] - (24 * wb.shp.at[j, 'day'] + wb.shp.at[j, 'deadline_hour']))
                              for j in stime),
            "runtime_s": round(time.time() - t_start, 2)}


def main():
    if len(sys.argv) != 3:
        sys.exit("usage: python -m repositioning.checker DATA.xlsx PLAN.xlsx")
    res = check(sys.argv[1], sys.argv[2])
    print(res["verdict"], f"({res['runtime_s']} s)")
    for v in res["violations"][:20]:
        print("  VIOLATION:", v)
    for p in res["permitted"][:10]:
        print("  permitted:", p)
    print({k: round(float(v), 2) for k, v in res["cost"].items()})
    sys.exit(0 if res["verdict"] == "ACCEPTED" else 1)


if __name__ == "__main__":
    main()
