"""
MODULE 2 - TOUR BUILDER (owner: Henry)

Builds the candidate set R: every legal tractor day, with exact times and cost.
  1-move tour: depot -> f -> hook -> tow to g -> drop -> depot
  2-move tour:         depot -> f1 -> hook -> tow to g1 -> drop -> (bobtail to f2, or stay
                       at g1 when f2 = g1: a "chain") -> hook -> tow to g2 -> drop -> depot
                       (brief: the tractor may bobtail "from its previous drop" before it hooks)
Each tour becomes one yes/no variable z_r in the model, and its cost c_r is that
variable's coefficient in the objective.

Rules checked here, before Gurobi sees a tour: R10 (starts and ends at the home
depot), R11 shift + depot hours, R12 facility hours (waiting outside counts as duty),
R13 driving and duty limits, R14 one trailer at a time, hook/drop 0.25 h, lanes by
ordered pair, R15 depots tractor-only, R16 cost at this tractor's own rates.
"""
import pandas as pd

from .data import DROP, HOOK, lane, next_open, opening_hours


# How candidates are limited (the brief asks us to state this).
SETTINGS = {
    # simplified: every departure every 15 min, every pair, every 2-move tour
    "simplified": {"step": 0.25, "k_nearest_sources": None, "tractors_per_option": None,
                   "chains": True, "chain_next": None, "chain_step": 0.25},
    # main: hourly departures, 6 nearest sources per destination, 3 cheapest tractors per
    # identical tour; 2-move tours: the second drop is at one of the 2 nearest yards to the
    # first drop (nearest by lane distance in either direction, since lanes are not symmetric), the second pickup is one of the 6 nearest sources of that yard or the first
    # drop yard itself (chain); departures every 2 hours
    "main":       {"step": 1.00, "k_nearest_sources": 6, "tractors_per_option": 3,
                   "chains": True, "chain_next": 2, "chain_step": 2.0},
}


def facility_pairs(inst, k_nearest):
    """(source, destination) pairs to try. None = all ordered pairs;
    k = for each destination, its k nearest sources by lane distance."""
    F = inst["F"]
    if k_nearest is None:
        return [(f, g) for f in F for g in F if f != g]
    pairs = []
    for g in F:
        srcs = sorted((f for f in F if f != g), key=lambda f: (lane(inst, f, g)[0], f))
        pairs += [(f, g) for f in srcs[:k_nearest]]
    return pairs


def follow_tour(inst, row, day, depart, legs):
    """Follow one tractor day. legs = [(f, g)] or [(f1, g1), (f2, g2)] (f2 = g1 is a chain).
    Returns (moves, return_time, drive, bobtail_km, towing_km) or None if a rule breaks."""
    depot = row["home_depot_id"]
    _, d_close = opening_hours(inst, depot)
    latest_return = 24 * day + min(row["shift_end_hour"], d_close)       # R11
    pos, t, drive, bob, tow, moves = depot, depart, 0.0, 0.0, 0.0, []
    for f, g in legs:
        km, hr = lane(inst, pos, f)                 # bobtail to f (0 if already there)
        bob += km; drive += hr; t += hr
        hook = next_open(inst, f, t, HOOK)          # wait outside if closed     R12
        if hook is None:
            return None
        km, hr = lane(inst, f, g)                   # tow f -> g                 R14
        tow += km; drive += hr
        drop = next_open(inst, g, hook + HOOK + hr, DROP)                   # R12
        if drop is None:
            return None
        moves.append((f, g, hook, drop, drop + DROP))
        pos, t = g, drop + DROP
    km, hr = lane(inst, pos, depot)                 # bobtail home               R10, R15
    bob += km; drive += hr
    ret = t + hr
    if ret > latest_return + 1e-9:                  # R11
        return None
    if drive > row["max_drive_hours"] + 1e-9:       # R13
        return None
    if ret - depart > row["max_duty_hours"] + 1e-9: # R13 (waiting counts as duty)
        return None
    return moves, ret, drive, bob, tow


def price(row, depart, ret, bob, tow, n_moves):
    """R16: cost at this tractor's own rates."""
    c = {"cost_bobtail": bob * row["bobtail_cad_per_km"],
         "cost_towing": tow * row["towing_cad_per_km"],
         "cost_duty": (ret - depart) * row["duty_cad_per_hour"],
         "cost_fees": n_moves * row["move_fee_cad"]}
    c["cost"] = sum(c.values())
    return c


