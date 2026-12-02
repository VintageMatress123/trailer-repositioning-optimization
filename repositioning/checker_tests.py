"""
CHECKER TESTS (owner: Sabina)

Shows the checker accepting valid plans and rejecting broken ones. Each broken plan
is a copy of a valid plan with one deliberate change.
Simplified file: valid plan -> ACCEPT; double-booked tractor, missed deadline, yard
over capacity -> REJECT.
Main file: valid plan with charged excess -> ACCEPT; a late drop charged correctly
-> ACCEPT; the same late drop with the release left unchanged, or with no penalty
-> REJECT; a yard over capacity even with the excess paid -> REJECT; a trailer
hooked where it is not -> REJECT.

Run: python -m repositioning.checker_tests data results
"""
import sys, os, shutil, copy
import pandas as pd

# The tests (not the checker) use the model's helpers to build realistic broken plans.
from .checker import check
from .data import load_instance, shipment_times
from .tours import follow_tour, price



def read(path):
    p = pd.read_excel(path, sheet_name=None)
    for k, df in p.items():                    # numbers as floats, so times can be shifted
        for c in df.columns:
            if pd.api.types.is_integer_dtype(df[c]):
                df[c] = df[c].astype(float)
    return {"tours": p["tours"].set_index("tour_id"), "moves": p["moves"].set_index("move_id"),
            "shipments": p["shipments"].set_index("shipment_id"),
            "summary": p["summary"].set_index(p["summary"].columns[0])["value"]}


def write(plan, path):
    with pd.ExcelWriter(path) as xw:
        plan["tours"].to_excel(xw, sheet_name="tours")
        plan["moves"].to_excel(xw, sheet_name="moves")
        plan["shipments"].to_excel(xw, sheet_name="shipments")
        plan["summary"].to_frame("value").to_excel(xw, sheet_name="summary")


def recharge(data, plan, path):
    """Write the plan, let the checker price it, and store those prices as the plan's claim,
    so a test plan is charged correctly and only the deliberate change can be rejected."""
    write(plan, path)
    res = check(data, path)
    for c, v in res["cost"].items():
        plan["summary"][c] = v
    write(plan, path)


def shift_tour(plan, r, hours):
    """Move tour r and all its moves `hours` later."""
    t = plan["tours"]
    for c in ["depart", "return"]:
        t.at[r, c] += hours
    m = plan["moves"]
    sel = m["tour_id"] == r
    for c in ["hook", "drop_start", "drop_end"]:
        m.loc[sel, c] += hours


def retime_shipment(inst, plan, j, ready):
    t = shipment_times(inst, j, ready)
    s = plan["shipments"]
    rate = inst["shipments"].at[j, "late_penalty_cad_per_hour"]
    s.at[j, "ready"] = ready
    s.at[j, "late_hours"] = t["late_hours"]
    s.at[j, "late_penalty"] = t["late_hours"] * rate
    for c in ["load_start", "loaded_depart", "service_start", "release"]:
        s.at[j, c] = t[c]


def delivering_move(s, m, j):
    """The move that brought shipment j's trailer, or None. Gurobi may label a shipment "own stock"
    even when its trailer was delivered by a move (same cost either way), so look it up by trailer."""
    if s.at[j, "covered_by"] != "own stock":
        return s.at[j, "covered_by"]
    c = m[(m["trailer"] == s.at[j, "trailer"]) & (m["drop_end"] <= s.at[j, "ready"] + 1e-9)]
    return c["drop_end"].idxmax() if len(c) else None


def run(name, expect, data, path, rows):
    res = check(data, path)
    ok = (res["verdict"] == "ACCEPTED") == (expect == "ACCEPT")
    reason = res["violations"][0] if res["violations"] else ("; ".join(res["permitted"][:2]) or "no violation")
    rows.append({"test": name, "expected": expect, "checker": res["verdict"], "pass": "yes" if ok else "NO",
                 "reason given by the checker": reason, "violations": len(res["violations"])})


