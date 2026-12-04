"""White-box measurement of the Python original while its calls run.

The original is the oracle, so its structure is measured while the recorded calls run on it.
For each ported function (`module:qualname`) this module

1. builds a control-flow graph from the AST, one node per statement (an `if`, `while` or
   `for` header is one node, `try` and `with` are one node each), plus ENTRY and EXIT;
2. computes McCabe's cyclomatic complexity V = E - N + 2 and a basis set of V linearly
   independent entry-to-exit paths (full path coverage is infinite once a loop can run any
   number of times, so the measure is the basis set, not every path);
3. finds every decision (the test of an `if`, `while`, `assert` or conditional expression, a
   comprehension filter, and any other `and`/`or` expression) and its atomic conditions;
4. lists the def-use pairs of local variables (c-uses, and p-uses on each branch edge);
5. compiles an instrumented copy of the function and swaps it in by replacing the function's
   `__code__`, so every reference to the function (recursion, aliases, decorators) runs it.

The instrumented code records, per call: the statement nodes in the order they ran, each
decision's condition values (None where short-circuit skipped one) and outcome. Loop
iteration counts, edges, basis paths and def-use pairs are derived from that trace.

Results do not change: probes only append to a list and return the value they wrap. Two
things are visible to code that looks for them, and are listed so nobody is surprised: a local
variable `_pgc_r` in `locals()`, and one extra `bool()` call on each atomic condition and
decision value (wrapped, so a value whose truth cannot be taken records None). Async functions
and functions nested in other functions are not instrumented; they are listed as such.
"""

from __future__ import annotations

import ast
import importlib
import inspect
import itertools
import sys
import textwrap
import threading
import types
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Any

ENTRY = 0
EXIT = 1
RUNTIME_NAME = "_pgc_rt"
RUN_NAME = "_pgc_r"
PATH_ENUM_CAP = 20000

Tree = tuple[Any, ...]  # ("leaf", k) | ("and", [trees]) | ("or", [trees]) | ("not", tree)


# --- the static model -------------------------------------------------------------------------

@dataclass
class Node:
    nid: int
    line: int
    kind: str  # entry | exit | stmt | if | while | for | try | with | match | return | ...
    text: str = ""
    uses: set[str] = field(default_factory=set)
    defs: set[str] = field(default_factory=set)
    decision: bool = False  # its uses are p-uses (an if or while test)


@dataclass
class Decision:
    did: int
    line: int
    text: str
    tree: Tree
    conditions: list[str]  # source text of each atomic condition, in evaluation order


@dataclass
class Loop:
    header: int  # node id of the while/for header
    line: int
    kind: str
    body_first: int
    members: set[int]  # header and every node of the body
    const_true: bool = False  # `while True:` and the like: zero iterations is infeasible


@dataclass
class FunctionModel:
    target: str
    qualname: str
    file: str
    first_line: int  # first line of the body
    last_line: int
    nodes: dict[int, Node]
    edges: set[tuple[int, int]]
    decisions: list[Decision]
    loops: list[Loop]
    handlers: dict[int, list[int]]  # try node -> first node of each handler
    dead: list[int]  # statement nodes that no path from ENTRY reaches
    params: list[str]

    @property
    def complexity(self) -> int:
        return len(self.edges) - len(self.nodes) + 2

    def succ(self, n: int) -> list[int]:
        return sorted(b for a, b in self.edges if a == n)


class _Builder:
    """AST to CFG. `node_of` maps id(statement) to its node id, for the instrumenter."""

    def __init__(self, src_lines: Sequence[str]) -> None:
        self.lines = src_lines
        self.nodes: dict[int, Node] = {ENTRY: Node(ENTRY, 0, "entry"), EXIT: Node(EXIT, 0, "exit")}
        self.edges: set[tuple[int, int]] = set()
        self.node_of: dict[int, int] = {}
        self.loops: list[Loop] = []
        self.handlers: dict[int, list[int]] = {}
        self._next = 2

    def new(self, s: ast.stmt, kind: str) -> int:
        nid = self._next
        self._next += 1
        line = s.lineno
        text = self.lines[line - 1].strip() if 0 < line <= len(self.lines) else ""
        self.nodes[nid] = Node(nid, line, kind, text)
        self.node_of[id(s)] = nid
        return nid

    def edge(self, a: int, b: int) -> None:
        self.edges.add((a, b))

    def block(self, stmts: Sequence[ast.stmt], follow: int, ctx: _Ctx) -> int:
        nxt = follow
        for s in reversed(stmts):
            if isinstance(s, ast.Global | ast.Nonlocal):
                continue
            nxt = self.stmt(s, nxt, ctx)
        return nxt

    def stmt(self, s: ast.stmt, nxt: int, ctx: _Ctx) -> int:
        if isinstance(s, ast.If):
            n = self.new(s, "if")
            self.edge(n, self.block(s.body, nxt, ctx))
            self.edge(n, self.block(s.orelse, nxt, ctx))
            return n
        if isinstance(s, ast.While | ast.For):
            kind = "while" if isinstance(s, ast.While) else "for"
            h = self.new(s, kind)
            before = set(self.nodes)
            inner = _Ctx(brk=nxt, cont=h, handlers=ctx.handlers)
            first = self.block(s.body, h, inner)
            members = (set(self.nodes) - before) | {h}
            self.edge(h, first)
            self.edge(h, self.block(s.orelse, nxt, ctx))
            const = (isinstance(s, ast.While) and isinstance(s.test, ast.Constant)
                     and bool(s.test.value))
            self.loops.append(Loop(h, s.lineno, kind, first, members, const))
            return h
        if isinstance(s, ast.Return):
            n = self.new(s, "return")
            self.edge(n, EXIT)
            return n
        if isinstance(s, ast.Raise):
            n = self.new(s, "raise")
            for t in ctx.handlers or [EXIT]:
                self.edge(n, t)
            return n
        if isinstance(s, ast.Break):
            n = self.new(s, "break")
            self.edge(n, ctx.brk if ctx.brk is not None else EXIT)
            return n
        if isinstance(s, ast.Continue):
            n = self.new(s, "continue")
            self.edge(n, ctx.cont if ctx.cont is not None else EXIT)
            return n
        if isinstance(s, ast.Try | ast.TryStar):
            t = self.new(s, "try")
            after = self.block(s.finalbody, nxt, ctx)
            firsts = [self.block(h.body, after, ctx) for h in s.handlers]
            else_first = self.block(s.orelse, after, ctx)
            body_first = self.block(s.body, else_first,
                                    _Ctx(ctx.brk, ctx.cont, firsts or ctx.handlers))
            self.edge(t, body_first)
            for f in firsts:
                self.edge(t, f)
            self.handlers[t] = firsts
            return t
        if isinstance(s, ast.With):
            n = self.new(s, "with")
            self.edge(n, self.block(s.body, nxt, ctx))
            return n
        if isinstance(s, ast.Match):
            n = self.new(s, "match")
            wildcard = False
            for case in s.cases:
                self.edge(n, self.block(case.body, nxt, ctx))
                if (isinstance(case.pattern, ast.MatchAs) and case.pattern.pattern is None
                        and case.guard is None):
                    wildcard = True
            if not wildcard:
                self.edge(n, nxt)
            return n
        n = self.new(s, "stmt")
        self.edge(n, nxt)
        return n


