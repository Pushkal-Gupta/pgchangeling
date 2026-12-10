"""The API coverage report: which public names of the original a port has, which a tape
calls, and which answers the adapter computes without the port.

* **The original's names** come from importing its modules in the reference Python
  (`--python`, `--module`): `__all__` when a module has one, otherwise its public
  functions and classes defined in the package and its UPPER_CASE constants; for each
  public class, its public methods and properties and the operator methods it defines
  (`__eq__`, `__lt__`, `__hash__`, `__getitem__` and the like).
* **The port's names** are read from its source (Rust, Go, TypeScript or JavaScript):
  public functions, types and their methods, and the traits a type implements, so that
  `impl PartialOrd for Version` counts as `Version.__lt__`. Names are compared without
  case or underscores (`bump_major` is `bumpMajor`).
* A name the port's source lacks but the adapter answers (a tape calls it, or a request
  naming it gets an answer other than `unsupported`) is **ported through the adapter**.
* **Adapter logic.** For each port function a tape calls by name, the function is made to
  fail at its first line (a knockout build) and its tape calls are replayed. A recorded
  result that still matches was computed without the function: by the adapter, which then
  is what those calls test. Each such function is flagged with its counts.
"""

from __future__ import annotations

import json
import random
import re
import subprocess
import tempfile
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import Adapter, Call, load_tape, replay
from .mutate import LANGS, Plan, _copy_tree, _shell, code_spans

TOOL = (__package__ or "changeling").rsplit(".", 1)[-1]

# --- the original ----------------------------------------------------------------------------

DUNDERS = ("__eq__", "__ne__", "__lt__", "__le__", "__gt__", "__ge__", "__hash__",
           "__getitem__", "__setitem__", "__iter__", "__len__", "__contains__", "__str__",
           "__repr__", "__add__", "__radd__", "__sub__", "__rsub__", "__mul__", "__rmul__",
           "__truediv__", "__rtruediv__", "__pow__", "__neg__", "__bool__", "__call__",
           "__and__", "__or__")

_LIST_SCRIPT = r'''
import importlib, inspect, json, sys
dunders = set(json.loads(sys.argv[1]))
out = []
classes = {}
for modname in sys.argv[2:]:
    mod = importlib.import_module(modname)
    top = modname.split(".")[0]
    explicit = getattr(mod, "__all__", None)
    names = list(explicit) if explicit is not None else sorted(
        n for n in vars(mod) if not n.startswith("_"))
    for n in names:
        if n.startswith("__"):
            continue
        obj = getattr(mod, n, None)
        if inspect.ismodule(obj):
            continue
        if inspect.isclass(obj) and id(obj) in classes and classes[id(obj)] != n:
            out.append({"module": modname, "name": n, "kind": "alias", "of": classes[id(obj)]})
            continue
        fn_or_cls = inspect.isclass(obj) or inspect.isroutine(obj)
        if explicit is None:
            origin = getattr(obj, "__module__", None) if fn_or_cls else None
            if fn_or_cls and origin and origin.split(".")[0] != top:
                continue
            if not fn_or_cls and not n.isupper():
                continue
        kind = "class" if inspect.isclass(obj) else "function" if callable(obj) else "constant"
        out.append({"module": modname, "name": n, "kind": kind})
        if kind != "class":
            continue
        classes[id(obj)] = n
        for m, v in vars(obj).items():
            if m.startswith("_") and m not in dunders:
                continue
            if isinstance(v, property):
                out.append({"module": modname, "name": n + "." + m, "kind": "property"})
            elif isinstance(v, (staticmethod, classmethod)) or inspect.isfunction(v):
                out.append({"module": modname, "name": n + "." + m, "kind": "method"})
print(json.dumps(out))
'''