def simplified_tests(data, valid, tmp):
    inst = load_instance(data)
    rows = []
    run("Valid plan from the model", "ACCEPT", data, valid, rows)

    # double-booked tractor: give one tour to another tractor of the same depot that already drives that day
    p = read(valid); t = p["tours"]
    pair = None
    for d, g in t.groupby("day"):
        for r1 in g.index:
            for r2 in g.index:
                if r1 != r2 and t.at[r1, "depot"] == t.at[r2, "depot"]:
                    pair = (r1, r2); break
            if pair: break
        if pair: break
    r1, r2 = pair
    k2 = t.at[r2, "tractor"]
    t.at[r1, "tractor"] = k2
    p["moves"].loc[p["moves"]["tour_id"] == r1, "tractor"] = k2
    recharge(data, p, f"{tmp}/t_double.xlsx")
    run(f"Tour {r1} given to {k2}, which already drives that day", "REJECT", data, f"{tmp}/t_double.xlsx", rows)

    # missed deadline: the move that delivers a shipment's empty runs one day later
    p = read(valid); s = p["shipments"]; t = p["tours"]; m = p["moves"]
    busy = set(zip(t["tractor"], t["day"]))
    def free_next_day(mv):
        r = m.at[mv, "tour_id"]
        return (t.at[r, "tractor"], t.at[r, "day"] + 1) not in busy
    # the move must drop less than 24 h before the deadline, so one day later really is too late
    j, mv = next((j, mv) for j in s.index for mv in [delivering_move(s, m, j)]
                 if mv is not None and free_next_day(mv) and m.at[mv, "drop_end"] + 24.0 > s.at[j, "deadline"])
    r = m.at[mv, "tour_id"]
    shift_tour(p, r, 24.0); p["tours"].at[r, "day"] += 1
    retime_shipment(inst, p, j, p["moves"].at[mv, "drop_end"])
    recharge(data, p, f"{tmp}/t_late.xlsx")
    run(f"Move delivering {j}'s empty runs one day later", "REJECT", data, f"{tmp}/t_late.xlsx", rows)

    # yard over capacity: test copy of the workbook with one yard's capacity below what the plan uses
    wb = pd.read_excel(data, sheet_name=None)
    res = check(data, valid)
    g = "F03"
    wb["facilities"].loc[wb["facilities"]["facility_id"] == g, "trailer_capacity"] = 3
    with pd.ExcelWriter(f"{tmp}/wb_cap3.xlsx") as xw:
        for k, v in wb.items():
            v.to_excel(xw, sheet_name=k, index=False)
    run(f"Valid plan, {g} capacity lowered to 3 in a test copy", "REJECT", f"{tmp}/wb_cap3.xlsx", valid, rows)
    return pd.DataFrame(rows)


