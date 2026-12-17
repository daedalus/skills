#!/usr/bin/env python3
"""Extract a TLA+ model from a ``@tla.machine`` class and check it with TLC.

    python tools/tla_extract.py --list               # machines registered below
    python tools/tla_extract.py <machine>            # write <Class>.tla + <Class>.cfg
    python tools/tla_extract.py <machine> --check    # write, then run TLC on every invariant
    python tools/tla_extract.py pkg.module:Class --check

Pipeline:

    @tla.machine spec ──┐
    (state, model,      │
     ignore, assume)    ▼
    class source ─ast─> Compiler (CPS) ─> Emitter ─> <Class>.tla + <Class>.cfg ─> TLC
                         │                  │
                         │ entries,         │ Init (__init__ + SETUP), Call_<m>,
                         │ inlined self     │ Done, invariants, liveness
                         │ calls            │
                         ▼                  ▼

Compiler: each statement receives its continuations (fall through, return,
raise, break, continue) and emits a TLA+ expression. A call with several
outcomes becomes a Syscalls.tla operator applied to LAMBDA continuations; a
continuation reached from more than one place is emitted once as a LET.

    calls      self methods and same-module functions inline (<= 3 nested);
               @tla.opaque ones return a choice; model= calls map to
               Syscalls.tla operators; ignore= drops a call; anything else is
               ExtractError(file:line)
    loops      while: unrolled 3x (a condition over unmodeled values only ->
               expired, `while True` -> deeper paths pruned, else LoopBound);
               for: only with no modeled effect (skipped)
    values     int and short str constants are TLA strings; unmodeled -> havoc:
               conditions over it take both branches ([havoc])

Liveness: a module's LIVENESS (name -> (p, q), p ~> q) is checked under Spec
with weak fairness of each FAIR entry, taken without the call budget.

Invariants: NoHang, NoUncaught, RecursionBound, LoopBound, TypeOK, plus each
class's own (skipped while hung).

This file is a scaffold: keep the pipeline and fill in the project-specific
parts:
  - MACHINES: name -> "module:Class" for every @tla.machine class
  - formal/tla/Syscalls.tla: one operator per call mapped in model=
  - src/<package_name>/core/tla.py: the marker module (see SKILL.md)
All formal-verification artifacts live under formal/; generated models go to
formal/tla/_out/<machine>/ (gitignored).

Exit codes: 0 verified, 1 invariant/property violated, 2 no verdict
(extraction error, TLC error, or tla2tools.jar/java missing).
"""

import argparse
import ast
import builtins
import importlib
import inspect
import os
import re
import shutil
import subprocess
import sys
import textwrap
from collections.abc import Callable
from dataclasses import dataclass
from dataclasses import replace as _replace
from enum import Enum
from pathlib import Path
from typing import Any

# Runnable from a checkout without `pip install -e`: src/ for the package, root for
# module:Class, tools/ for this file's siblings.
_ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(_ROOT / "src"), str(_ROOT), str(Path(__file__).resolve().parent)]


def _markers() -> object:
    """Import the project's marker module: ``<package>.core.tla``, else ``<package>.tla``."""
    src = _ROOT / "src"
    if not src.is_dir():
        raise SystemExit(
            f"[!] no src/ package under {_ROOT}: create src/<package_name>/core/tla.py"
        )
    packages = sorted(p for p in src.iterdir() if (p / "__init__.py").is_file())
    for pkg in packages:
        for name in (f"{pkg.name}.core.tla", f"{pkg.name}.tla"):
            try:
                return importlib.import_module(name)
            except ModuleNotFoundError as e:
                if not (e.name or "").startswith(pkg.name):
                    raise
    raise SystemExit(
        f"[!] no marker module under {src}: create src/<package_name>/core/tla.py"
    )


tla: Any = _markers()

# ── project registry ──────────────────────────────────────────────
# Fill in one entry per modeled class. `--list` prints it; a dotted module:Class
# can also be passed directly on the command line.
MACHINES: dict[str, str] = {
    # "counter": "demo.runner:Counter",
}

# ── limits and shared tables ────────────────────────────────────

MAX_INLINE = 3  # nested activations of one method before "Overflow"
_RECURSION_LIMIT = 20_000  # the CPS compiler recurses once per statement
_TLC_TIMEOUT = 600  # seconds
_LOOP_UNROLL = 3  # while-loop iterations explored before the bound
_UNCATCHABLE = ('"Hang"', '"Overflow"', '"LoopBound"')
_INT_CMP = {
    ast.Eq: "=",
    ast.NotEq: "#",
    ast.Lt: "<",
    ast.LtE: "<=",
    ast.Gt: ">",
    ast.GtE: ">=",
}
_SHORT_STR = re.compile(r"[\w .:/+-]{0,40}")  # string constants kept as TLA strings
_NONE_HANDLE = "0"  # a HANDLE field's value for None
_NONE_STR = '"None"'

# Exception classes the model can raise, child -> parent.
_PARENT: dict[str, str | None] = {
    "BrokenPipeError": "OSError",
    "ChildProcessError": "OSError",
    "ConnectionError": "OSError",
    "FileNotFoundError": "OSError",
    "ProcessLookupError": "OSError",
    "TimeoutError": "OSError",
    "TypeError": "Exception",
    "IndexError": "Exception",
    "KeyError": "Exception",
    "RuntimeError": "Exception",
    "ValueError": "Exception",
    "AttributeError": "Exception",
    "OSError": "Exception",
    "Exception": "BaseException",
    "BaseException": None,
}


class ExtractError(Exception):
    """Source falls outside the supported subset."""


class ViolationError(ExtractError):
    """A Python-built model's explorer found a violated invariant (exit 1, not 2)."""


class VKind(Enum):
    """Abstract value kind at compile time."""

    BOOL = "bool"
    HANDLE = "handle"  # int id, 0 = None
    STR = "str"  # TLA string
    NONE = "none"  # the None literal, coerced on use
    HAVOC = "havoc"  # not modeled
    INT = "int"  # bounded counter value: TLA integer text


# A model= entry's declared result: marker Kind -> compile-time VKind.
_RESULT_KIND = {
    tla.Kind.BOOL: VKind.BOOL,
    tla.Kind.INT: VKind.INT,
    tla.Kind.STR: VKind.STR,
    tla.Kind.HANDLE: VKind.HANDLE,
}


@dataclass(frozen=True)
class Val:
    """A compiled value: TLA text (None when unmodeled) plus kind."""

    tla: str | None
    kind: VKind
    isnone: str | None = None  # HAVOC: TLA predicate "the value is None", when known


HAVOC = Val(None, VKind.HAVOC)
NONE_VAL = Val(None, VKind.NONE)

Env = dict[str, Val]
NextK = Callable[[str, Env], str]
RetK = Callable[[str, Val, Env], str]  # world, value, locals at the return
ExcK = Callable[[str, str, Env], str]
ValK = Callable[[str, Val], str]
RaiseK = Callable[[str, str], str]
WorldK = Callable[[str], str]


@dataclass
class Cont:
    """Where control goes after a statement."""

    nxt: NextK
    ret: RetK
    exc: ExcK
    brk: NextK | None = None  # `break` target inside a while loop
    cnt: NextK | None = None  # `continue` target


class CallKind(Enum):
    """How a call site is compiled."""

    IGNORE = "ignore"
    INLINE = "inline"
    FUNC = "func"  # module-level function of the machine's module: inlined
    OPAQUE = "opaque"
    MODEL = "model"
    PURE = "pure"


@dataclass
class Model:
    """Generated TLA+ module and TLC config."""

    name: str
    tla: str
    invariants: list[str]
    havoc: list[str] = None  # type: ignore[assignment]
    properties: list[str] = None  # type: ignore[assignment]  # temporal: checked under Spec

    def __post_init__(self) -> None:
        self.havoc = self.havoc or []
        self.properties = self.properties or []

    def cfg(self, bounds: "Bounds") -> str:
        """TLC config checking every invariant (and temporal property) in one run."""
        head = "SPECIFICATION Spec\n" if self.properties else "INIT Init\nNEXT Next\n"
        props = f"PROPERTY {' '.join(self.properties)}\n" if self.properties else ""
        strings = "{" + ", ".join(_quote(s) for s in bounds.str_values) + "}"
        return (
            head + f"CONSTANTS MaxCalls = {bounds.max_calls}\n"
            f"          IntMax = {bounds.max_int}\n"
            f"          MaxHandles = {bounds.max_handles}\n"
            f"          StrValues = {strings}\n"
            f"INVARIANT {' '.join(self.invariants)}\n" + props
        )


@dataclass(frozen=True)
class Bounds:
    """State-space bounds."""

    max_calls: int = 4
    max_int: int = 3  # IntMax: upper bound of every INT field
    max_handles: int = 3  # MaxHandles: ids of every HANDLE field
    str_values: tuple[str, ...] = (
        "",
        "None",
        "ok",
        "err",
    )  # domain of a havoc STR store


@dataclass
class CheckResult:
    """TLC outcome over every invariant."""

    completed: bool
    violations: dict[str, str]
    states: int


def _quote(text: str) -> str:
    """TLA+ string literal."""
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _tla_set(items) -> str:
    return "{" + ", ".join(_quote(i) for i in sorted(items)) + "}"


def _handlers_match(names: list[str]) -> set[str]:
    """Known exception classes an ``except names`` clause catches."""
    out = set()
    for exc in _PARENT:
        cur: str | None = exc
        while cur is not None:
            if cur in names:
                out.add(exc)
                break
            cur = _PARENT.get(cur)
    return out