@dataclass
class _Ctx:
    brk: int | None = None
    cont: int | None = None
    handlers: list[int] = field(default_factory=list)


def _is_docstring(s: ast.stmt) -> bool:
    return (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant)
            and isinstance(s.value.value, str))


def _body_of(fn: ast.FunctionDef) -> list[ast.stmt]:
    body = list(fn.body)
    return body[1:] if body and _is_docstring(body[0]) else body


def find_def(tree: ast.Module, qualname: str) -> tuple[ast.FunctionDef, list[ast.ClassDef]]:
    """The `def` named by `qualname` (`fn` or `Class.method`), and the classes around it."""
    scope: list[ast.stmt] = list(tree.body)
    classes: list[ast.ClassDef] = []
    parts = qualname.split(".")
    for i, part in enumerate(parts):
        last = i == len(parts) - 1
        found: ast.stmt | None = None
        for s in scope:
            kinds = (ast.FunctionDef, ast.AsyncFunctionDef) if last else (ast.ClassDef,)
            if isinstance(s, kinds) and getattr(s, "name", None) == part:
                found = s
        if found is None:
            raise LookupError(f"{qualname}: no definition of {part!r} found in the source")
        if last:
            if isinstance(found, ast.AsyncFunctionDef):
                raise LookupError(f"{qualname}: async functions are not instrumented")
            assert isinstance(found, ast.FunctionDef)
            return found, classes
        assert isinstance(found, ast.ClassDef)
        classes.append(found)
        scope = list(found.body)
    raise LookupError(qualname)


# --- names: defs and uses per node -------------------------------------------------------------

def _store_names(target: ast.AST) -> set[str]:
    return {n.id for n in ast.walk(target) if isinstance(n, ast.Name)
            and isinstance(n.ctx, ast.Store)}


def _load_names(exprs: Iterable[ast.AST | None]) -> set[str]:
    """Names read by `exprs`, not counting names bound inside comprehensions or lambdas."""
    out: set[str] = set()

    def walk(e: ast.AST, bound: frozenset[str]) -> None:
        if isinstance(e, ast.ListComp | ast.SetComp | ast.GeneratorExp | ast.DictComp):
            b = set(bound)
            for g in e.generators:
                walk(g.iter, frozenset(b))
                b |= _store_names(g.target)
                for cond in g.ifs:
                    walk(cond, frozenset(b))
            elts = [e.key, e.value] if isinstance(e, ast.DictComp) else [e.elt]
            for x in elts:
                walk(x, frozenset(b))
            return
        if isinstance(e, ast.Lambda):
            a = e.args
            names = {x.arg for x in [*a.posonlyargs, *a.args, *a.kwonlyargs]}
            names |= {x.arg for x in (a.vararg, a.kwarg) if x is not None}
            walk(e.body, bound | names)
            return
        if isinstance(e, ast.Name) and isinstance(e.ctx, ast.Load) and e.id not in bound:
            out.add(e.id)
            return
        for child in ast.iter_child_nodes(e):
            walk(child, bound)

    for e in exprs:
        if e is not None:
            walk(e, frozenset())
    return out