def main_tests(data, valid, tmp):
    inst = load_instance(data)
    rows = []
    run("Valid plan from the model (excess charged)", "ACCEPT", data, valid, rows)

    # a late drop, charged correctly: shift a delivering tour later until it drops after the deadline
    p = read(valid); s = p["shipments"]; m = p["moves"]; t = p["tours"]
    found = None
    for need in (1.0, 0.25):                       # prefer a drop at least 1 h late
      if found:
        break
      for j in s.index:
          mv = delivering_move(s, m, j)
          if mv is None or (m["tour_id"] == m.at[mv, "tour_id"]).sum() > 1:
              continue
          r = m.at[mv, "tour_id"]; k = t.at[r, "tractor"]; row = inst["tractors"].loc[k]
          D = s.at[j, "deadline"]
          for extra in [x * 0.25 for x in range(1, 49)]:
              dep = t.at[r, "depart"] + extra
              res = follow_tour(inst, row, int(t.at[r, "day"]), dep, [(m.at[mv, "from"], m.at[mv, "to"])])
              if res is None:
                  break
              mvv, ret, drive, bob, tow = res
              if mvv[0][4] >= D + need:
                  found = (j, mv, r, dep, res, row); break
          if found:
              break
    j, mv, r, dep, (mvv, ret, drive, bob, tow), row = found
    t.at[r, "depart"], t.at[r, "return"], t.at[r, "duty_hours"] = dep, ret, ret - dep
    for c, v in price(row, dep, ret, bob, tow, 1).items():
        t.at[r, c] = v
    m.at[mv, "hook"], m.at[mv, "drop_start"], m.at[mv, "drop_end"] = mvv[0][2], mvv[0][3], mvv[0][4]
    good_late = copy.deepcopy(p)
    retime_shipment(inst, good_late, j, mvv[0][4])
    recharge(data, good_late, f"{tmp}/m_late_ok.xlsx")
    late_h = good_late["shipments"].at[j, "late_hours"]
    run(f"{j}'s empty dropped {late_h:.2f} h late, penalty and later release charged", "ACCEPT", data,
        f"{tmp}/m_late_ok.xlsx", rows)

    # same late drop, but the release (and loading) left at the on-time values
    bad = copy.deepcopy(good_late)
    for c in ["load_start", "loaded_depart", "service_start", "release"]:
        bad["shipments"].at[j, c] = read(valid)["shipments"].at[j, c]
    write(bad, f"{tmp}/m_late_norelease.xlsx")
    run(f"Same late drop, release left at its on-time value", "REJECT", data, f"{tmp}/m_late_norelease.xlsx", rows)

    # same late drop, no penalty charged
    bad = copy.deepcopy(good_late)
    bad["shipments"].at[j, "late_hours"] = 0.0; bad["shipments"].at[j, "late_penalty"] = 0.0
    bad["summary"]["late_penalty"] = 0.0
    bad["summary"]["total_cost"] -= good_late["shipments"].at[j, "late_penalty"]
    write(bad, f"{tmp}/m_late_nocharge.xlsx")
    run(f"Same late drop, no late penalty charged", "REJECT", data, f"{tmp}/m_late_nocharge.xlsx", rows)

    # over capacity, excess paid: unused tractors bring idle trailers into one yard on the same day
    p = read(valid); t = p["tours"]; m = p["moves"]
    used_tr = set(m["trailer"]) | set(p["shipments"]["trailer"])
    idle = [(tr, row["facility_id"]) for tr, row in inst["trailers"].iterrows() if tr not in used_tr]
    target, day = "F13", 1                                   # a 24-hour buffer yard
    busy = set(zip(t["tractor"], t["day"]))
    added = 0
    for tr, f in idle:
        if f == target:
            continue
        for k, row in inst["tractors"].iterrows():
            if (k, day) in busy:
                continue
            res = follow_tour(inst, row, day, 24 * day + row["shift_start_hour"], [(f, target)])
            if res is None:
                continue
            mvv, ret, drive, bob, tow = res
            rid = f"X{added:03d}"
            t.loc[rid] = {"tractor": k, "driver": row["driver_name"], "depot": row["home_depot_id"], "day": day,
                          "depart": 24 * day + row["shift_start_hour"], "return": ret, "drive_hours": drive,
                          "duty_hours": ret - 24 * day - row["shift_start_hour"], "bobtail_km": bob,
                          "towing_km": tow, "n_moves": 1,
                          **price(row, 24 * day + row["shift_start_hour"], ret, bob, tow, 1)}
            m.loc[f"{rid}-1"] = {"tour_id": rid, "seq": 1, "tractor": k, "trailer": tr, "from": f, "to": target,
                                 "hook": mvv[0][2], "drop_start": mvv[0][3], "drop_end": mvv[0][4],
                                 "covers_shipment": ""}
            busy.add((k, day)); added += 1
            break
        if added >= 16:
            break
    recharge(data, p, f"{tmp}/m_overcap.xlsx")
    run(f"{added} idle trailers sent to {target} on Day {day}, excess penalty paid", "REJECT", data,
        f"{tmp}/m_overcap.xlsx", rows)

    # trailer hooked where it is not
    p = read(valid); m = p["moves"]
    mv = m.index[0]
    other = next(tr for tr, row in inst["trailers"].iterrows()
                 if row["facility_id"] != m.at[mv, "from"] and tr not in set(m["trailer"]))
    m.at[mv, "trailer"] = other
    for j in p["shipments"].index:
        if delivering_move(p["shipments"], m, j) == mv:
            p["shipments"].at[j, "trailer"] = other
    write(p, f"{tmp}/m_wrongtrailer.xlsx")
    run(f"Move {mv} hooks {other}, which is at another yard", "REJECT", data, f"{tmp}/m_wrongtrailer.xlsx", rows)
    return pd.DataFrame(rows)


def main(data_dir="data", res_dir="results"):
    """Run every test whose valid plan exists in res_dir; save and print the results."""
    tmp = f"{res_dir}/checker_tests"
    os.makedirs(tmp, exist_ok=True)
    out = {}
    if os.path.exists(f"{res_dir}/plan_simplified.xlsx"):
        out["simplified"] = simplified_tests(f"{data_dir}/project2_simplified.xlsx",
                                             f"{res_dir}/plan_simplified.xlsx", tmp)
    if os.path.exists(f"{res_dir}/plan_main.xlsx"):
        out["main"] = main_tests(f"{data_dir}/project2_main.xlsx", f"{res_dir}/plan_main.xlsx", tmp)
    if not out:
        sys.exit(f"no plans in {res_dir}/: run the model first")
    with pd.ExcelWriter(f"{res_dir}/checker_tests.xlsx") as xw:
        for k, v in out.items():
            v.to_excel(xw, sheet_name=k, index=False)
            print(f"\n== {k}\n" + v.to_string(index=False))
    return out


if __name__ == "__main__":
    main(*sys.argv[1:3])