class _Join:
    """A continuation reached from several places, emitted once as a LET operator.

    Call sites go through ``stub``; ``wrap`` then compiles the body with the
    kinds merged over every call site and prefixes the LET.
    """

    def __init__(
        self,
        comp: "Compiler",
        body: Callable[..., str],
        extra: tuple[str, ...] = (),
        names: list[str] | None = None,
    ):
        self._comp = comp
        self._body = body
        self._extra = extra  # extra params besides world and locals, e.g. ("v",)
        self._names = sorted(comp.frame_names()) if names is None else names
        self._calls: list[tuple[Env, tuple[Val, ...]]] = []
        self.name = comp.fresh("K")

    def stub(self, w: str, env: Env, *extra: Val) -> str:
        """A call site. Arguments are placeholders until wrap() knows every site's kind."""
        call = len(self._calls)
        self._calls.append((env, extra))
        n = len(self._names) + len(extra)
        return (
            f"{self.name}({', '.join([w, *(self._hole(call, i) for i in range(n))])})"
        )

    def _hole(self, call: int, i: int) -> str:
        return f"\x00{self.name}:{call}:{i}\x00"

    # None at a call site is coerced to the merged kind's None.
    _NONE_AS = {VKind.STR: _NONE_STR, VKind.BOOL: "FALSE", VKind.INT: "0"}

    def _arg(self, v: Val, kind: VKind) -> str:
        if (
            kind is VKind.INT
            and v.kind is VKind.STR
            and v.tla
            and re.fullmatch(r'"-?\d+"', v.tla)
        ):
            return v.tla.strip('"')  # an int constant joined with an INT value
        if kind in (VKind.HAVOC, VKind.NONE) or v.tla is None:
            return (
                self._NONE_AS.get(kind, _NONE_HANDLE)
                if v.kind is VKind.NONE
                else _NONE_HANDLE
            )
        return v.tla

    def _merge(self, vals: list[Val]) -> VKind:
        kinds = {v.kind for v in vals if v.kind is not VKind.NONE}
        if not kinds:
            return VKind.NONE
        if len(kinds) == 1:
            return kinds.pop()
        if kinds <= {VKind.INT, VKind.STR}:
            # An integer constant ("3") joined with an INT value is still an integer.
            strings = [v.tla for v in vals if v.kind is VKind.STR]
            if all(s and re.fullmatch(r'"-?\d+"', s) for s in strings):
                return VKind.INT
        return VKind.HAVOC

    def _param(self, vals: list[Val], base: str) -> tuple[str, Val]:
        kind = self._merge(vals)
        p = self._comp.fresh(base)
        modeled = kind not in (VKind.HAVOC, VKind.NONE)
        isnone = None
        # A BOOL joined with an explicit None reads FALSE as a value: the twin keeps `is None`.
        if kind in (VKind.HAVOC, VKind.BOOL) and self._none_preds(vals) is not None:
            isnone = p + "_none"  # extra BOOL parameter, see wrap()
        return p, Val(p if modeled else None, kind, isnone=isnone)

    @staticmethod
    def _none_preds(vals: list[Val]) -> list[str] | None:
        """Per-site "is None" predicates, if every site knows; else None."""
        preds = [Compiler._is_none(v) for v in vals]
        if any(p is None for p in preds) or all(p == "FALSE" for p in preds):
            return None
        return preds

    def wrap(self, text: str) -> str:
        if not self._calls:
            return text
        wp = self._comp.fresh("w")
        params, env, extras, columns = [wp], {}, [], []
        # A name unbound at a site is never read on that path: it joins like None.
        named = [
            ([c[0].get(n, NONE_VAL) for c in self._calls], "l_" + n.lstrip("_"))
            for n in self._names
        ]
        extra = [([c[1][i] for c in self._calls], b) for i, b in enumerate(self._extra)]
        for j, (vals, base) in enumerate(named + extra):
            p, v = self._param(vals, base)
            params.append(p)
            if v.isnone:
                params.append(v.isnone)  # BOOL twin: this HAVOC value is None
            if j < len(named):
                env[self._names[j]] = v
            else:
                extras.append(v)
            columns.append((vals, v))
        for i, (vals, merged) in enumerate(columns):
            preds = self._none_preds(vals) if merged.isnone else None
            for call, v in enumerate(vals):
                arg = self._arg(v, merged.kind)
                if preds is not None:
                    arg = f"{arg}, {preds[call]}"
                text = text.replace(self._hole(call, i), arg)
        body = self._body(wp, env, *extras)
        return f"LET {self.name}({', '.join(params)}) ==\n{body}\nIN {text}"