def original_names(python: str, modules: Sequence[str], *, path: Sequence[str] = (),
                   cwd: Path | None = None) -> list[dict[str, str]]:
    """The public names of `modules`, imported by `python` (with `path` on PYTHONPATH).
    A name exported by two modules is listed once, under the first."""
    import os

    env = dict(os.environ)
    if path:
        env["PYTHONPATH"] = os.pathsep.join([*path, env.get("PYTHONPATH", "")]).rstrip(
            os.pathsep)
    proc = subprocess.run([python, "-I" if not path else "-s", "-c", _LIST_SCRIPT,
                           json.dumps(DUNDERS), *modules], capture_output=True, text=True,
                          cwd=cwd, env=env, timeout=120, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"cannot list the original's names: {proc.stderr.strip()[-400:]}")
    seen: set[str] = set()
    out = []
    for item in json.loads(proc.stdout):
        if item["name"] not in seen:
            seen.add(item["name"])
            out.append(item)
    return out


# --- the port --------------------------------------------------------------------------------

def norm(name: str) -> str:
    """A name without case or underscores: `bump_major`, `bumpMajor` and `BumpMajor` meet."""
    return name.replace("_", "").lower()


@dataclass
class PortAPI:
    free: dict[str, str] = field(default_factory=dict)  # norm -> "file: name"
    types: dict[str, str] = field(default_factory=dict)  # norm type -> "file: name"
    members: dict[str, dict[str, str]] = field(default_factory=dict)  # norm type -> members
    traits: dict[str, set[str]] = field(default_factory=dict)  # norm type -> norm traits
    # norm name -> (file, offset of the name) for functions and methods, for a knockout
    defs: dict[str, tuple[str, int]] = field(default_factory=dict)


def _read(path: Path) -> str:
    """The file's text with its line endings as they are (Path.read_text has no newline
    argument before Python 3.13)."""
    with open(path, encoding="utf-8", newline="") as f:
        return f.read()


def _code_only(src: str, lang: str) -> str:
    """`src` with comments and string literals blanked (newlines kept), so offsets stay."""
    keep = code_spans(src, lang)
    out = [c if c == "\n" else " " for c in src]
    for a, b in keep:
        out[a:b] = src[a:b]
    return "".join(out)


def _block_end(code: str, open_at: int) -> int:
    depth = 0
    for i in range(open_at, len(code)):
        if code[i] == "{":
            depth += 1
        elif code[i] == "}":
            depth -= 1
            if depth == 0:
                return i
    return len(code)


_RUST_FN = re.compile(r"\bpub\s+(?:(?:const|async|unsafe|extern\s+\"C\")\s+)*"
                      r"fn\s+(\w+)")
_RUST_ITEM = re.compile(r"\bpub\s+(?:struct|enum|trait|type|const|static|mod|"
                        r"union)\s+(\w+)")
_RUST_IMPL = re.compile(r"\bimpl\b\s*(?:<[^{;]*?>)?\s*(?:([\w:]+)\s*(?:<([^{;]*?)>)?\s+for\s+)?"
                        r"&?(?:'\w+\s+)?([\w:]+)[^{;]*\{")
_RUST_STRUCT = re.compile(r"\bpub\s+struct\s+(\w+)[^{;(]*\{")
_GO_STRUCT = re.compile(r"^type\s+([A-Z]\w*)\s+struct\s*\{", re.M)
_TS_FIELD = re.compile(r"^\s*(?:(?:public|readonly|static|declare|override)\s+)*"
                       r"(\w+)\s*[?!]?\s*[:=]")
_GO_FUNC = re.compile(r"^func\s+(?:\(\s*\w*\s*\*?\s*(\w+)(?:\[[^\]]*\])?\s*\)\s*)?([A-Z]\w*)",
                      re.M)
_GO_ITEM = re.compile(r"^(?:type|var|const)\s+([A-Z]\w*)", re.M)
_TS_FN = re.compile(r"\bexport\s+(?:default\s+)?(?:async\s+)?function\s*\*?\s*(\w+)")
_TS_ITEM = re.compile(r"\bexport\s+(?:default\s+)?(?:declare\s+)?(?:abstract\s+)?"
                      r"(?:const|let|var|enum|interface|type|namespace)\s+(\w+)")
