"""
A free-solver backend for the model: the slice of the gurobipy API that model.py uses,
solved with HiGHS (open source, MIT licence, `pip install highspy`).

Why this exists: the model has 377,133 variables, and Gurobi's pip licence stops at
2,000, so without an academic licence nobody could run the repository. Instead of
writing the model twice, model.py builds it once against either gurobipy or this
module. Both receive exactly the same rows and columns.

What is supported, and nothing more:
  Model.addVars(*index_sets, lb, ub, vtype, name)  -> dict of Var, keyed like gurobipy
  Model.addConstrs(generator, name)                -> rows from  expr <= / >= / == expr
  Model.setObjective(expr, MINIMIZE)
  quicksum(iterable)
  +, -, unary -, and multiplication by a number on variables and expressions
  after solving: Var.X, Model.Status / ObjVal / MIPGap / NumVars / NumBinVars /
  NumConstrs / SolCount

How it solves: first the LP relaxation, which is fast. If every binary already comes out
0 or 1 (on this model it does: Gurobi also closed it at the root node), that solution is
optimal for the integer model and we stop. Otherwise HiGHS runs its full MIP search.
"""
import itertools
import math
import time

import numpy as np

BINARY, CONTINUOUS = "B", "C"
MINIMIZE = 1
OPTIMAL, TIME_LIMIT, OTHER = 2, 9, 0      # same codes as gurobipy's GRB.OPTIMAL / TIME_LIMIT
INTEGRALITY_TOL = 1e-6                     # how close to 0 or 1 a relaxed binary must be


class Expr:
    """A linear expression: {variable index: coefficient} plus a constant."""
    __slots__ = ("terms", "const")
    __array_ufunc__ = None          # so numpy_float * Var hands over to Var.__rmul__

    def __init__(self, terms=None, const=0.0):
        self.terms = terms if terms is not None else {}
        self.const = const

    @staticmethod
    def of(o):
        if isinstance(o, Expr):
            return o
        if isinstance(o, (int, float, np.integer, np.floating)):
            return Expr(const=float(o))
        raise TypeError(f"cannot use {type(o).__name__} in a linear expression")

    def copy(self):
        return Expr(dict(self.terms), self.const)

    def add_in_place(self, other, sign=1.0):
        other = Expr.of(other)
        for i, c in other.terms.items():
            self.terms[i] = self.terms.get(i, 0.0) + sign * c
        self.const += sign * other.const
        return self

    def __add__(self, o):  return self.copy().add_in_place(o)
    def __radd__(self, o): return self.copy().add_in_place(o)
    def __sub__(self, o):  return self.copy().add_in_place(o, -1.0)
    def __rsub__(self, o): return (-self).add_in_place(o)
    def __iadd__(self, o): return self.copy().add_in_place(o)   # copy: a Var must stay a Var
    def __neg__(self):     return Expr({i: -c for i, c in self.terms.items()}, -self.const)

    def __mul__(self, k):
        if isinstance(k, Expr):
            raise TypeError("the model is linear: an expression cannot be multiplied by a variable")
        k = float(k)
        return Expr({i: k * c for i, c in self.terms.items()}, k * self.const)
    __rmul__ = __mul__

    def __le__(self, o): return Constr(self - o, "<=")
    def __ge__(self, o): return Constr(self - o, ">=")
    def __eq__(self, o): return Constr(self - o, "==")
    __hash__ = object.__hash__


class Var(Expr):
    """One decision variable. Behaves like the expression 1 * x."""
    __slots__ = ("idx", "model")

    def __init__(self, idx, model):
        super().__init__({idx: 1.0}, 0.0)
        self.idx, self.model = idx, model

    @property
    def X(self):
        return self.model._solution[self.idx]

    __hash__ = object.__hash__


class Constr:
    """expr (sense) 0, stored as lower <= terms <= upper."""
    __slots__ = ("expr", "sense")

    def __init__(self, expr, sense):
        self.expr, self.sense = expr, sense

    def bounds(self):
        rhs = -self.expr.const
        return {"<=": (-math.inf, rhs), ">=": (rhs, math.inf), "==": (rhs, rhs)}[self.sense]


def quicksum(items):
    total = Expr()
    for it in items:
        total.add_in_place(it)
    return total