class Compiler:
    """CPS compiler from a ``@tla.machine`` class to one TLA+ module."""

    def __init__(self, cls: type):
        spec = getattr(cls, tla.MACHINE_ATTR, None)
        if spec is None:
            raise ExtractError(f"{cls.__qualname__}: not decorated with @tla.machine")
        self.cls = cls
        self.spec = spec
        self.file = inspect.getsourcefile(cls) or "?"
        lines, self._line0 = inspect.getsourcelines(cls)
        tree = ast.parse(textwrap.dedent("".join(lines)))
        self._methods = {
            n.name: n for n in tree.body[0].body if isinstance(n, ast.FunctionDef)
        }
        self._globals = vars(sys.modules[cls.__module__])
        self._funcs: dict[str, ast.FunctionDef | None] = {}
        self._fields = {f: f.lstrip("_") for f in spec.state}
        self._counter = 0
        self._frames: list[set[str]] = []
        self._stack: list[str] = []
        self.havoc: list[str] = []
        self._pending_wraps: list[_Join] = []
        self._stmt = {
            ast.Expr: self._s_expr,
            ast.Assign: self._s_assign,
            ast.AnnAssign: self._s_annassign,
            ast.AugAssign: self._s_augassign,
            ast.If: self._s_if,
            ast.Return: self._s_return,
            ast.Pass: lambda n, w, env, k: k.nxt(w, env),
            ast.Raise: self._s_raise,
            ast.Try: self._s_try,
            ast.With: self._s_with,
            ast.For: self._s_for,
            ast.While: self._s_while,
            ast.Break: self._s_break,
            ast.Continue: self._s_continue,
            ast.FunctionDef: self._s_funcdef,
            ast.Assert: lambda n, w, env, k: k.nxt(w, env),  # stripped under -O
            ast.Delete: self._s_delete,
        }

    # ── helpers ────────────────────────────────────────────────────

    def fresh(self, base: str) -> str:
        self._counter += 1
        return f"{base}{self._counter}"

    def frame_names(self) -> set[str]:
        return self._frames[-1] if self._frames else set()

    def where(self, node: ast.AST) -> str:
        return f"{os.path.basename(self.file)}:{self._line0 + node.lineno - 1}"

    def fail(self, node: ast.AST, msg: str) -> ExtractError:
        return ExtractError(f"{self.where(node)}: {msg}: {ast.unparse(node)[:80]}")

    def _note_havoc(self, node: ast.AST) -> None:
        entry = f"{self.where(node)}: {ast.unparse(node)[:80]}"
        if entry not in self.havoc:
            self.havoc.append(entry)

    @staticmethod
    def _locals_of(fn: ast.FunctionDef) -> set[str]:
        names = {a.arg for a in fn.args.args[1:]} | {a.arg for a in fn.args.kwonlyargs}
        for node in ast.walk(fn):
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                names.add(node.id)
            if isinstance(node, ast.ExceptHandler) and node.name:
                names.add(node.name)
            if isinstance(node, ast.Raise) and node.exc is None:
                names.add("__exc__")
        return names

    def _let(self, expr: str, then: WorldK) -> str:
        w2 = self.fresh("w")
        return f"LET {w2} == {expr} IN\n{then(w2)}"

    # ── statements ─────────────────────────────────────────────────

    def stmts(self, body: list[ast.stmt], w: str, env: Env, k: Cont) -> str:
        if not body:
            return k.nxt(w, env)
        head, rest = body[0], body[1:]
        if not rest:
            return self.stmt(head, w, env, k)
        k2 = _replace(k, nxt=lambda w2, e2: self.stmts(rest, w2, e2, k))
        return self.stmt(head, w, env, k2)

    def stmt(self, node: ast.stmt, w: str, env: Env, k: Cont) -> str:
        handler = self._stmt.get(type(node))
        if handler is None:
            raise self.fail(node, f"unsupported statement {type(node).__name__}")
        return handler(node, w, env, k)

    def _s_expr(self, node: ast.Expr, w: str, env: Env, k: Cont) -> str:
        if isinstance(node.value, ast.Constant):
            return k.nxt(w, env)  # docstring
        return self.expr(
            node.value, w, env, lambda w2, _v: k.nxt(w2, env), self._raise_to(k, env)
        )

    def _raise_to(self, k: Cont, env: Env) -> RaiseK:
        return lambda w2, e: k.exc(w2, e, env)

    def _s_assign(self, node: ast.Assign, w: str, env: Env, k: Cont) -> str:
        if len(node.targets) != 1:
            raise self.fail(node, "chained assignment")
        return self._assign(node.targets[0], node.value, w, env, k)

    def _s_annassign(self, node: ast.AnnAssign, w: str, env: Env, k: Cont) -> str:
        if node.value is None:
            return k.nxt(w, env)
        return self._assign(node.target, node.value, w, env, k)

    def _s_augassign(self, node: ast.AugAssign, w: str, env: Env, k: Cont) -> str:
        fld = self._modeled_field(node.target)
        if fld is not None and self.spec.state[fld] is tla.Kind.INT:
            if not isinstance(node.op, ast.Add | ast.Sub):
                raise self.fail(node, "only += and -= on an int field")
            sym = "+" if isinstance(node.op, ast.Add) else "-"

            def apply(w2: str, v: Val) -> str:
                n = self._as_int(v)
                if n is None:
                    raise self.fail(
                        node,
                        "augmented assignment of an unmodeled value to an int field",
                    )
                cur = self._field_val(fld, w2)
                new = Val(f"({cur.tla} {sym} {n})", VKind.INT)
                return self._store(node, fld, new, w2, lambda w3: k.nxt(w3, env))

            return self.expr(node.value, w, env, apply, self._raise_to(k, env))
        if self._modeled_field(node.target):
            raise self.fail(node, "augmented assignment to a modeled field")
        self._assert_pure(node.value, env)
        if isinstance(node.target, ast.Name):
            env = {**env, node.target.id: HAVOC}
        return k.nxt(w, env)

    def _modeled_field(self, node: ast.AST) -> str | None:
        is_self = (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "self"
        )
        if is_self and node.attr in self._fields:
            return node.attr
        return None

    def _assign(
        self, target: ast.expr, value: ast.expr, w: str, env: Env, k: Cont
    ) -> str:
        def bind(w2: str, v: Val) -> str:
            return self._bind(target, v, w2, env, k)

        return self.expr(value, w, env, bind, self._raise_to(k, env))

    def _bind(self, target: ast.expr, v: Val, w: str, env: Env, k: Cont) -> str:
        if isinstance(target, ast.Name):
            return k.nxt(w, {**env, target.id: v})
        fld = self._modeled_field(target)
        if fld is not None:
            return self._store(target, fld, v, w, lambda w2: k.nxt(w2, env))
        if isinstance(target, ast.Attribute | ast.Subscript):
            return self._bind_into(target, w, env, k)
        if isinstance(target, ast.Tuple):
            return self._bind_tuple(target, v, w, env, k)
        raise self.fail(target, "unsupported assignment target")

    def _bind_tuple(self, target: ast.Tuple, v: Val, w: str, env: Env, k: Cont) -> str:
        if not any(self._modeled_field(e) for e in target.elts):
            # Unpacking an unmodeled value: locals go havoc, unmodeled fields are dropped.
            names = {e.id: HAVOC for e in target.elts if isinstance(e, ast.Name)}
            return k.nxt(w, {**env, **names})
        raise self.fail(target, "unsupported assignment target")

    def _bind_into(
        self, target: ast.Attribute | ast.Subscript, w: str, env: Env, k: Cont
    ) -> str:
        """``obj.x = v`` / ``obj[i] = v``: no modeled state changes."""
        if any(self._modeled_field(n) for n in ast.walk(target)):
            raise self.fail(target, "indirect store into a modeled field")
        return k.nxt(w, env)

    def _store(self, node: ast.AST, fld: str, v: Val, w: str, then: WorldK) -> str:
        kind = self.spec.state[fld]
        name = self._fields[fld]
        if kind is tla.Kind.BOOL and v.kind is VKind.BOOL:
            return self._let(f"[{w} EXCEPT !.s.{name} = {v.tla}]", then)
        if kind is tla.Kind.INT:
            n = self._as_int(v)
            if n is not None:
                return self._let(f"[{w} EXCEPT !.s.{name} = {n}]", then)
            if v.kind is VKind.HAVOC:
                self._note_havoc(node)
                i = self.fresh("n")
                return f"\\E {i} \\in 0..IntMax :\n" + self._let(
                    f"[{w} EXCEPT !.s.{name} = {i}]", then
                )
            raise self.fail(node, f"cannot store {v.kind.value} into int field")
        # A str (e.g. a tuple literal) carries no truth the field means: unknown.
        if kind is tla.Kind.BOOL and v.kind in (VKind.HAVOC, VKind.STR):
            self._note_havoc(node)
            b = self.fresh("b")
            return f"\\E {b} \\in BOOLEAN :\n" + self._let(
                f"[{w} EXCEPT !.s.{name} = {b}]", then
            )
        if kind is tla.Kind.STR:
            if v.kind is VKind.STR:
                return self._let(f"[{w} EXCEPT !.s.{name} = {v.tla}]", then)
            if v.kind is VKind.HAVOC:
                self._note_havoc(node)
                s = self.fresh("s")
                return f"\\E {s} \\in StrValues :\n" + self._let(
                    f"[{w} EXCEPT !.s.{name} = {s}]", then
                )
            raise self.fail(node, f"cannot store {v.kind.value} into str field")
        if kind is tla.Kind.HANDLE and (v.kind is VKind.NONE or v.tla == '"-1"'):
            return self._let(f"[{w} EXCEPT !.s.{name} = {_NONE_HANDLE}]", then)
        if kind is tla.Kind.HANDLE and v.kind is VKind.HANDLE:
            return self._let(f"[{w} EXCEPT !.s.{name} = {v.tla}]", then)
        if kind is tla.Kind.HANDLE and v.kind is VKind.HAVOC:
            self._note_havoc(node)
            h = self.fresh("h")
            return f"\\E {h} \\in 0..MaxHandles :\n" + self._let(
                f"[{w} EXCEPT !.s.{name} = {h}]", then
            )
        raise self.fail(node, f"cannot store {v.kind.value} into {kind.value} field")

    def _s_return(self, node: ast.Return, w: str, env: Env, k: Cont) -> str:
        value = node.value
        if value is None:
            return k.ret(w, NONE_VAL, env)
        if isinstance(value, ast.Tuple):
            for extra in value.elts[1:]:
                self._assert_pure(extra, env)
            value = value.elts[0]

            # The first element stands in for the tuple, which is never None.
            def ret(w2: str, v: Val) -> str:
                return k.ret(
                    w2, _replace(v, isnone="FALSE") if v.kind is VKind.HAVOC else v, env
                )

            return self.expr(value, w, env, ret, self._raise_to(k, env))
        return self.expr(
            value, w, env, lambda w2, v: k.ret(w2, v, env), self._raise_to(k, env)
        )

    def _s_raise(self, node: ast.Raise, w: str, env: Env, k: Cont) -> str:
        exc = node.exc
        if exc is None:
            cur = env.get("__exc__")
            if cur is None or cur.tla is None:
                raise self.fail(node, "bare raise outside an except handler")
            return k.exc(w, cur.tla, env)
        name = exc.func if isinstance(exc, ast.Call) else exc
        text = ast.unparse(name).rsplit(".", 1)[-1] if name is not None else ""
        if text not in _PARENT:
            raise self.fail(node, "raise of an exception class the model does not know")
        return k.exc(w, _quote(text), env)

    def _s_if(self, node: ast.If, w: str, env: Env, k: Cont) -> str:
        join = _Join(self, k.nxt)
        inner = _replace(k, nxt=join.stub)
        then = _Join(self, lambda w2, e2: self.stmts(node.body, w2, e2, inner))
        other = _Join(self, lambda w2, e2: self.stmts(node.orelse, w2, e2, inner))
        text = self.cond(
            node.test,
            w,
            env,
            lambda w2: then.stub(w2, env),
            lambda w2: other.stub(w2, env),
            k,
        )
        return join.wrap(then.wrap(other.wrap(text)))

    def _s_with(self, node: ast.With, w: str, env: Env, k: Cont) -> str:
        if len(node.items) != 1:
            raise self.fail(node, "only single-item `with` is supported")
        item = node.items[0].context_expr
        text = ast.unparse(item)
        if any(text.startswith(p) for p in self.spec.ignore):
            return self._with_body(node, w, env, k)
        func = ast.unparse(item.func) if isinstance(item, ast.Call) else ""
        if (
            func not in ("contextlib.suppress", "suppress")
            or node.items[0].optional_vars
        ):
            raise self.fail(
                node, "`with` supports contextlib.suppress and ignore= contexts"
            )
        caught = _handlers_match([ast.unparse(a).rsplit(".", 1)[-1] for a in item.args])
        join = _Join(self, k.nxt)

        def on_exc(w2: str, e: str, e2: Env) -> str:
            return (
                f"IF {e} \\in {_tla_set(caught)} THEN {join.stub(w2, e2)} "
                f"ELSE {k.exc(w2, e, e2)}"
            )

        body = self._with_pending(
            lambda: self.stmts(
                node.body,
                w,
                env,
                _replace(k, nxt=join.stub, exc=self._share_exc(on_exc)),
            )
        )
        return join.wrap(body)

    def _with_body(self, node: ast.With, w: str, env: Env, k: Cont) -> str:
        var = node.items[0].optional_vars
        if var is not None and not isinstance(var, ast.Name):
            raise self.fail(node, "unsupported `with ... as` target")
        if var is not None:
            env = {**env, var.id: HAVOC}
        return self.stmts(node.body, w, env, k)

    def _s_for(self, node: ast.For, w: str, env: Env, k: Cont) -> str:
        """A loop with no modeled effect is skipped; anything else is rejected.

        Sound for the state the model tracks: the body may only call pure or
        ignored functions and never writes a modeled field or returns.
        """
        if node.orelse:
            raise self.fail(node, "for/else is unsupported")
        bound = {
            n.id
            for n in ast.walk(node)
            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)
        }
        loop_env = {**env, **dict.fromkeys(bound, HAVOC)}
        for sub in ast.walk(node):
            self._check_inert(node, sub, loop_env)
        return k.nxt(w, loop_env)

    def _s_while(self, node: ast.While, w: str, env: Env, k: Cont) -> str:
        """Unroll _LOOP_UNROLL iterations. Past the bound, a condition over unmodeled
        values only is taken as expired; a modeled one that still holds raises the
        uncatchable "LoopBound"."""
        if node.orelse:
            raise self.fail(node, "while/else is unsupported")
        timed = self._is_havoc(node.test, env)
        forever = isinstance(node.test, ast.Constant) and node.test.value is True
        done = _Join(self, k.nxt)
        steps: list[_Join] = []

        def iterate(i: int, w2: str, e2: Env) -> str:
            if i == _LOOP_UNROLL:
                if forever:
                    # `while True`: paths needing more iterations are not explored.
                    # A guard over an action, not a bare FALSE, so it stays an action.
                    return f"(FALSE /\\ {done.stub(w2, e2)})"
                if timed:
                    return done.stub(w2, e2)
                # Only a path that still meets the condition needs a 4th iteration.
                return self.cond(
                    node.test,
                    w2,
                    e2,
                    lambda w3: k.exc(w3, '"LoopBound"', e2),
                    lambda w3: done.stub(w3, e2),
                    k,
                )
            again = steps[i]  # entry of iteration i + 1
            inner = _replace(k, nxt=again.stub, cnt=again.stub, brk=done.stub)
            body = _Join(self, lambda w3, e3: self.stmts(node.body, w3, e3, inner))
            text = self.cond(
                node.test,
                w2,
                e2,
                lambda w3: body.stub(w3, e2),
                lambda w3: done.stub(w3, e2),
                k,
            )
            return body.wrap(text)

        for i in range(1, _LOOP_UNROLL + 1):
            steps.append(_Join(self, lambda w2, e2, i=i: iterate(i, w2, e2)))
        text = iterate(0, w, env)
        for j in steps:
            text = j.wrap(text)
        return done.wrap(text)

    def _is_havoc(self, test: ast.expr, env: Env) -> bool:
        """True when *test* reads no modeled field or modeled local."""
        for n in ast.walk(test):
            if self._modeled_field(n):
                return False
            if isinstance(n, ast.Name) and env.get(n.id, HAVOC).kind is not VKind.HAVOC:
                return False
        return True

    def _s_delete(self, node: ast.Delete, w: str, env: Env, k: Cont) -> str:
        if any(self._modeled_field(n) for t in node.targets for n in ast.walk(t)):
            raise self.fail(node, "del of a modeled field")
        return k.nxt(w, env)

    def _s_break(self, node: ast.Break, w: str, env: Env, k: Cont) -> str:
        if k.brk is None:
            raise self.fail(node, "break outside a while loop")
        return k.brk(w, env)

    def _s_continue(self, node: ast.Continue, w: str, env: Env, k: Cont) -> str:
        if k.cnt is None:
            raise self.fail(node, "continue outside a while loop")
        return k.cnt(w, env)

    def _s_funcdef(self, node: ast.FunctionDef, w: str, env: Env, k: Cont) -> str:
        raise self.fail(node, "nested function definitions are not modeled")

    def _check_inert(self, loop: ast.For, sub: ast.AST, env: Env) -> None:
        if isinstance(sub, ast.Return | ast.Raise | ast.Yield):
            raise self.fail(loop, "loop that leaves the method is unsupported")
        targets = sub.targets if isinstance(sub, ast.Assign) else []
        targets = (
            [sub.target] if isinstance(sub, ast.AugAssign | ast.AnnAssign) else targets
        )
        if any(self._modeled_field(t) for t in targets):
            raise self.fail(loop, "loop writes a modeled field")
        if not isinstance(sub, ast.Call) or ast.unparse(sub.func) in ("suppress",):
            return
        if self.classify(sub, env) not in (
            CallKind.PURE,
            CallKind.IGNORE,
            CallKind.OPAQUE,
        ):
            raise self.fail(
                loop, "loop calls modeled I/O (bounded unrolling is not implemented)"
            )

    def _share_exc(self, fn: ExcK) -> ExcK:
        """Exception continuation emitted once; raise sites call the stub."""
        holder = _Join(self, lambda w2, e2, ev: fn(w2, ev.tla or '"?"', e2), ("e",))
        self._pending_wraps.append(holder)
        return lambda w2, e, e2: holder.stub(w2, e2, Val(e, VKind.STR))

    def _s_try(self, node: ast.Try, w: str, env: Env, k: Cont) -> str:
        outer = self._finally_cont(node, env, k) if node.finalbody else (k, [])
        kf, wraps = outer

        def build() -> str:
            body_k = self._handler_cont(node, kf)
            if node.orelse:
                body_k = _replace(
                    body_k, nxt=lambda w2, e2: self.stmts(node.orelse, w2, e2, kf)
                )
            return self.stmts(node.body, w, env, body_k)

        text = self._with_pending(build)
        for j in wraps:
            text = j.wrap(text)
        return text

    def _with_pending(self, build: Callable[[], str]) -> str:
        """Run *build*, then wrap its text in the joins it registered."""
        saved, self._pending_wraps = self._pending_wraps, []
        try:
            text = build()
            for j in reversed(self._pending_wraps):
                text = j.wrap(text)
        finally:
            self._pending_wraps = saved
        return text

    def _handler_cont(self, node: ast.Try, kf: Cont) -> Cont:
        if not node.handlers:
            return kf
        arms = []
        for h in node.handlers:
            names = self._handler_names(h)
            arms.append((h, _handlers_match(names)))

        def dispatch(w2: str, e: str, e2: Env) -> str:
            return self._dispatch(arms, w2, e, e2, kf)

        return _replace(kf, exc=self._share_exc(dispatch))

    def _handler_names(self, h: ast.ExceptHandler) -> list[str]:
        if h.type is None:
            return ["BaseException"]
        elts = h.type.elts if isinstance(h.type, ast.Tuple) else [h.type]
        names = [ast.unparse(t).rsplit(".", 1)[-1] for t in elts]
        unknown = [n for n in names if n not in _PARENT]
        if unknown:
            raise self.fail(h, f"except of unmodeled class {unknown}")
        return names

    def _dispatch(self, arms, w: str, e: str, env: Env, kf: Cont) -> str:
        if not arms:
            return kf.exc(w, e, env)
        (h, caught), rest = arms[0], arms[1:]
        henv = {**env, "__exc__": Val(e, VKind.STR)}
        if h.name:
            henv[h.name] = HAVOC
        here = self._with_pending(lambda: self.stmts(h.body, w, henv, kf))
        return (
            f"IF {e} \\in {_tla_set(caught)} THEN\n{here}\n"
            f"ELSE {self._dispatch(rest, w, e, env, kf)}"
        )

    def _finally_cont(
        self, node: ast.Try, env: Env, k: Cont
    ) -> tuple[Cont, list[_Join]]:
        fin = node.finalbody

        def after(w2: str, e2: Env, then: NextK) -> str:
            return self._with_pending(
                lambda: self.stmts(fin, w2, e2, _replace(k, nxt=then))
            )

        nxt = _Join(self, lambda w2, e2: after(w2, e2, k.nxt))
        ret = _Join(
            self,
            lambda w2, e2, v: after(w2, e2, lambda w3, e3: k.ret(w3, v, e3)),
            ("v",),
        )

        def on_exc(w2: str, e2: Env, ev: Val) -> str:
            e = ev.tla or '"?"'
            again = after(w2, e2, lambda w3, e3: k.exc(w3, e, e3))
            return f"IF {e} \\in {{{', '.join(_UNCATCHABLE)}}} THEN {k.exc(w2, e, e2)} ELSE\n{again}"

        exc = _Join(self, on_exc, ("e",))
        kf = Cont(
            nxt.stub,
            # The finally runs with the locals of the return, not of the try's entry.
            lambda w2, v, e2: ret.stub(w2, e2, v),
            lambda w2, e, e2: exc.stub(w2, e2, Val(e, VKind.STR)),
            # break/continue through a finally run it first.
            (lambda w2, e2: after(w2, e2, k.brk)) if k.brk else None,
            (lambda w2, e2: after(w2, e2, k.cnt)) if k.cnt else None,
        )
        return kf, [exc, ret, nxt]

    # ── conditions ─────────────────────────────────────────────────

    def cond(
        self, node: ast.expr, w: str, env: Env, t: WorldK, f: WorldK, k: Cont
    ) -> str:
        if isinstance(node, ast.BoolOp):
            return self._cond_boolop(node, node.values, w, env, t, f, k)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            return self.cond(node.operand, w, env, f, t, k)

        def branch(w2: str, v: Val) -> str:
            truth = self.truth(v)
            if truth is None:
                self._note_havoc(node)
                return f"(\n{t(w2)}\n) \\/ (\n{f(w2)}\n)"
            return f"IF {truth} THEN\n{t(w2)}\nELSE\n{f(w2)}"

        return self.expr(node, w, env, branch, self._raise_to(k, env))

    def _cond_boolop(self, node, values, w, env, t, f, k) -> str:
        head, rest = values[0], values[1:]
        if not rest:
            return self.cond(head, w, env, t, f, k)
        tail = lambda w2: self._cond_boolop(node, rest, w2, env, t, f, k)  # noqa: E731
        if isinstance(node.op, ast.And):
            return self.cond(head, w, env, tail, f, k)
        return self.cond(head, w, env, t, tail, k)

    @staticmethod
    def truth(v: Val) -> str | None:
        if v.kind is VKind.BOOL:
            return v.tla
        if v.kind is VKind.HANDLE:
            return f"({v.tla} # {_NONE_HANDLE})"
        if v.kind is VKind.STR:
            return f"Truthy({v.tla})"
        if v.kind is VKind.NONE:
            return "FALSE"
        if v.kind is VKind.INT:
            return f"({v.tla} # 0)"
        return None

    # ── expressions ────────────────────────────────────────────────

    def expr(self, node: ast.expr, w: str, env: Env, kv: ValK, kx: RaiseK) -> str:
        if isinstance(node, ast.Constant):
            return kv(w, self._const(node.value))
        if isinstance(node, ast.Name):
            return kv(w, self._name(node, env))
        if isinstance(node, ast.Attribute):
            return self._attr(node, w, env, kv, kx)
        if isinstance(node, ast.Call):
            return self.call(node, w, env, kv, kx)
        if isinstance(node, ast.Compare):
            return self._compare(node, w, env, kv, kx)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            return self.expr(
                node.operand, w, env, lambda w2, v: kv(w2, self._not(v)), kx
            )
        if self._negative_int(node):
            return kv(w, self._const(-node.operand.value))
        if isinstance(node, ast.IfExp):
            return self._ifexp(node, w, env, kv, kx)
        self._assert_pure(node, env)
        if isinstance(node, ast.Tuple) and node.elts:
            return self._tuple(node, w, env, kv, kx)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add | ast.Sub):
            return self._arith(node, w, env, kv, kx)
        return kv(w, Val(None, VKind.HAVOC))

    @staticmethod
    def _as_int(v: Val) -> str | None:
        """TLA integer text for an INT value or an integer constant (carried as a STR)."""
        if v.kind is VKind.INT:
            return v.tla
        if v.kind is VKind.STR and v.tla and re.fullmatch(r'"-?\d+"', v.tla):
            n = v.tla.strip('"')
            return f"({n})" if n.startswith("-") else n
        return None

    def _arith(self, node: ast.BinOp, w: str, env: Env, kv: ValK, kx: RaiseK) -> str:
        """``a + b`` / ``a - b`` over INT values and integer constants (exact: no wrap)."""
        sym = "+" if isinstance(node.op, ast.Add) else "-"

        def right(w2: str, a: Val) -> str:
            def done(w3: str, b: Val) -> str:
                x, y = self._as_int(a), self._as_int(b)
                if x is None or y is None:
                    return kv(w3, HAVOC)
                return kv(w3, Val(f"({x} {sym} {y})", VKind.INT))

            return self.expr(node.right, w2, env, done, kx)

        return self.expr(node.left, w, env, right, kx)

    def _tuple(self, node: ast.Tuple, w: str, env: Env, kv: ValK, kx: RaiseK) -> str:
        """A 1-tuple is its element; a longer tuple keeps no structure (its elements
        are still evaluated for their effects)."""
        if len(node.elts) == 1:
            return self.expr(node.elts[0], w, env, kv, kx)
        return self._args(node.elts, w, env, lambda w2, _vals: kv(w2, HAVOC), kx)

    @staticmethod
    def _negative_int(node: ast.expr) -> bool:
        """``-2`` parses as USub(Constant 2)."""
        is_neg = isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub)
        return (
            is_neg
            and isinstance(node.operand, ast.Constant)
            and isinstance(node.operand.value, int)
        )

    def _ifexp(self, node: ast.IfExp, w: str, env: Env, kv: ValK, kx: RaiseK) -> str:
        """``a if c else b``: both arms modeled, joined once."""
        join = _Join(self, lambda w2, _e, v: kv(w2, v), ("v",), names=[])

        def arm(sub: ast.expr) -> WorldK:
            return lambda w2: self.expr(
                sub, w2, env, lambda w3, v: join.stub(w3, {}, v), kx
            )

        def branch(w2: str, v: Val) -> str:
            truth = self.truth(v)
            if truth is None:
                self._note_havoc(node)
                return f"(\n{arm(node.body)(w2)}\n) \\/ (\n{arm(node.orelse)(w2)}\n)"
            return (
                f"IF {truth} THEN\n{arm(node.body)(w2)}\nELSE\n{arm(node.orelse)(w2)}"
            )

        # Wrapped here: every stub is inside, and kv may use LET names bound around it.
        return join.wrap(self.expr(node.test, w, env, branch, kx))

    def _const(self, value: object) -> Val:
        if value is None:
            return NONE_VAL
        if isinstance(value, bool):
            return Val("TRUE" if value else "FALSE", VKind.BOOL)
        if isinstance(value, int):
            return Val(_quote(str(value)), VKind.STR)
        if isinstance(value, str) and _SHORT_STR.fullmatch(value):
            return Val(_quote(value), VKind.STR)
        return HAVOC

    def _name(self, node: ast.Name, env: Env) -> Val:
        if node.id in env:
            return env[node.id]
        if node.id == "self":
            raise self.fail(node, "bare self escapes the model")
        return HAVOC  # module constant

    def _not(self, v: Val) -> Val:
        truth = self.truth(v)
        return Val(f"~{truth}", VKind.BOOL) if truth is not None else HAVOC

    def _attr(self, node: ast.Attribute, w: str, env: Env, kv: ValK, kx: RaiseK) -> str:
        fld = self._modeled_field(node)
        if fld is not None:
            return kv(w, self._field_val(fld, w))
        const = self._enum_const(node)
        if const is not None:
            return kv(w, const)
        self._assert_pure(node.value, env)
        return kv(w, HAVOC)

    def _enum_const(self, node: ast.AST) -> Val | None:
        """``Mode.THREAD`` (a module-level Enum) -> "Mode.THREAD"."""
        if not (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)):
            return None
        owner = self._globals.get(node.value.id)
        if not (
            isinstance(owner, type)
            and issubclass(owner, Enum)
            and node.attr in owner.__members__
        ):
            return None
        return Val(_quote(f"{owner.__name__}.{node.attr}"), VKind.STR)

    def arg_val(self, value: object) -> Val:
        """A pinned __init__ argument (tla.machine init_args) as a compile-time value."""
        if isinstance(value, Enum):
            return Val(_quote(f"{type(value).__name__}.{value.name}"), VKind.STR)
        if isinstance(value, bool | str) or value is None:
            return self._const(value)
        raise ExtractError(
            f"init_args value {value!r}: use an enum member, bool, str or None"
        )

    def _field_val(self, fld: str, w: str) -> Val:
        kind = self.spec.state[fld]
        ref = f"{w}.s.{self._fields[fld]}"
        if kind is tla.Kind.BOOL:
            return Val(ref, VKind.BOOL)
        if kind is tla.Kind.INT:
            return Val(ref, VKind.INT)
        if kind is tla.Kind.STR:
            return Val(ref, VKind.STR)
        return Val(ref, VKind.HANDLE)

    def _compare(
        self, node: ast.Compare, w: str, env: Env, kv: ValK, kx: RaiseK
    ) -> str:
        if len(node.ops) != 1:
            self._assert_pure(node, env)
            return kv(w, HAVOC)
        op = node.ops[0]
        consts = self._const_set(node.comparators[0])
        if isinstance(op, ast.In | ast.NotIn) and consts is not None:
            # x in ("a", "b")
            sym = "\\in" if isinstance(op, ast.In) else "\\notin"

            def member(w2: str, a: Val) -> str:
                ok = a.kind is VKind.STR
                return kv(
                    w2,
                    Val(f"({a.tla} {sym} {{{', '.join(consts)}}})", VKind.BOOL)
                    if ok
                    else HAVOC,
                )

            return self.expr(node.left, w, env, member, kx)

        def right(w2: str, a: Val) -> str:
            return self.expr(
                node.comparators[0],
                w2,
                env,
                lambda w3, b: kv(w3, self._cmp(op, a, b)),
                kx,
            )

        return self.expr(node.left, w, env, right, kx)

    def _const_set(self, node: ast.AST) -> list[str] | None:
        """TLA strings for a tuple/list/set literal of constants, else None."""
        if not isinstance(node, ast.Tuple | ast.List | ast.Set):
            return None
        out = []
        for e in node.elts:
            v = self._const(e.value) if isinstance(e, ast.Constant) else None
            if v is None or v.kind is not VKind.STR:
                return None
            out.append(v.tla)
        return out

    def _cmp(self, op: ast.cmpop, a: Val, b: Val) -> Val:
        if isinstance(op, ast.Is | ast.IsNot) and b.kind is VKind.NONE:
            res = self._is_none(a)
            if res is None:
                return HAVOC
            return Val(res if isinstance(op, ast.Is) else f"~{res}", VKind.BOOL)
        if a.kind is VKind.INT or b.kind is VKind.INT:
            x, y = self._as_int(a), self._as_int(b)
            sym = _INT_CMP.get(type(op))
            if x is None or y is None or sym is None:
                return HAVOC
            return Val(f"({x} {sym} {y})", VKind.BOOL)
        # `handle >= 0` / `fd < 0`: the -1 "not open" sentinel is stored as the None handle.
        closed = b.tla == '"0"' or (b.tla == '"-1"' and isinstance(op, ast.Lt))
        sentinel = (
            isinstance(op, ast.GtE | ast.Lt) and a.kind is VKind.HANDLE and closed
        )
        if sentinel:
            sym = "#" if isinstance(op, ast.GtE) else "="
            return Val(f"({a.tla} {sym} {_NONE_HANDLE})", VKind.BOOL)
        a, b = self._zero_handle(a, b)
        same = a.kind is b.kind and a.kind in (VKind.STR, VKind.BOOL, VKind.HANDLE)
        if isinstance(op, ast.Eq | ast.NotEq | ast.Is | ast.IsNot) and same:
            sym = "=" if isinstance(op, ast.Eq | ast.Is) else "#"
            return Val(f"({a.tla} {sym} {b.tla})", VKind.BOOL)
        return HAVOC

    @staticmethod
    def _zero_handle(a: Val, b: Val) -> tuple[Val, Val]:
        """``pid == 0`` / ``fd == -1``: the int literal against a handle is the None handle."""
        zero = Val(_NONE_HANDLE, VKind.HANDLE)
        closed = ('"0"', '"-1"')
        if a.kind is VKind.HANDLE and b.tla in closed:
            return a, zero
        if b.kind is VKind.HANDLE and a.tla in closed:
            return zero, b
        return a, b

    @staticmethod
    def _is_none(a: Val) -> str | None:
        table = {
            VKind.HANDLE: f"({a.tla} = {_NONE_HANDLE})",
            VKind.STR: f"({a.tla} = {_NONE_STR})",
            VKind.NONE: "TRUE",
            VKind.BOOL: a.isnone or "FALSE",
        }
        return table.get(a.kind, a.isnone)

    # ── calls ──────────────────────────────────────────────────────

    def _chain(self, func: ast.expr) -> tuple[ast.expr, list[str]]:
        """``self._proc.stdin.write`` -> (Name self, ["_proc", "stdin", "write"])."""
        attrs = []
        while isinstance(func, ast.Attribute):
            attrs.append(func.attr)
            func = func.value
        return func, attrs[::-1]

    def classify(self, node: ast.Call, env: Env) -> CallKind:
        text = ast.unparse(node.func)
        if any(text.startswith(p) for p in self.spec.ignore):
            return CallKind.IGNORE
        if text in self.spec.model:
            return CallKind.MODEL
        root, attrs = self._chain(node.func)
        if isinstance(root, ast.Name) and root.id == "self":
            if len(attrs) == 1 and attrs[0] in self._methods:
                fn = getattr(self.cls, attrs[0])
                return (
                    CallKind.OPAQUE if hasattr(fn, tla.OPAQUE_ATTR) else CallKind.INLINE
                )
            raise self.fail(
                node, "call on an unmodeled field (model it or add it to ignore=)"
            )
        if isinstance(root, ast.Name):
            local = env.get(root.id)
            if local is not None:
                return CallKind.PURE
            if not attrs and self._module_func(root.id) is not None:
                return CallKind.FUNC
            if root.id in self._globals and root.id not in vars(builtins):
                raise self.fail(node, "unmodeled call (add it to model= or ignore=)")
        return CallKind.PURE  # method on a literal or a computed value

    def _assert_pure(self, node: ast.AST, env: Env) -> None:
        for sub in ast.walk(node):
            pure = (CallKind.PURE, CallKind.IGNORE, CallKind.OPAQUE)
            if isinstance(sub, ast.Call) and self.classify(sub, env) not in pure:
                raise self.fail(sub, "effectful call nested in an expression")

    def call(self, node: ast.Call, w: str, env: Env, kv: ValK, kx: RaiseK) -> str:
        kind = self.classify(node, env)
        if kind is CallKind.IGNORE:
            return kv(w, HAVOC)
        if kind is CallKind.PURE:
            self._assert_pure(node, env)
            return kv(w, Val(None, VKind.HAVOC))
        handler = {
            CallKind.INLINE: self._inline,
            CallKind.FUNC: self._inline,
            CallKind.OPAQUE: self._opaque,
            CallKind.MODEL: self._model_call,
        }[kind]
        return handler(node, w, env, kv, kx)

    def _args(
        self,
        nodes: list[ast.expr],
        w: str,
        env: Env,
        then: Callable[[str, list[Val]], str],
        kx,
    ) -> str:
        """Evaluate *nodes* left to right, then call *then* with their values."""

        def step(i: int, w2: str, acc: list[Val]) -> str:
            if i == len(nodes):
                return then(w2, acc)
            return self.expr(
                nodes[i], w2, env, lambda w3, v: step(i + 1, w3, acc + [v]), kx
            )

        return step(0, w, [])

    def _apply(
        self,
        op: str,
        w: str,
        args: list[str],
        kv: ValK,
        kx,
        kind: VKind = VKind.STR,
    ) -> str:
        """``Op(w, args, Ok, Raise)``: the operator's outcomes are Syscalls.tla's."""
        w2, v2, w3, e3 = (
            self.fresh("w"),
            self.fresh("v"),
            self.fresh("w"),
            self.fresh("e"),
        )
        ok = kv(w2, Val(v2, kind))
        err = kx(w3, e3)
        return (
            f"{op}({', '.join([w, *args])},\n"
            f" LAMBDA {w2}, {v2}:\n{ok},\n LAMBDA {w3}, {e3}: {err})"
        )

    def _arg(self, node: ast.AST, v: Val) -> str:
        """A value passed to a Syscalls.tla operator: modeled, or the None handle."""
        if v.kind is VKind.NONE:
            return _NONE_HANDLE
        if v.tla is None:
            raise self.fail(node, "argument to a modeled call is unmodeled")
        return v.tla

    def _is_module(self, node: ast.expr, env: Env) -> bool:
        return (
            isinstance(node, ast.Name)
            and node.id not in env
            and node.id in self._globals
        )

    def _model_call(self, node: ast.Call, w: str, env: Env, kv: ValK, kx) -> str:
        entry = self.spec.model[ast.unparse(node.func)]
        op, kind = (
            (entry, VKind.STR)
            if isinstance(entry, str)
            else (entry[0], _RESULT_KIND[entry[1]])
        )
        recv = node.func.value if isinstance(node.func, ast.Attribute) else None
        take_recv = recv is not None and not self._is_module(recv, env)
        nodes = (
            ([recv] if take_recv else [])
            + list(node.args)
            + [kw.value for kw in node.keywords]
        )

        def then(w2: str, vals: list[Val]) -> str:
            # With take_recv the receiver stays first: it is the operator's first argument.
            args = [self._arg(node, v) for v in vals]
            return self._apply(op, w2, args, kv, kx, kind)

        return self._args(nodes, w, env, then, kx)

    def _opaque(self, node: ast.Call, w: str, env: Env, kv: ValK, kx) -> str:
        name = self._chain(node.func)[1][0]
        values = getattr(self.cls, name).__tla_opaque__
        # False is the empty string: Syscalls.Truthy reads any other string as true,
        # so "False" took the true branch and an opaque(True, False) never explored False.
        choices = (
            "{" + ", ".join(_quote("" if x is False else str(x)) for x in values) + "}"
        )
        v = self.fresh("v")

        def then(w2: str, _vals: list[Val]) -> str:
            return f"\\E {v} \\in {choices} :\n{kv(w2, Val(v, VKind.STR))}"

        return self._args(list(node.args), w, env, then, kx)

    def _module_func(self, name: str) -> ast.FunctionDef | None:
        """AST of a plain function defined in the machine's module (cached).

        A synthetic leading parameter stands in for ``self`` so binding and
        frames treat it like a method; line numbers are shifted so errors
        point at the real source line."""
        if name in self._funcs:
            return self._funcs[name]
        obj = self._globals.get(name)
        ok = inspect.isfunction(obj) and obj.__module__ == self.cls.__module__
        fn = None
        if ok:
            lines, line0 = inspect.getsourcelines(obj)
            fn = ast.parse(textwrap.dedent("".join(lines))).body[0]
            ast.increment_lineno(fn, line0 - self._line0)
            fn.args.args.insert(0, ast.arg("self"))
        self._funcs[name] = fn
        return fn

    def _inline(self, node: ast.Call, w: str, env: Env, kv: ValK, kx) -> str:
        root, attrs = self._chain(node.func)
        name = attrs[0] if attrs else root.id
        if self._stack.count(name) >= MAX_INLINE:
            return kx(w, '"Overflow"')
        fn = self._methods[name] if attrs else self._module_func(name)

        def then(w2: str, vals: list[Val]) -> str:
            callee_env = self._bind_params(fn, node, vals)
            return self.body(fn, w2, callee_env, kv, lambda w3, e, _e: kx(w3, e))

        return self._args(
            list(node.args) + [kw.value for kw in node.keywords], w, env, then, kx
        )

    def _bind_params(self, fn: ast.FunctionDef, node: ast.Call, vals: list[Val]) -> Env:
        params = [a.arg for a in fn.args.args[1:]]
        n_pos = len(node.args)
        env = dict(zip(params, vals[:n_pos], strict=False))
        for kw, v in zip(node.keywords, vals[n_pos:], strict=False):
            env[kw.arg or ""] = v
        defaults = fn.args.defaults
        for p, d in zip(params[len(params) - len(defaults) :], defaults, strict=False):
            env.setdefault(
                p, self._const(d.value) if isinstance(d, ast.Constant) else HAVOC
            )
        return {p: env.get(p, HAVOC) for p in params} | {
            a.arg: env.get(a.arg, HAVOC) for a in fn.args.kwonlyargs
        }

    def body(self, fn: ast.FunctionDef, w: str, env: Env, kv: ValK, kexc: ExcK) -> str:
        """Compile *fn*'s body in a fresh frame; returns go to *kv*."""
        self._stack.append(fn.name)
        self._frames.append(self._locals_of(fn))
        saved, self._pending_wraps = self._pending_wraps, []
        try:
            ret = _Join(self, lambda w2, _e, v: kv(w2, v), ("v",), names=[])
            k = Cont(
                lambda w2, _e: ret.stub(w2, {}, NONE_VAL),
                lambda w2, v, _e: ret.stub(w2, {}, v),
                kexc,
            )
            text = self.stmts(fn.body, w, env, k)
            for j in reversed(self._pending_wraps):
                text = j.wrap(text)
        finally:
            self._pending_wraps = saved
            self._frames.pop()
            self._stack.pop()
        # The caller's continuation compiles in the caller's frame: its joins keep its
        # locals, and back-to-back calls do not count as nesting.
        return ret.wrap(text)

    # ── invariants (pure) ──────────────────────────────────────────

    def pure(self, src: str) -> str:
        """Translate an invariant/guard expression over ``self`` fields."""
        node = ast.parse(src, mode="eval").body
        return self._pure(node)

    def _pure(self, node: ast.expr) -> str:
        if isinstance(node, ast.BoolOp):
            sym = " /\\ " if isinstance(node.op, ast.And) else " \\/ "
            return "(" + sym.join(self._pure(v) for v in node.values) + ")"
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            return f"~{self._pure(node.operand)}"
        val = self._pure_val(node)
        truth = self.truth(val)
        if truth is None:
            raise ExtractError(
                f"invariant/guard uses unmodeled state: {ast.unparse(node)}"
            )
        return truth

    def _pure_val(self, node: ast.expr) -> Val:
        if isinstance(node, ast.Constant):
            return self._const(node.value)
        if isinstance(node, ast.Name) and node.id in ("TRUE", "FALSE"):
            return Val(node.id, VKind.BOOL)  # TLA+ spelling in a LIVENESS/guard string
        fld = self._modeled_field(node)
        if fld is not None:
            return self._field_val(fld, "w")
        if isinstance(node, ast.Compare) and len(node.ops) == 1:
            return self._cmp(
                node.ops[0],
                self._pure_val(node.left),
                self._pure_val(node.comparators[0]),
            )
        raise ExtractError(f"invariant/guard uses unmodeled state: {ast.unparse(node)}")