_TS_CLASS = re.compile(r"\bexport\s+(?:default\s+)?(?:abstract\s+)?class\s+(\w+)[^{]*\{")
_TS_EXPORT_LIST = re.compile(r"\bexport\s*\{([^}]*)\}")
_TS_METHOD = re.compile(r"^\s*((?:(?:public|static|readonly|async|get|set|override)\s+)*)"
                        r"(\*?\s*\[?[\w.]+\]?)\s*(?:<[^>()]*>)?\s*\(", re.M)


def port_api(root: Path, files: Iterable[str]) -> PortAPI:
    """The public names in the port's source files (relative to `root`)."""
    api = PortAPI()
    for rel in sorted(files):
        lang = LANGS.get(Path(rel).suffix)
        if lang is None or lang == "python":
            continue
        code = _code_only(_read(root / rel), lang)
        if lang == "rust":
            _scan_rust(api, rel, code)
        elif lang == "go":
            _scan_go(api, rel, code)
        else:
            _scan_ts(api, rel, code)
    return api


def _member(api: PortAPI, typ: str, name: str, rel: str, offset: int | None = None) -> None:
    api.members.setdefault(norm(typ), {})[norm(name)] = f"{rel}: {typ}.{name}"
    if offset is not None:
        api.defs.setdefault(f"{norm(typ)}.{norm(name)}", (rel, offset))


def _scan_rust(api: PortAPI, rel: str, code: str) -> None:
    spans: list[tuple[int, int, str]] = []
    for m in _RUST_IMPL.finditer(code):
        trait, arg, typ = m.group(1), m.group(2), m.group(3).split("::")[-1]
        end = _block_end(code, m.end() - 1)
        spans.append((m.end(), end, typ))
        if trait:
            t = trait.split("::")[-1]
            api.traits.setdefault(norm(typ), set()).add(norm(t))
            if arg:  # `impl Add<Value> for f64`: Value gets the reflected operator
                other = arg.split(",")[0].strip().lstrip("&").split("::")[-1]
                other = re.sub(r"^'\w+\s+", "", other)
                api.traits.setdefault(norm(other), set()).add("r" + norm(t))
    for m in _RUST_STRUCT.finditer(code):
        body = code[m.end():_block_end(code, m.end() - 1)]
        for f in re.finditer(r"\bpub\s+(\w+)\s*:", body):
            _member(api, m.group(1), f.group(1), rel)
    for m in _RUST_ITEM.finditer(code):
        api.types[norm(m.group(1))] = f"{rel}: {m.group(1)}"
        api.free.setdefault(norm(m.group(1)), f"{rel}: {m.group(1)}")
    for m in _RUST_FN.finditer(code):
        inside = next((s for s in spans if s[0] <= m.start() < s[1]), None)
        if inside:
            _member(api, inside[2], m.group(1), rel, m.start(1))
        else:
            api.free[norm(m.group(1))] = f"{rel}: {m.group(1)}"
            api.defs.setdefault(norm(m.group(1)), (rel, m.start(1)))


def _scan_go(api: PortAPI, rel: str, code: str) -> None:
    for m in _GO_FUNC.finditer(code):
        recv, name = m.group(1), m.group(2)
        if recv:
            _member(api, recv, name, rel, m.start(2))
        else:
            api.free[norm(name)] = f"{rel}: {name}"
            api.defs.setdefault(norm(name), (rel, m.start(2)))
    for m in _GO_STRUCT.finditer(code):
        body = code[m.end():_block_end(code, m.end() - 1)]
        for f in re.finditer(r"^\s*([A-Z]\w*)\s+\S", body, re.M):
            _member(api, m.group(1), f.group(1), rel)
    for m in _GO_ITEM.finditer(code):
        api.types[norm(m.group(1))] = f"{rel}: {m.group(1)}"
        api.free.setdefault(norm(m.group(1)), f"{rel}: {m.group(1)}")