def _header_exprs(s: ast.stmt) -> tuple[list[ast.AST | None], set[str]]:
    """The expressions a statement's own node evaluates (not its nested bodies), and the
    names it binds."""
    if isinstance(s, ast.If | ast.While):
        return [s.test], set()
    if isinstance(s, ast.For):
        return [s.iter], _store_names(s.target)
    if isinstance(s, ast.With):
        exprs: list[ast.AST | None] = [i.context_expr for i in s.items]
        binds: set[str] = set()
        for i in s.items:
            if i.optional_vars is not None:
                binds |= _store_names(i.optional_vars)
        return exprs, binds
    if isinstance(s, ast.Try | ast.TryStar):
        return [], set()
    if isinstance(s, ast.Match):
        return [s.subject], set()
    if isinstance(s, ast.Assign):
        binds = set()
        for t in s.targets:
            binds |= _store_names(t)
        loads = [s.value] + [x for t in s.targets for x in ast.walk(t)
                             if isinstance(x, ast.Subscript | ast.Attribute)]
        return list(loads), binds
    if isinstance(s, ast.AugAssign):
        loads2: list[ast.AST | None] = [s.value]
        if isinstance(s.target, ast.Name):
            loads2.append(ast.Name(id=s.target.id, ctx=ast.Load()))
            return loads2, {s.target.id}
        return [*loads2, s.target], set()
    if isinstance(s, ast.AnnAssign):
        return [s.value], _store_names(s.target) if s.value is not None else set()
    if isinstance(s, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
        return list(s.decorator_list), {s.name}
    if isinstance(s, ast.Import | ast.ImportFrom):
        return [], {(a.asname or a.name).split(".")[0] for a in s.names}
    if isinstance(s, ast.Delete):
        return [x for t in s.targets for x in ast.iter_child_nodes(t)], set()
    return [s], set()


def _local_names(fn: ast.FunctionDef) -> set[str]:
    """Python's rule: a name bound anywhere in the function (not nested scopes) is local,
    unless declared global or nonlocal."""
    declared: set[str] = set()
    bound: set[str] = set()
    a = fn.args
    params = {x.arg for x in [*a.posonlyargs, *a.args, *a.kwonlyargs]}
    params |= {x.arg for x in (a.vararg, a.kwarg) if x is not None}

    def walk(n: ast.AST) -> None:
        for child in ast.iter_child_nodes(n):
            if isinstance(child, ast.Global | ast.Nonlocal):
                declared.update(child.names)
            elif isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                bound.add(child.name)
                continue
            elif isinstance(child, ast.Lambda | ast.ListComp | ast.SetComp | ast.GeneratorExp
                            | ast.DictComp):
                continue
            elif isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store | ast.Del):
                bound.add(child.id)
            elif isinstance(child, ast.ExceptHandler) and child.name:
                bound.add(child.name)
            elif isinstance(child, ast.alias):
                bound.add((child.asname or child.name).split(".")[0])
            walk(child)

    for s in fn.body:
        walk(s)
    return (bound | params) - declared


# --- decisions ---------------------------------------------------------------------------------

def _tree_of(e: ast.expr, leaves: list[ast.expr]) -> Tree:
    if isinstance(e, ast.BoolOp):
        op = "and" if isinstance(e.op, ast.And) else "or"
        return (op, [_tree_of(v, leaves) for v in e.values])
    if isinstance(e, ast.UnaryOp) and isinstance(e.op, ast.Not):
        return ("not", _tree_of(e.operand, leaves))
    leaves.append(e)
    return ("leaf", len(leaves) - 1)


def evaluate(tree: Tree, values: Sequence[bool | None]) -> bool | None:
    """Kleene three-valued truth of `tree` under `values` (None: unknown)."""
    kind = tree[0]
    if kind == "leaf":
        leaf: bool | None = values[tree[1]]
        return leaf
    if kind == "not":
        v = evaluate(tree[1], values)
        return None if v is None else not v
    parts = [evaluate(t, values) for t in tree[1]]
    if kind == "and":
        if any(p is False for p in parts):
            return False
        return None if any(p is None for p in parts) else True
    if any(p is True for p in parts):
        return True
    return None if any(p is None for p in parts) else False


def short_circuit(tree: Tree, values: Sequence[bool], n: int) -> tuple[bool | None, ...]:
    """The condition vector Python's evaluation of `tree` records under full assignment
    `values`: None for each condition short-circuiting skips."""
    seen: list[bool | None] = [None] * n

    def ev(t: Tree) -> bool:
        if t[0] == "leaf":
            value: bool = values[t[1]]
            seen[t[1]] = value
            return value
        if t[0] == "not":
            return not ev(t[1])
        for sub in t[1]:
            v = ev(sub)
            if t[0] == "and" and not v:
                return False
            if t[0] == "or" and v:
                return True
        return bool(t[0] == "and")

    ev(tree)
    return tuple(seen)


class _Rewriter(ast.NodeTransformer):
    """Wraps decisions and their conditions in probe calls on `_pgc_r`."""

    def __init__(self, model: _ModelState, line_text: Callable[[int], str]) -> None:
        self.m = model
        self.text = line_text

    def _probe(self, method: str, *args: ast.expr) -> ast.Call:
        return ast.Call(func=ast.Attribute(value=ast.Name(id=RUN_NAME, ctx=ast.Load()),
                                           attr=method, ctx=ast.Load()),
                        args=list(args), keywords=[])

    def decision(self, e: ast.expr) -> ast.expr:
        leaves: list[ast.expr] = []
        tree = _tree_of(e, leaves)
        did = len(self.m.decisions)
        conds = [ast.unparse(x) for x in leaves]
        self.m.decisions.append(Decision(did, e.lineno, ast.unparse(e), tree, conds))
        new_leaves = {id(x): self._probe("c", ast.Constant(did), ast.Constant(k),
                                         self.visit(x))
                      for k, x in enumerate(leaves)}

        def rebuild(x: ast.expr) -> ast.expr:
            if id(x) in new_leaves:
                return new_leaves[id(x)]
            if isinstance(x, ast.BoolOp):
                return ast.BoolOp(op=x.op, values=[rebuild(v) for v in x.values])
            if isinstance(x, ast.UnaryOp) and isinstance(x.op, ast.Not):
                return ast.UnaryOp(op=x.op, operand=rebuild(x.operand))
            return x

        out = self._probe("d", ast.Constant(did), rebuild(e))
        return ast.copy_location(out, e)

    def visit_BoolOp(self, node: ast.BoolOp) -> ast.expr:
        return self.decision(node)

    def visit_IfExp(self, node: ast.IfExp) -> ast.expr:
        return ast.IfExp(test=self.decision(node.test), body=self.visit(node.body),
                         orelse=self.visit(node.orelse))

    def visit_comprehension(self, node: ast.comprehension) -> ast.comprehension:
        return ast.comprehension(target=node.target, iter=self.visit(node.iter),
                                 ifs=[self.decision(c) for c in node.ifs],
                                 is_async=node.is_async)

    def visit_Lambda(self, node: ast.Lambda) -> ast.Lambda:
        return node  # a lambda's body is another function; not measured

    def visit_FunctionDef(self, node: ast.FunctionDef) -> ast.FunctionDef:
        return node

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> ast.AsyncFunctionDef:
        return node

    def visit_ClassDef(self, node: ast.ClassDef) -> ast.ClassDef:
        return node