# ── module assembly ────────────────────────────────────────────────


class Emitter:
    """Assemble the TLA+ module from compiled entries."""

    def __init__(self, comp: Compiler):
        self.comp = comp
        self.spec = comp.spec
        self.cls = comp.cls

    def _entries(self) -> list[tuple[str, object]]:
        out = []
        for name in self.comp._methods:
            es = getattr(getattr(self.cls, name, None), tla.ENTRY_ATTR, None)
            if es is not None:
                out.append((name, es))
        return out

    _DEFAULT = {
        tla.Kind.BOOL: "FALSE",
        tla.Kind.STR: _NONE_STR,
    }  # others: 0

    def _initial(self) -> str:
        fields = ", ".join(
            f"{n} |-> {self._start_value(f)}" for f, n in self.comp._fields.items()
        )
        state = f"[{fields or 'none |-> 0'}]"  # TLA+ has no empty record
        return (
            f"W0 == [s |-> {state},\n"
            '        ret |-> "", calls |-> 0, last |-> "", setup |-> "",\n'
            '        hung |-> FALSE, overflow |-> FALSE, uncaught |-> "",\n'
            "        loopbound |-> FALSE]"
        )

    def _start_value(self, fld: str) -> str:
        """A field's value in W0: assume's declared value, else the kind default."""
        kind = self.spec.state[fld]
        if fld not in self.spec.assume:
            return self._DEFAULT.get(kind, _NONE_HANDLE)
        value = self.spec.assume[fld]
        if kind is tla.Kind.BOOL and isinstance(value, bool):
            return "TRUE" if value else "FALSE"
        if (
            kind is tla.Kind.INT
            and isinstance(value, int)
            and not isinstance(value, bool)
        ):
            return str(value)
        if kind is tla.Kind.STR and isinstance(value, str):
            return _quote(value)
        if value is None:
            return _NONE_STR if kind is tla.Kind.STR else _NONE_HANDLE
        raise ExtractError(
            f"assume[{fld!r}]={value!r} does not fit a {kind.value} field"
        )

    @staticmethod
    def _render(v: Val) -> str:
        if v.kind is VKind.STR:
            return v.tla or '"?"'
        if v.kind in (VKind.BOOL, VKind.HANDLE, VKind.INT):
            return f"ToString({v.tla})"
        return _NONE_STR if v.kind is VKind.NONE else '"?"'

    def _done(self, name: str, bump: bool = True) -> ValK:
        def done(w: str, v: Val) -> str:
            calls = "!.calls = @ + 1, " if bump else ""
            return f'w\' = [{w} EXCEPT !.ret = {self._render(v)}, {calls}!.last = "{name}"]'

        return done

    def _crash(self, name: str, es, bump: bool = True) -> ExcK:
        # Uncatchable pseudo-exceptions and the ones the caller handles are not NoUncaught.
        quiet = ", ".join(
            [
                *_UNCATCHABLE,
                *(_quote(c) for c in sorted(_handlers_match(list(es.raises)))),
            ]
        )
        calls = "!.calls = @ + 1, " if bump else ""

        def crash(w: str, e: str, _env: Env) -> str:
            return (
                f'w\' = [{w} EXCEPT !.ret = {e}, {calls}!.last = "{name}",\n'
                f'   !.hung = @ \\/ {e} = "Hang", !.overflow = @ \\/ {e} = "Overflow",\n'
                f'   !.loopbound = @ \\/ {e} = "LoopBound",\n'
                f"   !.uncaught = IF {e} \\in {{{quiet}}} THEN @ ELSE {e}]"
            )

        return crash

    def _setup(self, setup: str | None, w0: str = "W0") -> str:
        """Init: __init__ then the SETUP entry. A raise or a falsy return is kept as
        a failed setup (w.setup), which the caller drops."""
        init_fn = self.comp._methods.get("__init__")
        if self.spec.init is tla.Init.ASSUMED:
            init_fn = None  # the post-__init__ state is declared (assume=)

        def failed(w: str, e: str, _env: Env | None = None) -> str:
            flags = f'!.hung = {e} = "Hang", !.loopbound = {e} = "LoopBound"'
            return f"w = [{w} EXCEPT !.setup = {e}, {flags}]"

        def keep(w: str, v: Val) -> str:
            truth = self.comp.truth(v)
            if truth is None:
                return f"w = {w}"
            return (
                f"IF {truth} THEN w = {w} ELSE {failed(w, chr(34) + 'False' + chr(34))}"
            )

        def run_start(w: str, _v: Val) -> str:
            if setup is None:
                return f"w = {w}"
            fn = self.comp._methods[setup]
            return self.comp.body(fn, w, self._havoc_params(fn), keep, failed)

        if init_fn is None:
            return run_start(w0, NONE_VAL)
        params = self._havoc_params(init_fn)
        params.update(
            {
                k: self.comp.arg_val(v)
                for k, v in self.spec.init_args.items()
                if k in params
            }
        )
        return self.comp.body(init_fn, w0, params, run_start, failed)

    @staticmethod
    def _havoc_params(fn: ast.FunctionDef) -> Env:
        return {a.arg: HAVOC for a in fn.args.args[1:] + fn.args.kwonlyargs}

    def _call(self, name: str, es, prefix: str = "Call") -> str:
        fn = self.comp._methods[name]
        guard = f" /\\ {self.comp.pure(es.requires)}" if es.requires else ""
        # Fair_<m>: the same step without the call budget, for WF only. It must be able
        # to stutter (calls unchanged), or no fair lasso exists and liveness is vacuous.
        fair = prefix == "Fair"
        body = self.comp.body(
            fn,
            "w",
            self._havoc_params(fn),
            self._done(name, bump=not fair),
            self._crash(name, es, bump=not fair),
        )
        budget = "" if fair else " /\\ w.calls < MaxCalls"
        live = f'~w.hung /\\ w.setup = ""{budget}'
        return f"{prefix}_{name} ==\n  {live}{guard} /\\ (\n{body}\n)\n"

    def _liveness(self, calls: dict[str, object]) -> list[str]:
        """The machine's LIVENESS (name -> (p, q): p ~> q) and FAIR entries (WF).

        Class attributes override the module's, so several machines can share one
        module; a module-level FAIR must name entries of every machine in it.
        """
        mod = sys.modules[self.cls.__module__]
        live: dict[str, tuple[str, str]] = getattr(
            self.cls, "LIVENESS", None
        ) or getattr(mod, "LIVENESS", {})
        if not live:
            return []
        fair = getattr(self.cls, "FAIR", None) or getattr(mod, "FAIR", ())
        unknown = [n for n in fair if n not in calls]
        if unknown:
            raise ExtractError(
                f"{self.cls.__qualname__}: FAIR names no CALL entry {unknown}"
            )
        wf = "".join(f" /\\ WF_w(Fair_{n})" for n in fair)
        return [
            *(self._call(n, calls[n], "Fair") for n in fair),
            f"Spec == Init /\\ [][Next]_w{wf}",
            *(
                f"{n} == ({self.comp.pure(p)}) ~> ({self.comp.pure(q)})"
                for n, (p, q) in live.items()
            ),
        ]

    def _type_ok(self) -> str:
        parts = []
        for f, n in self.comp._fields.items():
            kind = self.spec.state[f]
            if kind is tla.Kind.BOOL:
                parts.append(f"w.s.{n} \\in BOOLEAN")
            elif kind is tla.Kind.INT:
                parts.append(f"w.s.{n} \\in 0..IntMax")
            elif kind is tla.Kind.HANDLE:
                parts.append(f"w.s.{n} \\in 0..MaxHandles")
        return " /\\ ".join(parts) if parts else "TRUE"

    def _invariants(self) -> list[str]:
        out = [
            "NoHang == ~w.hung",
            'NoUncaught == w.uncaught = ""',
            "RecursionBound == ~w.overflow",
            "LoopBound == ~w.loopbound",
            f"TypeOK == {self._type_ok()}",
        ]
        # A hung call is blocked mid-method; NoHang reports it, field invariants skip it.
        out += [
            f"{n} == ~w.hung => {self.comp.pure(src)}"
            for n, src in self.spec.invariants.items()
        ]
        return out

    def emit(self) -> Model:
        entries = self._entries()
        setups = [n for n, es in entries if es.phase is tla.Phase.SETUP]
        if len(setups) > 1:
            raise ExtractError(
                f"{self.cls.__qualname__}: at most one Phase.SETUP entry, got {setups}"
            )
        calls = [(n, es) for n, es in entries if es.phase is tla.Phase.CALL]
        if not calls:
            raise ExtractError(
                f"{self.cls.__qualname__}: no @tla.entry() methods: the model has no steps"
            )
        name = self.cls.__name__
        actions = [self._call(n, es) for n, es in calls]
        invariants = self._invariants()
        temporal = self._liveness(dict(calls))
        nxt = " \\/ ".join([f"Call_{n}" for n, _ in calls] + ["Done"])
        havoc = "\n".join(f"\\*   {h}" for h in self.comp.havoc) or "\\*   none"
        text = "\n".join(
            [
                f"---- MODULE {name} ----",
                f"\\* Generated by tools/tla_extract.py from {self.cls.__module__}.{name}."
                " Do not edit.",
                "\\* Conditions over unmodeled values, explored both ways:",
                havoc,
                "EXTENDS Naturals, TLC, Syscalls",
                "CONSTANT MaxCalls",
                "CONSTANTS IntMax, StrValues",
                "VARIABLE w",
                self._initial(),
                f"Init == {self._setup(setups[0] if setups else None)}",
                *actions,
                # The environment may stop calling: an always-enabled stutter keeps the
                # spec alive past the call budget (remove it to get deadlock detection).
                "Done == UNCHANGED w",
                f"Next == {nxt}",
                *invariants,
                *temporal,
                "====",
            ]
        )
        inv_names = [i.split("==", 1)[0].strip() for i in invariants]
        props = [
            t.split("==", 1)[0].strip() for t in temporal if "~>" in t.split("==", 1)[1]
        ]
        return Model(name, text, inv_names, list(self.comp.havoc), props)