def _scan_ts(api: PortAPI, rel: str, code: str) -> None:
    for m in _TS_FN.finditer(code):
        api.free[norm(m.group(1))] = f"{rel}: {m.group(1)}"
        api.defs.setdefault(norm(m.group(1)), (rel, m.start(1)))
    for m in _TS_ITEM.finditer(code):
        api.free.setdefault(norm(m.group(1)), f"{rel}: {m.group(1)}")
    for m in _TS_EXPORT_LIST.finditer(code):
        for part in m.group(1).split(","):
            name = part.split(" as ")[-1].strip()
            if name:
                api.free.setdefault(norm(name), f"{rel}: {name}")
    for m in _TS_CLASS.finditer(code):
        cls = m.group(1)
        api.types[norm(cls)] = f"{rel}: {cls}"
        api.free.setdefault(norm(cls), f"{rel}: {cls}")
        start, end = m.end(), _block_end(code, m.end() - 1)
        depth, pos = 0, start
        for line in code[start:end].split("\n"):
            fm = _TS_FIELD.match(line) if depth == 0 else None
            if fm and not re.match(r"\s*(private|protected|#)", line):
                _member(api, cls, fm.group(1), rel)
            mm = _TS_METHOD.match(line) if depth == 0 else None
            name = mm.group(2).strip().lstrip("*").strip() if mm else ""
            if mm and name not in ("constructor", "if", "for", "while", "switch", "return",
                                   "catch", "function"):
                if name.startswith("[Symbol.iterator"):
                    name = "symboliterator"
                _member(api, cls, name.strip("[]"), rel, pos + mm.start(2))
            depth += line.count("{") - line.count("}")
            pos += len(line) + 1


# How a port may spell a Python operator method: traits (Rust) or method names, normalized.
_DUNDER_MAP: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "__eq__": (("partialeq", "eq"), ("eq", "equals", "equal")),
    "__ne__": (("partialeq", "eq"), ("ne", "notequal")),
    "__lt__": (("partialord", "ord"), ("lt", "lessthan", "less")),
    "__le__": (("partialord", "ord"), ("le", "lessorequal")),
    "__gt__": (("partialord", "ord"), ("gt", "greaterthan")),
    "__ge__": (("partialord", "ord"), ("ge", "greaterorequal")),
    "__hash__": (("hash",), ("hash", "hashcode")),
    "__str__": (("display",), ("tostring", "string", "str")),
    "__repr__": (("debug",), ("repr", "pythonrepr", "gostring", "inspect")),
    "__getitem__": (("index",), ("getitem", "get", "at", "index")),
    "__setitem__": (("indexmut",), ("setitem", "set")),
    "__iter__": (("intoiterator", "iterator"), ("iter", "symboliterator", "items")),
    "__len__": ((), ("len", "length", "size")),
    "__contains__": ((), ("contains", "has", "includes")),
    "__add__": (("add",), ("add", "plus")),
    "__radd__": (("radd",), ("radd",)),
    "__sub__": (("sub",), ("sub", "minus")),
    "__rsub__": (("rsub",), ("rsub",)),
    "__mul__": (("mul",), ("mul", "times")),
    "__rmul__": (("rmul",), ("rmul",)),
    "__truediv__": (("div",), ("div", "truediv")),
    "__rtruediv__": (("rdiv",), ("rdiv", "rtruediv")),
    "__pow__": (("pow",), ("pow",)),
    "__neg__": (("neg",), ("neg", "negate")),
    "__bool__": ((), ("bool", "istruthy", "truthy")),
    "__call__": ((), ("call",)),
    "__and__": (("bitand",), ("and",)),
    "__or__": (("bitor",), ("or",)),
}