def build_tours(inst, settings):
    """Return (tours, moves): one row per candidate tour, one row per move inside it."""
    pairs = facility_pairs(inst, settings["k_nearest_sources"])
    F = inst["F"]                                    # chain: allowed second destinations from g1
    # "nearest" second yards: lanes are not symmetric, so take the n nearest by distance
    # from g1 AND the n nearest by distance to g1 (union)
    out_ = {g1: sorted((g for g in F if g != g1), key=lambda g: (lane(inst, g1, g)[0], g)) for g1 in F}
    in_ = {g1: sorted((g for g in F if g != g1), key=lambda g: (lane(inst, g, g1)[0], g)) for g1 in F}
    n2 = settings["chain_next"]
    next_dest = {g1: sorted(set(out_[g1][:n2]) | set(in_[g1][:n2])) if n2 is not None else out_[g1]
                 for g1 in F}
    # second move after a drop at g1: to g2 in next_dest[g1], picking up at g1 itself (chain)
    # or at any allowed source of g2 (bobtail from g1 to that source first)
    sources_of = {g: [] for g in F}
    for f, g in pairs:
        sources_of[g].append(f)
    second = {g1: sorted({(g1, g2) for g2 in next_dest[g1]}
                         | {(f2, g2) for g2 in next_dest[g1] for f2 in sources_of[g2]})
              for g1 in F}
    seqs2 = [((f, g), mv2) for f, g in pairs for mv2 in second[g]]
    # simplified: tours after the last demand day cannot help (no excess cost);
    # main: later days can still clear over-full yards
    last_day = inst["demand_days"] if not inst["is_main"] else inst["H"] // 24 - 1

    rows = []
    for k, row in inst["tractors"].iterrows():
        d_open, d_close = opening_hours(inst, row["home_depot_id"])
        dep = row["home_depot_id"]          # quick screen: 2-move tours whose driving alone is too long
        def drive2(s):
            (f1, g1), (f2, g2) = s
            return sum(lane(inst, a, b)[1] for a, b in [(dep, f1), (f1, g1), (g1, f2), (f2, g2), (g2, dep)])
        my_seqs2 = [list(s) for s in seqs2 if drive2(s) <= row["max_drive_hours"] + 1e-9]
        for day in range(last_day + 1):
            depart = 24 * day + max(row["shift_start_hour"], d_open)       # R11
            first = depart
            latest = 24 * day + min(row["shift_end_hour"], d_close)
            while depart < latest:
                chain_ok = settings["chains"] and abs(((depart - first) / settings["chain_step"]) % 1) < 1e-9
                for f, g in pairs:
                    r1 = follow_tour(inst, row, day, depart, [(f, g)])
                    if r1 is not None:
                        rows.append((k, row, day, depart, r1))
                if chain_ok:
                    for legs in my_seqs2:
                        r2 = follow_tour(inst, row, day, depart, legs)
                        if r2 is not None:
                            rows.append((k, row, day, depart, r2))
                depart += settings["step"]

    recs = []
    for k, row, day, depart, (mv, ret, drive, bob, tow) in rows:
        key = tuple(x for m in mv for x in (m[0], m[1], m[2], m[3]))
        recs.append({"tractor": k, "driver": row["driver_name"], "depot": row["home_depot_id"],
                     "day": day, "depart": depart, "return": ret, "drive_hours": drive,
                     "duty_hours": ret - depart, "bobtail_km": bob, "towing_km": tow,
                     "n_moves": len(mv), "_key": key, "_moves": mv,
                     **price(row, depart, ret, bob, tow, len(mv))})
    df = pd.DataFrame(recs)
    # same tractor, day and same hook/drop times = same tour; keep the cheaper (less waiting)
    df = df.sort_values("cost").drop_duplicates(["tractor", "day", "_key"])
    # main: for each depot, day and identical tour, keep the n cheapest tractors
    n = settings["tractors_per_option"]
    if n is not None:
        df = df.sort_values("cost").groupby(["depot", "day", "_key"], sort=False).head(n)
    df = df.sort_values(["day", "tractor", "depart", "_key"]).reset_index(drop=True)
    df.index = [f"R{i:06d}" for i in range(len(df))]
    df.index.name = "tour_id"

    mrows = []
    for r, mv in df["_moves"].items():
        for i, (f, g, hook, drop, drop_end) in enumerate(mv, start=1):
            mrows.append({"move_id": f"{r}-{i}", "tour_id": r, "seq": i, "from": f, "to": g,
                          "hook": hook, "drop_start": drop, "drop_end": drop_end})
    moves = pd.DataFrame(mrows).set_index("move_id")
    tours = df.drop(columns=["_key", "_moves"])
    return tours, moves


def readme_check(inst):
    """README example: T01 leaves D01 at 06:00 on Day 0, moves an empty F05 -> F01. Must cost CAD 1,030."""
    row = inst["tractors"].loc["T01"]
    mv, ret, drive, bob, tow = follow_tour(inst, row, 0, 6.0, [("F05", "F01")])
    c = price(row, 6.0, ret, bob, tow, 1)["cost"]
    assert abs(c - 1030) < 1e-6 and (mv[0][2], mv[0][4], ret) == (8.5, 12.25, 15.0), (mv, ret, c)
    return c