def extract(cls: type) -> Model:
    """Compile *cls* into a TLA+ model.

    CPS recurses once per statement along every inlined call chain, so the
    default limit (1000) is exhausted by a few nested methods.
    """
    limit = sys.getrecursionlimit()
    sys.setrecursionlimit(max(limit, _RECURSION_LIMIT))
    try:
        return Emitter(Compiler(cls)).emit()
    finally:
        sys.setrecursionlimit(limit)


# ── TLC ────────────────────────────────────────────────────────────

_SYSCALLS = _ROOT / "formal" / "tla" / "Syscalls.tla"
_JAR_NAME = "tla2tools.jar"


def find_jar() -> Path | None:
    """tla2tools.jar from $TLA_JAR, formal/tla/, ~/fuzzing/vendoring/tla/, or ~/.cache."""
    env = os.environ.get("TLA_JAR")
    home = Path.home()
    candidates = [
        Path(env) if env else None,
        _SYSCALLS.parent / _JAR_NAME,
        home / "fuzzing" / "vendoring" / "tla" / _JAR_NAME,
        home / ".cache" / "tla2tools" / _JAR_NAME,
    ]
    for cand in candidates:
        if cand is not None and cand.is_file() and shutil.which("java"):
            return cand
    return None


def write(model: Model, out: Path, bounds: Bounds) -> None:
    """Write the module, Syscalls.tla and its cfg (every invariant) into *out*."""
    out.mkdir(parents=True, exist_ok=True)
    (out / f"{model.name}.tla").write_text(model.tla)
    shutil.copy(_SYSCALLS, out / _SYSCALLS.name)
    (out / f"{model.name}.cfg").write_text(model.cfg(bounds))