def _port_has(api: PortAPI, item: Mapping[str, str]) -> str | None:
    """Where the port defines the original's name, or None."""
    name = item["name"]
    if "." not in name:
        if item["kind"] == "class":
            return api.types.get(norm(name)) or api.free.get(norm(name))
        return api.free.get(norm(name))
    cls, member = name.split(".", 1)
    typ = norm(cls)
    if typ not in api.types and typ not in api.members:
        return None
    members = api.members.get(typ, {})
    if member in _DUNDER_MAP:
        traits, methods = _DUNDER_MAP[member]
        have = api.traits.get(typ, set())
        for t in traits:
            if t in have:
                return f"{api.types.get(typ, cls)} implements {t}"
        for m in methods:
            for name in (m, "try" + m):  # Rust's fallible spelling: try_add
                if name in members:
                    return members[name]
        return members.get(norm(member.strip("_")))
    return members.get(norm(member))


# --- the report ------------------------------------------------------------------------------

def _tape_names(calls: Iterable[Call]) -> Counter[str]:
    return Counter(c.fn.split(":", 1)[-1] for c in calls)


def adapter_answers(command: Sequence[str], cwd: Path, names: Sequence[Mapping[str, str]],
                    prefixes: Sequence[str], timeout_s: float = 10.0) -> set[str]:
    """The names for which a request (no arguments) gets an answer other than unsupported."""
    calls, owners = [], []
    for item in names:
        for p in prefixes or [item["module"]]:
            calls.append(Call(fn=f"{p}:{item['name']}"))
            owners.append(item["name"])
    results = replay(calls, Adapter(command, cwd=cwd, timeout_s=timeout_s))
    return {o for o, r in zip(owners, results, strict=True)
            if r.kind not in ("unsupported", "crash", "protocol")}


def coverage(names: Sequence[Mapping[str, str]], api: PortAPI, calls: Sequence[Call],
             answered: set[str] | None = None) -> list[dict[str, Any]]:
    """Each original name: ported (via the port or only the adapter) or missing, and how
    many tape calls name it."""
    taped = _tape_names(calls)
    answered = answered or set()
    out = []
    done: dict[str, dict[str, Any]] = {}
    for item in names:
        if item["kind"] == "alias":
            target = done.get(item.get("of", ""), {})
            row = {**item, "status": target.get("status", "missing"),
                   **({"via": target["via"]} if "via" in target else {}),
                   "tape_calls": taped.get(item["name"], 0)}
            out.append(row)
            done[item["name"]] = row
            continue
        where = _port_has(api, item)
        n = taped.get(item["name"], 0)
        if where:
            status, via = "ported", "port"
        elif n or item["name"] in answered:
            status, via = "ported", "adapter"
        else:
            status, via = "missing", ""
        row = {**item, "status": status, **({"via": via} if via else {}),
               **({"port": where} if where else {}), "tape_calls": n}
        out.append(row)
        done[item["name"]] = row
    return out


_KNOCKOUT = {
    "rust": ' if ::std::hint::black_box(true) { panic!("pgchangeling knockout"); } ',
    "go": '\n\tif knockout := true; knockout {\n\t\tpanic("pgchangeling knockout")\n\t}\n',
    "ts": ' if (Reflect.get(globalThis, "__pgchangelingKnockout") === undefined) '
          '{ throw new Error("pgchangeling knockout"); } ',
}


def knockout(src: str, offset: int, lang: str) -> str | None:
    """`src` with the function whose name starts at `offset` failing at its first line;
    None when its body cannot be found."""
    code = _code_only(src, lang)
    i = code.find("(", offset)
    if i < 0:
        return None
    depth = 0
    while i < len(code):
        ch = code[i]
        if ch in "([":
            depth += 1
        elif ch in ")]":
            depth -= 1
        elif ch == "{" and depth == 0:
            return src[:i + 1] + _KNOCKOUT[lang] + src[i + 1:]
        elif ch == ";" and depth == 0:
            return None  # a declaration without a body
        i += 1
    return None