@dataclass
class _ModelState:
    decisions: list[Decision] = field(default_factory=list)


def _probe_stmt(method: str, nid: int, line: int) -> ast.stmt:
    call = ast.Call(func=ast.Attribute(value=ast.Name(id=RUN_NAME, ctx=ast.Load()),
                                       attr=method, ctx=ast.Load()),
                    args=[ast.Constant(nid)], keywords=[])
    s = ast.Expr(value=call)
    s.lineno = s.end_lineno = line
    s.col_offset = s.end_col_offset = 0
    return s


class _Instrumenter:
    def __init__(self, b: _Builder, rw: _Rewriter) -> None:
        self.b, self.rw = b, rw

    def body(self, stmts: Sequence[ast.stmt]) -> list[ast.stmt]:
        out: list[ast.stmt] = []
        for s in stmts:
            nid = self.b.node_of.get(id(s))
            if nid is not None and not isinstance(s, ast.While | ast.For):
                out.append(_probe_stmt("n", nid, s.lineno))
            out.append(self.stmt(s, nid))
        return out or [ast.Pass()]

    def stmt(self, s: ast.stmt, nid: int | None) -> ast.stmt:
        rw = self.rw
        if isinstance(s, ast.If):
            s.test = rw.decision(s.test)
            s.body = self.body(s.body)
            s.orelse = self.body(s.orelse) if s.orelse else []
        elif isinstance(s, ast.While):
            assert nid is not None
            header = rw._probe("h", ast.Constant(nid))
            s.test = ast.BoolOp(op=ast.And(), values=[header, rw.decision(s.test)])
            s.body = self.body(s.body)
            s.orelse = self.body(s.orelse) if s.orelse else []
        elif isinstance(s, ast.For):
            assert nid is not None
            s.iter = rw._probe("loop", ast.Constant(nid), rw.visit(s.iter))
            s.body = self.body(s.body)
            s.orelse = self.body(s.orelse) if s.orelse else []
        elif isinstance(s, ast.Try | ast.TryStar):
            s.body = self.body(s.body)
            for h in s.handlers:
                h.body = self.body(h.body)
            s.orelse = self.body(s.orelse) if s.orelse else []
            s.finalbody = self.body(s.finalbody) if s.finalbody else []
        elif isinstance(s, ast.With):
            s.items = [ast.withitem(context_expr=rw.visit(i.context_expr),
                                    optional_vars=i.optional_vars) for i in s.items]
            s.body = self.body(s.body)
        elif isinstance(s, ast.Match):
            s.subject = rw.visit(s.subject)
            for case in s.cases:
                case.body = self.body(case.body)
        elif isinstance(s, ast.Assert):
            s.test = rw.decision(s.test)
            if s.msg is not None:
                s.msg = rw.visit(s.msg)
        elif isinstance(s, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            pass  # a nested definition: its body is another function
        else:
            new = rw.visit(s)
            assert isinstance(new, ast.stmt)
            return new
        return s


def analyze(source: str, qualname: str, *, target: str = "", file: str = "",
            instrument: bool = False, fid: int = 0
            ) -> tuple[FunctionModel, ast.Module | None]:
    """The static model of `qualname` in `source`, and with `instrument`, a module whose
    only function is the instrumented copy (nested in its classes, decorators removed)."""
    tree = ast.parse(source)
    fn, classes = find_def(tree, qualname)
    lines = source.splitlines()
    b = _Builder(lines)
    body = _body_of(fn)
    first = b.block(body, EXIT, _Ctx())
    b.edge(ENTRY, first)
    locals_ = _local_names(fn)
    a = fn.args
    params = [x.arg for x in [*a.posonlyargs, *a.args, *a.kwonlyargs]]
    params += [x.arg for x in (a.vararg, a.kwarg) if x is not None]
    # defs and uses per node
    stmt_of: dict[int, ast.stmt] = {}
    for s in ast.walk(fn):
        if isinstance(s, ast.stmt) and id(s) in b.node_of:
            stmt_of[b.node_of[id(s)]] = s
    for nid, s in stmt_of.items():
        exprs, binds = _header_exprs(s)
        node = b.nodes[nid]
        node.uses = _load_names(exprs) & locals_
        node.defs = binds & locals_
        node.decision = isinstance(s, ast.If | ast.While)
    for s in ast.walk(fn):  # `except E as name` binds at the handler's first node
        if isinstance(s, ast.Try | ast.TryStar):
            t = b.node_of.get(id(s))
            for h, f in zip(s.handlers, b.handlers.get(t, []) if t else [], strict=False):
                if h.name and f in b.nodes and h.name in locals_:
                    b.nodes[f].defs.add(h.name)
    b.nodes[ENTRY].defs = set(params) & locals_
    # prune what ENTRY cannot reach (code after return, and the like)
    reach = {ENTRY}
    todo = [ENTRY]
    while todo:
        n = todo.pop()
        for x, y in b.edges:
            if x == n and y not in reach:
                reach.add(y)
                todo.append(y)
    reach.add(EXIT)
    dead = sorted(n for n in b.nodes if n not in reach)
    nodes = {n: v for n, v in b.nodes.items() if n in reach}
    edges = {(x, y) for x, y in b.edges if x in reach and y in reach}
    loops = [lp for lp in b.loops if lp.header in reach]
    for lp in loops:
        lp.members &= reach
    last = fn.end_lineno or fn.lineno
    model = FunctionModel(target=target or qualname, qualname=qualname, file=file,
                          first_line=body[0].lineno if body else fn.lineno, last_line=last,
                          nodes=nodes, edges=edges, decisions=[], loops=loops,
                          handlers=b.handlers, dead=dead, params=params)
    state = _ModelState()
    rw = _Rewriter(state, lambda n: lines[n - 1] if 0 < n <= len(lines) else "")
    if not instrument:
        # decisions are still wanted for the static model: rewrite a throwaway copy
        tmp = ast.parse(source)
        fn2, _ = find_def(tmp, qualname)
        b2 = _Builder(lines)
        b2.block(_body_of(fn2), EXIT, _Ctx())
        _Instrumenter(b2, rw).body(_body_of(fn2))
        model.decisions = state.decisions
        return model, None
    ins = _Instrumenter(b, rw)
    new_body = ins.body(body)
    model.decisions = state.decisions
    enter = ast.parse(f"{RUN_NAME} = {RUNTIME_NAME}.enter({fid})").body[0]
    guard = ast.parse(f"try:\n    pass\nexcept BaseException:\n    {RUN_NAME}.raised = True\n"
                      f"    raise").body[0]
    assert isinstance(guard, ast.Try)
    guard.body = new_body
    doc = [fn.body[0]] if fn.body and _is_docstring(fn.body[0]) else []
    fn.body = [*doc, enter, guard]
    fn.decorator_list = []
    wrapped: ast.stmt = fn
    for cls in reversed(classes):
        extra: dict[str, Any] = {"type_params": []} if sys.version_info >= (3, 12) else {}
        wrapped = ast.ClassDef(name=cls.name, bases=[], keywords=[], body=[wrapped],
                               decorator_list=[], **extra)
    futures = [s for s in tree.body if isinstance(s, ast.ImportFrom)
               and s.module == "__future__"]
    mod = ast.Module(body=[*futures, wrapped], type_ignores=[])
    _fix_locations(mod)
    return model, mod


def _fix_locations(tree: ast.AST) -> None:
    """Give new nodes the line of their nearest located parent (ast.fix_missing_locations
    would give them line 1, which would show up in coverage)."""
    def walk(n: ast.AST, line: int) -> None:
        if "lineno" in n._attributes:
            if getattr(n, "lineno", None) is None:
                n.lineno = line  # type: ignore[attr-defined]
                n.end_lineno = line  # type: ignore[attr-defined]
                n.col_offset = 0  # type: ignore[attr-defined]
                n.end_col_offset = 0  # type: ignore[attr-defined]
            line = n.lineno  # type: ignore[attr-defined]
        for c in ast.iter_child_nodes(n):
            walk(c, line)
    walk(tree, 1)
    ast.fix_missing_locations(tree)


# --- the runtime -------------------------------------------------------------------------------

def _truth(v: Any) -> bool | None:
    try:
        return bool(v)
    except Exception:  # a value whose truth cannot be taken (an array, say)
        return None


class Run:
    """One call of one instrumented function."""

    __slots__ = ("fid", "trace", "evals", "pending", "raised", "_n")

    def __init__(self, fid: int, ncond: Sequence[int]) -> None:
        self.fid = fid
        self.trace: list[int] = [ENTRY]
        self.evals: list[tuple[int, tuple[bool | None, ...], bool | None]] = []
        self.pending: dict[int, list[bool | None]] = {}
        self.raised = False
        self._n = ncond

    def n(self, nid: int) -> None:
        self.trace.append(nid)

    def h(self, nid: int) -> bool:
        self.trace.append(nid)
        return True

    def loop(self, nid: int, it: Iterable[Any]) -> Iterator[Any]:
        self.trace.append(nid)
        for v in it:
            yield v
            self.trace.append(nid)

    def c(self, did: int, k: int, v: Any) -> Any:
        vec = self.pending.get(did)
        if vec is None or k == 0:  # the first condition always runs first
            vec = [None] * self._n[did]
            self.pending[did] = vec
        vec[k] = _truth(v)
        return v

    def d(self, did: int, v: Any) -> Any:
        vec = self.pending.pop(did, None) or [None] * self._n[did]
        self.evals.append((did, tuple(vec), _truth(v)))
        return v


class Runtime:
    def __init__(self) -> None:
        self.ncond: dict[int, list[int]] = {}
        self.runs: dict[int, list[Run]] = {}
        self._lock = threading.Lock()

    def enter(self, fid: int) -> Run:
        r = Run(fid, self.ncond[fid])
        with self._lock:
            self.runs.setdefault(fid, []).append(r)
        return r


def _find_code(code: types.CodeType, name: str) -> types.CodeType | None:
    for c in code.co_consts:
        if isinstance(c, types.CodeType):
            if c.co_name == name and c.co_qualname.split(".")[-1] == name:
                return c
            found = _find_code(c, name)
            if found is not None:
                return found
    return None


def _function_of(target: str) -> tuple[types.ModuleType, Any]:
    module_name, _, qual = target.partition(":")
    module = importlib.import_module(module_name)
    owner: Any = module
    *parents, name = qual.split(".")
    for p in parents:
        owner = getattr(owner, p)
    raw = vars(owner).get(name) if isinstance(owner, type) else getattr(owner, name)
    if isinstance(raw, classmethod | staticmethod):
        raw = raw.__func__
    fn = inspect.unwrap(raw) if callable(raw) else raw
    return module, fn


class Instrumenter:
    """Swap instrumented code into `targets` inside the `with` block; restore after.

    `skipped` lists each target that could not be instrumented, with the reason."""

    def __init__(self, targets: Sequence[str]) -> None:
        self.targets = list(targets)
        self.runtime = Runtime()
        self.models: dict[int, FunctionModel] = {}
        self.skipped: dict[str, str] = {}
        self._saved: list[tuple[Any, types.CodeType]] = []
        self._scopes: list[dict[str, Any]] = []

    def __enter__(self) -> Instrumenter:
        for fid, target in enumerate(self.targets):
            try:
                self._one(fid, target)
            except (LookupError, OSError, TypeError, ValueError, SyntaxError) as exc:
                self.skipped[target] = str(exc)
        return self

    def _one(self, fid: int, target: str) -> None:
        _module, fn = _function_of(target)
        if not isinstance(fn, types.FunctionType):
            raise TypeError(f"{target}: not a Python function")
        if fn.__code__.co_flags & (inspect.CO_COROUTINE | inspect.CO_ASYNC_GENERATOR):
            raise TypeError(f"{target}: async functions are not instrumented")
        file = inspect.getsourcefile(fn) or ""
        source = Path(file).read_text(encoding="utf-8")
        qual = target.partition(":")[2]
        model, mod = analyze(source, qual, target=target, file=file, instrument=True,
                             fid=fid)
        assert mod is not None
        code = compile(mod, file, "exec", dont_inherit=True)
        new = _find_code(code, qual.split(".")[-1])
        if new is None:
            raise LookupError(f"{target}: instrumented code not found")
        if len(new.co_freevars) != len(fn.__code__.co_freevars):
            raise ValueError(f"{target}: its closure differs once compiled alone")
        self.runtime.ncond[fid] = [len(d.conditions) for d in model.decisions]
        self.models[fid] = model
        # The new code runs with the function's own globals: those of the module that
        # defines it, which differs from `module` when a package re-exports it.
        scope = fn.__globals__
        if RUNTIME_NAME not in scope:
            scope[RUNTIME_NAME] = self.runtime
            self._scopes.append(scope)
        self._saved.append((fn, fn.__code__))
        fn.__code__ = new

    def __exit__(self, *exc: object) -> None:
        for fn, code in reversed(self._saved):
            fn.__code__ = code
        for scope in self._scopes:
            scope.pop(RUNTIME_NAME, None)
        self._saved.clear()
        self._scopes.clear()

    def measure(self) -> dict[str, FunctionMeasure]:
        return {m.target: measure(m, self.runtime.runs.get(fid, []))
                for fid, m in self.models.items()}


# --- measures ----------------------------------------------------------------------------------

def _transitions(m: FunctionModel, run: Run) -> tuple[list[tuple[int, int]], bool]:
    """The CFG edges a run took, and whether every step was an edge of the model."""
    trace = list(run.trace)
    # a call that raised ends at EXIT only when its last statement was a `raise` that the
    # model sends there; any other exception leaves the modelled graph
    raised_out = run.raised and (trace[-1], EXIT) in m.edges and \
        m.nodes[trace[-1]].kind == "raise"
    if not run.raised or raised_out:
        trace.append(EXIT)
    out: list[tuple[int, int]] = []
    exact = True
    for a, b in itertools.pairwise(trace):
        if (a, b) in m.edges:
            out.append((a, b))
            continue
        # a jump from inside a try body to a handler is modelled as try -> handler
        hop = next(((t, b) for t, firsts in m.handlers.items() if b in firsts
                    and (t, b) in m.edges), None)
        if hop is not None:
            out.append(hop)
        else:
            exact = False
    return out, exact and (not run.raised or raised_out)


def _rank_add(basis: list[list[Fraction]], pivots: list[int], vec: Sequence[int]) -> bool:
    """Add `vec` to the row-reduced `basis` when it is independent of it."""
    v = [Fraction(x) for x in vec]
    for row, p in zip(basis, pivots, strict=True):
        if v[p]:
            f = v[p] / row[p]
            v = [a - f * b for a, b in zip(v, row, strict=True)]
    for i, x in enumerate(v):
        if x:
            basis.append(v)
            pivots.append(i)
            return True
    return False


def enumerate_paths(m: FunctionModel, cap: int = PATH_ENUM_CAP) -> Iterator[list[int]]:
    """Entry-to-exit paths using each edge at most once (so each loop is taken at most once
    per path), shortest first by construction order; at most `cap` of them."""
    succ = {n: m.succ(n) for n in m.nodes}
    count = 0
    stack: list[tuple[int, list[int], frozenset[tuple[int, int]]]] = [
        (ENTRY, [ENTRY], frozenset())]
    while stack and count < cap:
        n, path, used = stack.pop()
        if n == EXIT:
            count += 1
            yield path
            continue
        for s in reversed(succ[n]):
            if (n, s) not in used:
                stack.append((s, [*path, s], used | {(n, s)}))


@dataclass
class FunctionMeasure:
    target: str
    calls: int = 0
    unmapped_calls: int = 0  # calls whose trace left the modelled CFG (an exception, finally)
    complexity: int = 0
    basis: list[dict[str, Any]] = field(default_factory=list)
    basis_hit: int = 0
    conditions: list[dict[str, Any]] = field(default_factory=list)
    mcc: list[dict[str, Any]] = field(default_factory=list)
    loops: list[dict[str, Any]] = field(default_factory=list)
    pairs: list[dict[str, Any]] = field(default_factory=list)
    defs: list[dict[str, Any]] = field(default_factory=list)


def _path_lines(m: FunctionModel, path: Sequence[int]) -> str:
    out = []
    for n in path:
        node = m.nodes[n]
        out.append("entry" if n == ENTRY else "exit" if n == EXIT else f"L{node.line}")
    return " -> ".join(out)


def basis_paths(m: FunctionModel, taken: Sequence[Sequence[tuple[int, int]]]
                ) -> tuple[list[dict[str, Any]], int]:
    """A basis set of V paths: first the independent paths the runs took, then enumerated
    paths to complete it. Returns the set and how many of it were taken."""
    index = {e: i for i, e in enumerate(sorted(m.edges))}
    rows: list[list[Fraction]] = []
    pivots: list[int] = []
    out: list[dict[str, Any]] = []
    v = m.complexity

    def vec(edges: Iterable[tuple[int, int]]) -> list[int]:
        x = [0] * len(index)
        for e in set(edges):
            x[index[e]] = 1
        return x

    seen: set[tuple[tuple[int, int], ...]] = set()
    for t in taken:
        key = tuple(sorted(set(t)))
        if key in seen or not t or t[0][0] != ENTRY or t[-1][1] != EXIT:
            continue
        seen.add(key)
        if len(out) < v and _rank_add(rows, pivots, vec(t)):
            nodes = [t[0][0]] + [b for _, b in t]
            out.append({"id": f"P{len(out) + 1}", "path": _path_lines(m, _compress(nodes)),
                        "taken": True})
    hit = len(out)
    for p in enumerate_paths(m):
        if len(out) >= v:
            break
        if _rank_add(rows, pivots, vec(itertools.pairwise(p))):
            out.append({"id": f"P{len(out) + 1}", "path": _path_lines(m, p), "taken": False})
    return out, hit


def _compress(nodes: Sequence[int]) -> list[int]:
    """A taken path with each repeated node sequence shown once (loops shown once)."""
    out: list[int] = []
    for n in nodes:
        if n in out:
            out = out[:out.index(n) + 1]
        else:
            out.append(n)
    return out


def mcdc_pairs(tree: Tree, n: int, evals: Iterable[tuple[tuple[bool | None, ...], bool | None]]
               ) -> list[dict[str, Any]]:
    """Per condition: whether it was seen true and false, and an independence pair if one
    exists: unique-cause (every other condition equal, or skipped by short-circuit, in one
    of the two) first, else masking (the other conditions may differ, but the condition is
    shown to decide the outcome in both evaluations by flipping it alone)."""
    rows = list(dict.fromkeys((tuple(v), o) for v, o in evals if o is not None))
    out = []
    for i in range(n):
        values = {v[i] for v, _ in rows if v[i] is not None}
        unique: tuple[Any, Any] | None = None
        masking: tuple[Any, Any] | None = None
        for (v1, o1), (v2, o2) in itertools.combinations(rows, 2):
            if v1[i] is None or v2[i] is None or v1[i] == v2[i] or o1 == o2:
                continue
            others = all(v1[j] == v2[j] or v1[j] is None or v2[j] is None
                         for j in range(n) if j != i)
            if others and unique is None:
                unique = (v1, v2)
            if masking is None and _decides(tree, v1, i) and _decides(tree, v2, i):
                masking = (v1, v2)
        pair = unique or masking
        out.append({
            "index": i, "true": True in values, "false": False in values,
            "kind": "unique-cause" if unique else "masking" if masking else "",
            "pair": [_vec_text(pair[0]), _vec_text(pair[1])] if pair else [],
        })
    return out


def _decides(tree: Tree, vec: Sequence[bool | None], i: int) -> bool:
    """Flipping condition i alone (others as recorded, skipped ones unknown) flips the
    decision, for certain."""
    a = evaluate(tree, vec)
    flipped = list(vec)
    flipped[i] = not vec[i]
    b = evaluate(tree, flipped)
    return a is not None and b is not None and a != b


def _vec_text(v: Sequence[bool | None]) -> str:
    return "".join("-" if x is None else "T" if x else "F" for x in v)


def mcc_combinations(tree: Tree, n: int) -> list[tuple[bool | None, ...]]:
    """Every distinct condition vector Python can produce for `tree`: all 2**n assignments
    seen through short-circuit evaluation."""
    out = {short_circuit(tree, vals, n) for vals in itertools.product((False, True), repeat=n)}
    return sorted(out, key=_vec_text)


def loop_entries(m: FunctionModel, lp: Loop, trace: Sequence[int]) -> list[int]:
    """Iterations per entry of `lp` in one run's trace."""
    counts: list[int] = []
    current: int | None = None
    prev: int | None = None
    for n in trace:
        if n == lp.header and (prev is None or prev not in lp.members):
            if current is not None:
                counts.append(current)
            current = 0
        elif current is not None:
            if prev == lp.header and n == lp.body_first:
                current += 1
            elif n not in lp.members:
                counts.append(current)
                current = None
        prev = n
    if current is not None:
        counts.append(current)
    return counts


def def_use_pairs(m: FunctionModel) -> tuple[set[tuple[str, int, int, int]], set[tuple[str, int]]]:
    """Static def-use pairs (var, def node, use node, branch target or -1 for a c-use),
    reached along a def-clear path; and every def (var, node)."""
    defs = {(v, n) for n, node in m.nodes.items() for v in node.defs}
    gen = {n: {(v, n) for v in node.defs} for n, node in m.nodes.items()}
    kill = {n: {d for d in defs if d[0] in node.defs} for n, node in m.nodes.items()}
    preds: dict[int, list[int]] = {n: [] for n in m.nodes}
    for a, b in m.edges:
        preds[b].append(a)
    inn: dict[int, set[tuple[str, int]]] = {n: set() for n in m.nodes}
    out: dict[int, set[tuple[str, int]]] = {n: set(gen[n]) for n in m.nodes}
    changed = True
    while changed:
        changed = False
        for n in m.nodes:
            i: set[tuple[str, int]] = set()
            for p in preds[n]:
                i |= out[p]
            o = gen[n] | (i - kill[n])
            if i != inn[n] or o != out[n]:
                inn[n], out[n], changed = i, o, True
    pairs: set[tuple[str, int, int, int]] = set()
    for n, node in m.nodes.items():
        for v, d in inn[n]:
            if v in node.uses:
                if node.decision:
                    for s in m.succ(n):
                        pairs.add((v, d, n, s))
                else:
                    pairs.add((v, d, n, -1))
    return pairs, defs


def dynamic_pairs(m: FunctionModel, trace: Sequence[int]) -> set[tuple[str, int, int, int]]:
    """Def-use pairs one run exercised: the last definition of each variable when it is
    read (uses come before definitions within a node: `x = x + 1`)."""
    last: dict[str, int] = {}
    out: set[tuple[str, int, int, int]] = set()
    for i, n in enumerate(trace):
        node = m.nodes.get(n)
        if node is None:
            continue
        nxt = trace[i + 1] if i + 1 < len(trace) else EXIT
        for v in node.uses:
            if v in last:
                out.add((v, last[v], n, nxt if node.decision else -1))
        for v in node.defs:
            last[v] = n
    return out


def measure(m: FunctionModel, runs: Sequence[Run]) -> FunctionMeasure:
    fm = FunctionMeasure(target=m.target, calls=len(runs), complexity=m.complexity)
    taken: list[list[tuple[int, int]]] = []
    for r in runs:
        t, exact = _transitions(m, r)
        if exact:
            taken.append(t)
        else:
            fm.unmapped_calls += 1
    fm.basis, fm.basis_hit = basis_paths(m, taken)
    # conditions, MC/DC, MCC
    by_did: dict[int, list[tuple[tuple[bool | None, ...], bool | None]]] = {}
    for r in runs:
        for did, vec, outcome in r.evals:
            by_did.setdefault(did, []).append((vec, outcome))
    for dec in m.decisions:
        n = len(dec.conditions)
        ev = by_did.get(dec.did, [])
        for c in mcdc_pairs(dec.tree, n, ev):
            fm.conditions.append({"decision": dec.did, "line": dec.line, "text": dec.text,
                                  "condition": dec.conditions[c["index"]], **c,
                                  "id": f"{m.target}@L{dec.line}d{dec.did}c{c['index']}"})
        seen = {_vec_text(v) for v, _ in ev}
        combos = [_vec_text(v) for v in mcc_combinations(dec.tree, n)] if n <= 4 else []
        fm.mcc.append({"decision": dec.did, "line": dec.line, "text": dec.text,
                       "conditions": n,
                       "combinations": combos, "seen": sorted(seen),
                       "missing": [c for c in combos if c not in seen],
                       "required": n <= 4,
                       "id": f"{m.target}@L{dec.line}d{dec.did}"})
    # loops
    for lp in m.loops:
        counts: list[int] = []
        for r in runs:
            counts += loop_entries(m, lp, r.trace)
        classes = {"0": any(c == 0 for c in counts), "1": any(c == 1 for c in counts),
                   "2": any(c == 2 for c in counts), "many": any(c > 2 for c in counts)}
        infeasible = {"0": "the loop test is a constant true, so it cannot run zero "
                           "times."} if lp.const_true else {}
        fm.loops.append({"line": lp.line, "kind": lp.kind, "entries": len(counts),
                         "max": max(counts) if counts else 0, "classes": classes,
                         "infeasible": infeasible,
                         "id": f"{m.target}@L{lp.line}"})
    # def-use
    static, defs = def_use_pairs(m)
    hit: set[tuple[str, int, int, int]] = set()
    for r in runs:
        hit |= dynamic_pairs(m, r.trace + ([] if r.raised else [EXIT]))

    def where(n: int) -> str:
        return "entry" if n == ENTRY else f"L{m.nodes[n].line}"

    for v, d, u, s in sorted(static):
        edge = "" if s < 0 else f"->{'exit' if s == EXIT else where(s)}"
        fm.pairs.append({"var": v, "def": where(d), "use": where(u) + edge,
                         "kind": "c-use" if s < 0 else "p-use",
                         "hit": (v, d, u, s) in hit,
                         "id": f"{m.target}:{v}@{where(d)}->{where(u)}{edge}"})
    for v, d in sorted(defs):
        uses = [p for p in static if p[0] == v and p[1] == d]
        fm.defs.append({"var": v, "def": where(d), "has_use": bool(uses),
                        "hit": any(p in hit for p in uses),
                        "id": f"{m.target}:{v}@{where(d)}"})
    return fm


def source_model(source: str, qualname: str) -> FunctionModel:
    """The static model of a function given as source text (for tests and tools)."""
    return analyze(textwrap.dedent(source), qualname)[0]


__all__ = [
    "Decision", "FunctionMeasure", "FunctionModel", "Instrumenter", "Loop", "Run", "Runtime",
    "analyze", "basis_paths", "def_use_pairs", "dynamic_pairs", "enumerate_paths", "evaluate",
    "loop_entries", "mcc_combinations", "mcdc_pairs", "measure", "short_circuit",
    "source_model",
]

