"""A safe calculator for VESPER: arithmetic, math functions and SI prefixes, evaluated from a parsed
expression tree (never eval). Small local models are bad at arithmetic, so they call this instead.

    calculate("par(4.7k, 10k)")      -> 3.197k
    calculate("1/(2*pi*sqrt(10u*100n))")
    calculate("20*log10(3.3/0.001)")
"""

from __future__ import annotations

import ast
import math
import operator
import re

MAX_CHARS = 300
MAX_NODES = 200
MAX_EXPONENT = 10_000

SI = {"p": 1e-12, "n": 1e-9, "u": 1e-6, "µ": 1e-6, "m": 1e-3, "k": 1e3, "K": 1e3, "M": 1e6, "G": 1e9, "T": 1e12}
# A number with an SI prefix glued on: 4.7k, 100n, 2.2u. Not 5min, 3mm or 2e5.
_SI_NUM = re.compile(r"(?<![\w.])(\d+(?:\.\d+)?|\.\d+)([pnuµmkKMGT])(?![\w(])")


class CalcError(ValueError):
    pass


def _par(*xs: float) -> float:
    """Parallel combination (resistors, inductors): 1 / (1/a + 1/b + ...)."""
    if not xs:
        raise CalcError("par() needs at least one value")
    if any(x == 0 for x in xs):
        return 0.0
    return 1.0 / sum(1.0 / x for x in xs)


def _factorial(n: float) -> int:
    if n != int(n) or n < 0 or n > 170:
        raise CalcError("factorial takes a whole number from 0 to 170")
    return math.factorial(int(n))


def _log(x: float, base: float | None = None) -> float:
    return math.log(x) if base is None else math.log(x, base)


FUNCS = {
    "sqrt": math.sqrt, "cbrt": lambda x: math.copysign(abs(x) ** (1 / 3), x),
    "sin": math.sin, "cos": math.cos, "tan": math.tan, "asin": math.asin, "acos": math.acos, "atan": math.atan,
    "atan2": math.atan2, "sinh": math.sinh, "cosh": math.cosh, "tanh": math.tanh,
    "log": _log, "ln": math.log, "log10": math.log10, "log2": math.log2, "exp": math.exp,
    "abs": abs, "round": round, "floor": math.floor, "ceil": math.ceil, "hypot": math.hypot,
    "radians": math.radians, "degrees": math.degrees, "factorial": _factorial,
    "gcd": lambda a, b: math.gcd(int(a), int(b)), "lcm": lambda a, b: math.lcm(int(a), int(b)),
    "min": min, "max": max, "par": _par,
    "db": lambda ratio: 10 * math.log10(ratio),     # power ratio in dB
    "dbv": lambda ratio: 20 * math.log10(ratio),    # voltage/current ratio in dB
}
CONSTS = {"pi": math.pi, "e": math.e, "tau": math.tau, "inf": math.inf}

BINOPS = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod,
}


def _prepare(expr: str) -> str:
    s = expr.strip().rstrip("=").strip()
    s = s.replace("^", "**").replace("×", "*").replace("÷", "/").replace("−", "-").replace(",", " , ")
    s = _SI_NUM.sub(lambda m: f"({m.group(1)}*{SI[m.group(2)]!r})", s)
    return s


def _small(v: float) -> float:
    """Keep integers float-sized, so nested powers can't build numbers with millions of digits."""
    if isinstance(v, int) and v.bit_length() > 1000:
        try:
            return float(v)
        except OverflowError as e:
            raise CalcError("the result is too big") from e
    return v


def _pow(base: float, exp: float) -> float:
    if abs(exp) > MAX_EXPONENT:
        raise CalcError("that exponent is too big")
    if isinstance(base, int) and isinstance(exp, int) and base.bit_length() * max(exp, 0) > 1000:
        base = float(base)
    try:
        r = base**exp
    except OverflowError as e:
        raise CalcError("the result is too big") from e
    if isinstance(r, complex):
        raise CalcError("the result isn't a real number")
    return r


def _eval(node: ast.AST) -> float:
    if isinstance(node, ast.Expression):
        return _eval(node.body)
    if isinstance(node, ast.Constant) and type(node.value) in (int, float):
        return node.value
    if isinstance(node, ast.Name):
        if node.id in CONSTS:
            return CONSTS[node.id]
        raise CalcError(f"unknown name '{node.id}'")
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        v = _eval(node.operand)
        return v if isinstance(node.op, ast.UAdd) else -v
    if isinstance(node, ast.BinOp):
        left, right = _eval(node.left), _eval(node.right)
        if isinstance(node.op, ast.Pow):
            return _small(_pow(left, right))
        op = BINOPS.get(type(node.op))
        if op is None:
            raise CalcError("unsupported operator")
        try:
            return _small(op(left, right))
        except ZeroDivisionError as e:
            raise CalcError("division by zero") from e
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and not node.keywords:
        fn = FUNCS.get(node.func.id)
        if fn is None:
            raise CalcError(f"unknown function '{node.func.id}'")
        args = [_eval(a) for a in node.args]
        try:
            return _small(fn(*args))
        except (TypeError, ValueError, OverflowError) as e:
            if isinstance(e, CalcError):
                raise
            raise CalcError(f"{node.func.id}() can't take {', '.join(_fmt(a) for a in args) or 'no arguments'}") from e
    raise CalcError("that isn't a plain math expression")


def _fmt(x: float) -> str:
    if isinstance(x, int) or (isinstance(x, float) and x.is_integer() and abs(x) < 1e15):
        return str(int(x))
    return f"{x:.10g}"


def si(x: float) -> str:
    """Engineering notation with an SI prefix: 3197.27 -> 3.197k, 4.7e-06 -> 4.7µ."""
    if x == 0 or not math.isfinite(x):
        return _fmt(x)
    exp3 = int(math.floor(math.log10(abs(x)) / 3) * 3)
    exp3 = max(-12, min(12, exp3))
    prefix = {-12: "p", -9: "n", -6: "µ", -3: "m", 0: "", 3: "k", 6: "M", 9: "G", 12: "T"}[exp3]
    return f"{x / 10**exp3:.4g}{prefix}"


def calculate(expr: str) -> str:
    """Evaluate `expr` and return "expr = result" (with an SI form for very large or small results)."""
    if not expr or not expr.strip():
        raise CalcError("nothing to calculate")
    if len(expr) > MAX_CHARS:
        raise CalcError("that expression is too long")
    try:
        tree = ast.parse(_prepare(expr), mode="eval")
    except SyntaxError as e:
        raise CalcError("I couldn't parse that expression") from e
    if sum(1 for _ in ast.walk(tree)) > MAX_NODES:
        raise CalcError("that expression is too long")
    value = _eval(tree)
    if isinstance(value, float) and not math.isfinite(value):
        raise CalcError("the result isn't a finite number")
    out = f"{expr.strip().rstrip('=').strip()} = {_fmt(value)}"
    if isinstance(value, float) and value != 0 and (abs(value) < 0.01 or abs(value) >= 1000):
        out += f" ({si(value)})"
    return out