def _replay_ok(plan: Plan, work: Path, calls: Sequence[Call]) -> list[bool]:
    return [r.ok for r in replay(calls, Adapter(plan.replay, cwd=work,
                                                timeout_s=plan.timeout_s))]


def _knocked(plan: Plan, work: Path, edits: Mapping[str, str], calls: Sequence[Call]
             ) -> list[bool] | str:
    """Replay `calls` with the files in `edits` replaced; the build's last line when it
    fails. The files are put back, and the port rebuilt, afterwards."""
    saved = {rel: _read(work / rel) for rel in edits}
    try:
        for rel, text in edits.items():
            (work / rel).write_text(text, encoding="utf-8", newline="")
        ok, tail = _shell(plan.build, work, plan.build_timeout_s) if plan.build else (True, "")
        if not ok:
            return "did not build: " + (tail.strip().splitlines() or [""])[-1][:160]
        return _replay_ok(plan, work, calls)
    finally:
        for rel, text in saved.items():
            (work / rel).write_text(text, encoding="utf-8", newline="")
        if plan.build:
            _shell(plan.build, work, plan.build_timeout_s)


def _still(calls: Sequence[Call], before: Sequence[bool], after: Sequence[bool]
           ) -> tuple[int, int]:
    """(results, errors) that matched before and still match."""
    kept = [c for c, b, a in zip(calls, before, after, strict=True) if b and a]
    results = sum(1 for c in kept if c.error is None)
    return results, len(kept) - results


def adapter_logic(plan: Plan, api: PortAPI, names: Sequence[Mapping[str, Any]],
                  calls: Sequence[Call], *, per_name: int = 2000, seed: int = 0
                  ) -> list[dict[str, Any]]:
    """For each port function a tape calls by name, two knockouts:

    * the function alone fails at its first line. If some recorded results still match
      while others now fail, the adapter answers part of the calls without it (*partial*);
      if every one still matches, the adapter reaches the library some other way
      (*bypass*: another entry point, or none);
    * every public function of the library fails at once. A recorded result that still
      matches was computed by the adapter alone (*adapter only*).

    A name is flagged when it is partial or has adapter-only results."""
    by_name: dict[str, list[Call]] = {}
    for c in calls:
        by_name.setdefault(c.fn.split(":", 1)[-1], []).append(c)
    todo: list[tuple[Mapping[str, Any], str, list[Call]]] = []
    for item in names:
        if item["status"] != "ported" or item.get("via") != "port":
            continue
        key = (norm(item["name"]) if "." not in item["name"] else
               ".".join(norm(p) for p in item["name"].split(".", 1)))
        mine = by_name.get(item["name"], [])
        if mine and key in api.defs:
            if len(mine) > per_name:
                mine = random.Random(seed).sample(mine, per_name)
            todo.append((item, key, mine))
    out: list[dict[str, Any]] = []
    if not todo:
        return out
    with tempfile.TemporaryDirectory(prefix="changeling-api-") as tmp:
        work = Path(tmp) / "port"
        _copy_tree(plan, work)
        if plan.build:
            ok, tail = _shell(plan.build, work, plan.build_timeout_s)
            if not ok:
                raise RuntimeError(f"the unchanged port does not build:\n{tail}")
        before = {item["name"]: _replay_ok(plan, work, mine) for item, _, mine in todo}
        for item, key, mine in todo:
            rel, offset = api.defs[key]
            row: dict[str, Any] = {"name": item["name"], "function": f"{rel}: {item['name']}",
                                   "calls": len(mine), "matched_before": sum(before[item["name"]])}
            changed = knockout(_read(work / rel), offset, LANGS[Path(rel).suffix])
            if changed is None:
                out.append({**row, "knockout": "no function body found"})
                continue
            after = _knocked(plan, work, {rel: changed}, mine)
            if isinstance(after, str):
                out.append({**row, "knockout": after})
                continue
            results, errors = _still(mine, before[item["name"]], after)
            failed = row["matched_before"] - results - errors
            row.update(results_without_function=results, errors_without_function=errors,
                       through=("partial" if results and failed else
                                "bypass" if not failed else "function"))
            out.append(row)
        # Every public function of the library at once, from the end of each file back.
        edits: dict[str, str] = {}
        for rel in sorted({r for r, _ in api.defs.values()}):
            text = _read(work / rel)
            for off in sorted({o for r, o in api.defs.values() if r == rel}, reverse=True):
                if re.search(r"\bconst\s+(?:unsafe\s+)?fn\s+$", text[max(0, off - 40):off]):
                    continue  # a const fn cannot call black_box
                changed = knockout(text, off, LANGS[Path(rel).suffix])
                if changed is not None:
                    text = changed
            edits[rel] = text
        every = [c for _, _, mine in todo for c in mine]
        after_all = _knocked(plan, work, edits, every)
        i = 0
        for item, _, mine in todo:
            row = next(r for r in out if r["name"] == item["name"])
            if isinstance(after_all, str):
                row["adapter_only"] = after_all
            else:
                res, _ = _still(mine, before[item["name"]], after_all[i:i + len(mine)])
                row["adapter_only_results"] = res
            i += len(mine)
            row["flag"] = (row.get("through") == "partial"
                           or bool(row.get("adapter_only_results")))
    return out