class Model:
    def __init__(self, name=""):
        self.name = name
        self.lb, self.ub, self.integer = [], [], []
        self.rows = []                      # (terms dict, lower, upper)
        self.objective = Expr()
        self._solution = None
        self.Status, self.SolCount, self.ObjVal, self.MIPGap = OTHER, 0, math.nan, math.nan

    # ---- building -----------------------------------------------------------
    def addVars(self, *index_sets, lb=0.0, ub=math.inf, vtype=CONTINUOUS, name=""):
        if vtype == BINARY:
            lb, ub = 0.0, 1.0
        keys = list(index_sets[0]) if len(index_sets) == 1 else list(itertools.product(*index_sets))
        out = {}
        for k in keys:
            out[k] = Var(len(self.lb), self)
            self.lb.append(lb); self.ub.append(ub); self.integer.append(vtype == BINARY)
        return out

    def addConstrs(self, constrs, name=""):
        n = 0
        for c in constrs:
            lo, hi = c.bounds()
            terms = {i: v for i, v in c.expr.terms.items() if v != 0.0}
            self.rows.append((terms, lo, hi))
            n += 1
        return n

    def setObjective(self, expr, sense=MINIMIZE):
        if sense != MINIMIZE:
            raise ValueError("only minimisation is needed here")
        self.objective = Expr.of(expr)

    @property
    def NumVars(self):    return len(self.lb)
    @property
    def NumBinVars(self): return sum(self.integer)
    @property
    def NumConstrs(self): return len(self.rows)

    # ---- solving ------------------------------------------------------------
    def optimize(self, time_limit=3600, mip_gap=1e-4, verbose=True, lp_first=True):
        import highspy

        n = self.NumVars
        cost = np.zeros(n)
        for i, c in self.objective.terms.items():
            cost[i] = c
        lp = highspy.HighsLp()
        lp.num_col_, lp.num_row_ = n, len(self.rows)
        lp.offset_ = self.objective.const
        lp.col_cost_ = cost
        lp.col_lower_ = np.array(self.lb, dtype=float)
        lp.col_upper_ = np.array(self.ub, dtype=float)
        lp.row_lower_ = np.array([r[1] for r in self.rows], dtype=float)
        lp.row_upper_ = np.array([r[2] for r in self.rows], dtype=float)
        start, index, value = [0], [], []
        for terms, _, _ in self.rows:                       # row-wise sparse matrix
            index.extend(terms.keys()); value.extend(terms.values()); start.append(len(index))
        lp.a_matrix_.format_ = highspy.MatrixFormat.kRowwise
        lp.a_matrix_.num_col_, lp.a_matrix_.num_row_ = n, len(self.rows)
        lp.a_matrix_.start_ = np.array(start, dtype=np.int32)
        lp.a_matrix_.index_ = np.array(index, dtype=np.int32)
        lp.a_matrix_.value_ = np.array(value, dtype=float)
        is_int = np.array(self.integer, dtype=bool)
        t0 = time.time()

        # Step 1: solve the LP relaxation (binaries allowed anywhere in [0, 1]). This model is
        # built so that its relaxation is tight: if every binary still comes out 0 or 1, that
        # answer is optimal for the integer model too, and no branch-and-bound is needed.
        if lp_first and is_int.any():
            h, status, info = self._run(highspy, lp, time_limit, mip_gap, verbose)
            if status == highspy.HighsModelStatus.kOptimal:
                x = np.array(h.getSolution().col_value)
                worst = np.abs(x[is_int] - np.round(x[is_int])).max()
                if worst <= INTEGRALITY_TOL:
                    x[is_int] = np.round(x[is_int])
                    self._finish(h, OPTIMAL, x, info.objective_function_value, 0.0, t0,
                                 "Optimal (LP relaxation was already integral)")
                    return
            if verbose:
                print("LP relaxation is fractional: solving the integer model")

        # Step 2: the full mixed-integer solve
        lp.integrality_ = [highspy.HighsVarType.kInteger if b else highspy.HighsVarType.kContinuous
                           for b in self.integer]
        h, status, info = self._run(highspy, lp, time_limit - (time.time() - t0), mip_gap, verbose)
        code = {highspy.HighsModelStatus.kOptimal: OPTIMAL,
                highspy.HighsModelStatus.kTimeLimit: TIME_LIMIT}.get(status, OTHER)
        has_solution = info.primal_solution_status == 2          # 2 = feasible solution stored
        x = np.array(h.getSolution().col_value) if has_solution else None
        self._finish(h, code, x, info.objective_function_value if has_solution else math.nan,
                     info.mip_gap if is_int.any() else 0.0, t0, h.modelStatusToString(status))

    @staticmethod
    def _run(highspy, lp, time_limit, mip_gap, verbose):
        h = highspy.Highs()
        h.setOptionValue("output_flag", bool(verbose))
        h.setOptionValue("time_limit", float(max(time_limit, 1.0)))
        h.setOptionValue("mip_rel_gap", float(mip_gap))
        h.passModel(lp)
        h.run()
        return h, h.getModelStatus(), h.getInfo()

    def _finish(self, h, code, x, objective, gap, t0, text):
        self.Status, self.status_text = code, text
        self.SolCount = 0 if x is None else 1
        self._solution, self.ObjVal, self.MIPGap = x, objective, gap
        self.runtime = time.time() - t0
        self.version = f"HiGHS {h.version()}" if hasattr(h, "version") else "HiGHS"