_STATES_RE = re.compile(r"(\d+) distinct states found")
_DONE = "Model checking completed. No error has been found."
_NO_VERDICT = "TLC_ERROR"
_TEMPORAL = "<temporal>"
# Older TLC names no property ("properties were"): check() then charges every one.
_TEMPORAL_RE = re.compile(r"Temporal propert(?:y (\w+) was|ies were) violated")
# One report per violating state under -continue; the trace runs to the next "Error:"
# line or the closing summary.
_VIOLATION_RE = re.compile(
    r"Invariant (\w+) is violated\.\n.*?The behavior up to this point is:\n"
    r"(.*?)(?=^Error:|^Model checking|^\d+ states generated|\Z)",
    re.S | re.M,
)
# An Init state that violates is printed alone, ended by a blank line.
_INIT_VIOLATION_RE = re.compile(
    r"Invariant (\w+) is violated by the initial state:\n(.*?)(?=^\s*$|^Error:|\Z)",
    re.S | re.M,
)


def _violations(log: str) -> dict[str, str]:
    """First trace per violated invariant (BFS: shortest with one worker)."""
    found: dict[str, str] = {}
    for inv, trace in _INIT_VIOLATION_RE.findall(log) + _VIOLATION_RE.findall(log):
        found.setdefault(inv, trace.rstrip())
    return found