def summary_line(rows: Sequence[Mapping[str, Any]]) -> str:
    """The line a README carries, generated: callables ported and exercised, then the
    missing ones by name."""
    callables = [r for r in rows if r["kind"] not in ("constant", "alias")]
    ported = [r for r in callables if r["status"] == "ported"]
    exercised = [r for r in callables if r["tape_calls"]]
    missing = [r["name"] for r in callables if r["status"] == "missing"]
    line = (f"API coverage: {len(ported)} of {len(callables)} public callables of the "
            f"original ported, {len(exercised)} called by name on a tape")
    return line + (f"; not ported: {', '.join(missing)}" if missing else "")


def report(*, python: str, modules: Sequence[str], names: Sequence[Mapping[str, str]],
           api: PortAPI, calls: Sequence[Call], files: Sequence[str], root: Path,
           answered: set[str] | None = None,
           logic: Sequence[Mapping[str, Any]] | None = None) -> dict[str, Any]:
    from .review import source_digest

    rows = coverage(names, api, calls, answered)
    kinds = Counter(r["kind"] for r in rows)
    counts: dict[str, Any] = {}
    for k in sorted(kinds):
        sub = [r for r in rows if r["kind"] == k]
        counts[k] = {"names": len(sub),
                     "ported": sum(r["status"] == "ported" for r in sub),
                     "through_adapter_only": sum(r.get("via") == "adapter" for r in sub),
                     "called_by_name": sum(bool(r["tape_calls"]) for r in sub)}
    return {
        "api": {"tool": f"{TOOL} api", "original": {"python": python,
                                                       "modules": list(modules)},
                "source_sha256": source_digest(root, files), "files": sorted(files),
                "counts": counts, "line": summary_line(rows),
                "adapter_logic_flags": sorted(r["name"] for r in (logic or [])
                                              if r.get("flag"))},
        "names": rows,
        "adapter_logic": list(logic or []),
    }


def load_calls(root: Path, tapes: Sequence[Path]) -> list[Call]:
    calls: list[Call] = []
    for t in tapes:
        calls += load_tape(t if t.is_absolute() else root / t)
    return calls


__all__ = ["DUNDERS", "PortAPI", "adapter_answers", "adapter_logic", "coverage", "knockout",
           "load_calls", "norm", "original_names", "port_api", "report", "summary_line"]
