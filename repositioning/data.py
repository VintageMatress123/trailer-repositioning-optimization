"""
MODULE 1 - DATA AND TIME (owner: Micah)

Reads the workbook, puts every time on one clock (absolute hours = 24 x day + hour),
and works out each shipment's timeline from its ready time:
loading start, loaded departure, destination service start, release.

Rules handled here: R3 (loading start), R4 (loaded trip, release, a late ready time
pushes the release later), R5 (finish before the horizon), and the opening-hours
logic used by R12.
"""
import math
import pandas as pd

HOOK = 0.25   # hours to hook a trailer   (parameters sheet: hook_hours)
DROP = 0.25   # hours to drop a trailer   (parameters sheet: drop_hours)


# ---------------------------------------------------------------------------
# 1. Read the workbook
# ---------------------------------------------------------------------------
def load_instance(path):
    """Read the 7 input sheets and return one dictionary with everything."""
    wb = pd.read_excel(path, sheet_name=None)
    par = wb["parameters"].set_index("parameter")["value"]
    inst = {
        "facilities": wb["facilities"].set_index("facility_id"),
        "depots": wb["depots"].set_index("depot_id"),
        "tractors": wb["tractors"].set_index("tractor_id"),
        "shipments": wb["shipments"].set_index("shipment_id"),
        "trailers": wb["trailer_state"].set_index("trailer_id"),
        "H": 24 * int(par["horizon_end_day"]),          # horizon end, absolute hours
        "demand_days": int(par["demand_days"]),
        "late_allowed": int(par.get("late_allowed", 0)) == 1,
        "excess_allowed": int(par.get("excess_allowed", 0)) == 1,
    }
    assert float(par["hook_hours"]) == HOOK and float(par["drop_hours"]) == DROP
    # lanes: (origin, destination) -> (km, hours). Direction matters.
    inst["lanes"] = {
        (r.origin_id, r.destination_id): (float(r.distance_km), float(r.drive_hours))
        for r in wb["lanes"].itertuples()
    }
    inst["F"] = list(inst["facilities"].index)
    inst["is_main"] = inst["excess_allowed"]           # main file: penalties allowed
    return inst


# ---------------------------------------------------------------------------
# 2. Time helpers
# ---------------------------------------------------------------------------
def abs_time(day, hour):
    """Absolute time = 24 x day + hour. Day 1 at 10:00 -> 34.0"""
    return 24 * day + hour


def lane(inst, a, b):
    """(km, hours) from a to b. Same place = 0 km, 0 hours."""
    if a == b:
        return 0.0, 0.0
    return inst["lanes"][(a, b)]


def opening_hours(inst, site):
    """Daily opening interval (open, close) of a facility or a depot."""
    row = inst["facilities"].loc[site] if site in inst["facilities"].index else inst["depots"].loc[site]
    return float(row["open_hour"]), float(row["close_hour"])


def next_open(inst, site, t, duration):
    """Earliest s >= t when `site` is open long enough for a task of `duration` hours
    (finishing exactly at closing is allowed; 0-24 means always open)."""
    o, c = opening_hours(inst, site)
    if o == 0 and c == 24:
        return t
    day = math.floor(t / 24)
    for d in range(day, day + 5):
        start = max(t, 24 * d + o)
        if start + duration <= 24 * d + c + 1e-9:
            return start
    return None


# ---------------------------------------------------------------------------
# 3. A shipment's timeline from a given ready time
# ---------------------------------------------------------------------------
def shipment_times(inst, j, ready):
    """Everything that follows once the empty for shipment j is ready at `ready`.
    Loading starts at the first open moment at/after max(deadline, ready) that fits
    loading + hook (R3). A late ready time moves every later step, including the
    release at the destination (R4)."""
    s = inst["shipments"].loc[j]
    deadline = abs_time(s["day"], s["deadline_hour"])
    load_start = next_open(inst, s["origin_id"], max(deadline, ready), s["loading_hours"] + HOOK)
    loaded_depart = load_start + s["loading_hours"] + HOOK
    arrive_dest = loaded_depart + lane(inst, s["origin_id"], s["destination_id"])[1]
    service_start = next_open(inst, s["destination_id"], arrive_dest, DROP + s["unloading_hours"])
    release = service_start + DROP + s["unloading_hours"]
    return {"ready": ready, "late_hours": max(0.0, ready - deadline),
            "load_start": load_start, "loaded_depart": loaded_depart,
            "arrive_dest": arrive_dest, "service_start": service_start, "release": release}


def shipment_table(inst):
    """One row per shipment with its on-time timeline (ready = deadline)."""
    rows = []
    for j, s in inst["shipments"].iterrows():
        deadline = abs_time(s["day"], s["deadline_hour"])
        t = shipment_times(inst, j, deadline)
        if t["release"] > inst["H"]:
            raise ValueError(f"{j} cannot finish before the horizon (R5)")
        rows.append({"shipment_id": j, "origin": s["origin_id"], "destination": s["destination_id"],
                     "deadline": deadline, **t,
                     "late_rate": float(s["late_penalty_cad_per_hour"]),
                     "loaded_km": lane(inst, s["origin_id"], s["destination_id"])[0],
                     "loaded_cost": float(s["loaded_service_cost_cad"])})
    return pd.DataFrame(rows).set_index("shipment_id")