def _run_tlc(
    spec_dir: Path, module: str, cfg: str, jar: Path, workers: int
) -> tuple[str, str]:
    # No -continue: it prints a trace per violating state (slow) and still reports only
    # the first violated invariant of each state; run_spec reruns over the rest instead.
    cmd = [
        "java",
        "-XX:+UseParallelGC",
        "-cp",
        str(jar),
        "tlc2.TLC",
        "-deadlock",
        "-workers",
        str(workers),
        "-cleanup",
        "-metadir",
        str(spec_dir / "states"),
        "-config",
        cfg,
        module,
    ]
    # A timeout is no verdict (run_spec reports it), not a traceback.
    try:
        proc = subprocess.run(
            cmd,
            cwd=spec_dir,
            capture_output=True,
            text=True,
            timeout=_TLC_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return "", f"TLC timed out after {_TLC_TIMEOUT}s"
    return proc.stdout, proc.stderr


_INVARIANT_LINE = re.compile(r"^INVARIANTS?\b(.*)$", re.M)
_RERUN_CFG = "_unreported.cfg"


def _without_reported(spec_dir: Path, cfg: str, reported: set[str]) -> str | None:
    """Write *cfg* minus the *reported* invariants; None if it had none of them."""
    text = (spec_dir / cfg).read_text()
    names = [n for line in _INVARIANT_LINE.findall(text) for n in line.split()]
    left = [n for n in names if n not in reported]
    if len(left) == len(names):
        return None
    body = _INVARIANT_LINE.sub("", text).rstrip()
    (spec_dir / _RERUN_CFG).write_text(
        body + (f"\nINVARIANT {' '.join(left)}\n" if left else "\n")
    )
    return _RERUN_CFG


def run_spec(
    spec_dir: Path, module: str, jar: Path, cfg: str = "", workers: int = 1
) -> CheckResult:
    """TLC over a written ``<module>.tla`` (+ cfg) in *spec_dir*.

    TLC stops at a violation and names only the first violated invariant of the state,
    so the run repeats over the invariants not yet reported until one finishes clean:
    any invariant still violated is then violated at a state that breaks one of the
    remaining invariants, so it gets reported. Completed only on that final clean
    finish over at least one state: an undefined invariant, a parse or evaluation
    error or an empty Init is no verdict, never "clean".
    """
    cfg = cfg or f"{module}.cfg"
    violations: dict[str, str] = {}
    log = ""
    while True:
        log, err = _run_tlc(spec_dir, module, cfg, jar, workers)
        new = {k: v for k, v in _violations(log).items() if k not in violations}
        violations.update(new)
        rerun = _without_reported(spec_dir, cfg, set(violations)) if new else None
        if rerun is None:
            break
        cfg = rerun

    found = _STATES_RE.findall(log)
    states = int(found[-1]) if found else 0
    if _DONE in log and states > 0:
        return CheckResult(True, violations, states)
    hit = _TEMPORAL_RE.search(log)
    if hit and states > 0:
        violations[hit.group(1) or _TEMPORAL] = log[hit.start() :]
        return CheckResult(True, violations, states)

    violations[_NO_VERDICT] = "TLC error (no verdict):\n" + (log + err)[-4000:]
    return CheckResult(False, violations, states)


def check(model: Model, out: Path, jar: Path, bounds: Bounds) -> CheckResult:
    """Run TLC over every invariant; collect each violated one's trace."""
    write(model, out, bounds)
    res = run_spec(out, model.name, jar)
    if _TEMPORAL in res.violations:
        trace = res.violations.pop(_TEMPORAL)
        for p in model.properties:
            res.violations[p] = trace
    if res.completed:
        return res

    # A parse or runtime error is no verdict: never report an unviolated invariant as ok.
    error = res.violations.pop(_NO_VERDICT)
    for inv in [*model.invariants, *model.properties]:
        res.violations.setdefault(inv, error)
    return res


def _summarize(trace: str) -> str:
    """One line per state: the step taken and what it changed."""
    lines = []
    for chunk in re.split(r"\nState \d+: ", trace):
        flat = " ".join(chunk.split())
        if "w = " in flat:
            lines.append("  " + flat[flat.find("w = ") + 4 :][:400])
    return "\n".join(lines)


def _report(model: Model, res: CheckResult, bounds: Bounds) -> None:
    print(f"[*] {model.name}: {res.states} states, bounds calls={bounds.max_calls}")
    for inv in [*model.invariants, *model.properties]:
        print(f"  {'FAIL' if inv in res.violations else 'ok  '} {inv}")
    for inv, trace in res.violations.items():
        print(f"\n[{inv}] counterexample:\n{_summarize(trace) or trace}")


# ── CLI ────────────────────────────────────────────────────────────


def _bound(text: str) -> int:
    """A bound >= 1: 0 makes the state space vacuous and every invariant a false "ok"."""
    n = int(text)
    if n < 1:
        raise argparse.ArgumentTypeError(f"must be >= 1, got {n}")
    return n


def _resolve(target: str) -> type:
    spec = MACHINES.get(target, target)
    if ":" not in spec:
        raise ExtractError(
            f"unknown machine {target!r}; known: {sorted(MACHINES)} or module:Class"
        )
    mod, _, name = spec.partition(":")
    try:
        return getattr(importlib.import_module(mod), name)
    except (ImportError, AttributeError) as e:
        raise ExtractError(f"cannot resolve {target!r}: {e}") from e


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("machine", nargs="?", help="a name in MACHINES or module:Class")
    ap.add_argument(
        "--list", action="store_true", help="list the machines registered above"
    )
    ap.add_argument(
        "--out", type=Path, help="output dir (default formal/tla/_out/<machine>/)"
    )
    ap.add_argument("--check", action="store_true", help="run TLC on every invariant")
    ap.add_argument(
        "--jar", type=Path, default=None, help="tla2tools.jar (default: search)"
    )
    ap.add_argument("--workers", type=_bound, default=1, help="TLC worker threads")
    ap.add_argument("--max-calls", type=_bound, default=Bounds.max_calls)
    ap.add_argument("--max-int", type=_bound, default=Bounds.max_int)
    ap.add_argument("--max-handles", type=_bound, default=Bounds.max_handles)
    args = ap.parse_args(argv)
    if args.list:
        for name, spec in sorted(MACHINES.items()):
            print(f"{name:24} {spec}")
        return 0
    if args.machine is None:
        ap.error("a machine is required unless --list is given")
    try:
        return _main(args)
    except ViolationError as e:
        print(f"[!] {e}", file=sys.stderr)
        return 1
    except ExtractError as e:
        print(f"[!] {e}", file=sys.stderr)
        return 2


def _main(args: argparse.Namespace) -> int:
    out = args.out or _ROOT / "formal" / "tla" / "_out" / args.machine.replace(":", "_")
    bounds = Bounds(
        args.max_calls,
        args.max_int,
        args.max_handles,
        _str_domain(_resolve(args.machine)),
    )
    model = extract(_resolve(args.machine))
    for h in model.havoc:
        print(f"[havoc] {h}")
    if not args.check:
        write(model, out, bounds)
        print(f"[*] wrote {out}/{model.name}.tla")
        return 0
    jar = args.jar or find_jar()
    if jar is None:
        print(
            "[!] tla2tools.jar or java missing: see SKILL.md (formal verification)",
            file=sys.stderr,
        )
        return 2
    res = check(model, out, jar, bounds)
    _report(model, res, bounds)
    if not res.completed:
        return 2
    return 1 if res.violations else 0


def _str_domain(cls: type) -> tuple[str, ...]:
    """Strings a havoc STR store may take: every short literal in the class + "None"."""
    try:
        lines, _ = inspect.getsourcelines(cls)
    except OSError:
        return ("", "None")
    tree = ast.parse(textwrap.dedent("".join(lines)))
    lits = {
        n.value
        for n in ast.walk(tree)
        if isinstance(n, ast.Constant)
        and isinstance(n.value, str)
        and _SHORT_STR.fullmatch(n.value)
    }
    return tuple(sorted(lits | {"None", ""}))


if __name__ == "__main__":
    sys.exit(main())
