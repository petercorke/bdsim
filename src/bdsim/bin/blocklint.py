#!/usr/bin/env python
"""
``blocklint``: check the blocks in the block library.

Every block on the path is imported and inspected.  Where the constructor
arguments allow, with stand-ins for the ones that have no default, the block is
also created and run for one step.
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import difflib
import importlib
import inspect
import io
import linecache
import os
import re
import sys
import textwrap
import warnings
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from bdsim.bin.bdlint import _NOT_PARAMS, Library
from bdsim.run_sim import BDSimState, Options

# the classes a block is built on, and the methods each does not allow or needs
_FORBIDDEN = {
    "SourceBlock": ("deriv", "step", "next"),
    "SinkBlock": ("deriv", "output", "next"),
    "FunctionBlock": ("deriv", "next", "step"),
    "ContinuousBlock": ("next", "step"),
    "GraphicsBlock": ("deriv", "next", "output"),
    "SampledBlock": ("deriv", "step"),
    "SubsystemBlock": ("deriv", "output", "next", "step"),
}
_REQUIRED = {
    "SourceBlock": ("output",),
    "SinkBlock": ("step",),
    "FunctionBlock": ("output",),
    "ContinuousBlock": ("deriv", "output"),
    "GraphicsBlock": ("step",),
    "SampledBlock": ("next", "output"),
    "SubsystemBlock": (),
}
# modules whose classes are the framework, not blocks
_FRAMEWORK = {"bdsim.block", "bdsim.graphics_block"}
# methods a block overrides to extend, rather than replace, what its parent does
_EXTENDS = ("check", "configure", "done", "reset", "start", "validate_start")
# methods the simulator calls, to spot a misspelt one
_HOOKS = (*_EXTENDS, "deriv", "getstate0", "next", "output", "step")
# class variables that look like port names but that Block does not read
_WRONG_NAMES = {
    "inames": "inlabels",
    "onames": "outlabels",
    "innames": "inlabels",
    "outnames": "outlabels",
    "inlabel": "inlabels",
    "outlabel": "outlabels",
}


@dataclass(frozen=True)
class Problem:
    """One thing to say about a block."""

    path: str
    line: int
    severity: str  # "error", "warning" or "note"
    code: str
    message: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: {self.severity}: {self.message} [{self.code}]"


def _show(path: str | Path) -> str:
    """A path relative to the current folder, if it is inside it."""
    path = Path(path).resolve()
    cwd = Path.cwd().resolve()
    return str(path.relative_to(cwd)) if path.is_relative_to(cwd) else str(path)


def _location(obj: Any) -> tuple[str, int]:
    """The file and line where a class or function is defined."""
    obj = inspect.unwrap(obj)
    try:
        path = inspect.getsourcefile(obj) or "?"
        line = inspect.getsourcelines(obj)[1]
    except (OSError, TypeError):
        return "?", 1
    return _show(path), line


# a comment that says a finding on its line is deliberate
_PRAGMA = re.compile(r"#\s*blocklint:\s*ignore\[([\w\s,-]+)\]")


def _ignored(path: str, first: int, last: int, code: str) -> bool:
    for line in range(first, last + 1):
        match = _PRAGMA.search(linecache.getline(path, line))
        if match and code in [c.strip() for c in match.group(1).split(",")]:
            return True
    return False


def _argument_lines(function: Any, argument: str) -> tuple[str, int, int]:
    """The file, and the first and last lines, of an argument's declaration."""
    path, start = _location(function)
    try:
        source = inspect.getsource(inspect.unwrap(function))
        node = ast.parse(textwrap.dedent(source)).body[0]
    except (OSError, TypeError, SyntaxError):
        return path, start, start
    spec = node.args  # type: ignore[attr-defined]
    positional = [*spec.posonlyargs, *spec.args]
    defaults = [None] * (len(positional) - len(spec.defaults)) + spec.defaults
    for arg, default in zip(
        [*positional, *spec.kwonlyargs], [*defaults, *spec.kw_defaults]
    ):
        if arg.arg == argument:
            end = (default or arg).end_lineno or arg.lineno
            return path, start + arg.lineno - 1, start + end - 1
    return path, start, start


# ------------------------------------------------------------------ stand-ins


def _subsystem(library: Library) -> Any:
    bd = library.sim.blockdiagram()
    inport = bd.INPORT(1)
    outport = bd.OUTPORT(1)
    bd.connect(inport, outport)
    return bd


def _function(*args: Any, **kwargs: Any) -> float:
    return 0.0


def _puma(library: Library) -> Any:
    from roboticstoolbox.models.DH import Puma560

    return Puma560()


def _camera(library: Library) -> Any:
    from machinevisiontoolbox import CentralCamera

    return CentralCamera()


def _quadrotor(library: Library) -> Any:
    from roboticstoolbox.blocks.quad_model import quadrotor

    return quadrotor


def _pose(x: float = 0.0) -> Callable[[Library], Any]:
    def make(library: Library) -> Any:
        from spatialmath import SE3

        return SE3(x, 0, 0)

    return make


def _value(value: Any) -> Callable[[Library], Any]:
    return lambda library: value


# a value for a constructor argument, chosen by the argument's name
STAND_INS: dict[str, Callable[[Library], Any]] = {
    "A": _value(np.diag([-1.0, -2.0])),
    "B": _value(np.ones((2, 1))),
    "C": _value(np.ones((1, 2))),
    "P": _value(np.array([[-1.0, 1, 1, -1], [-1, -1, 1, 1], [5, 5, 5, 5]])),
    "T": _value(1.0),
    "T1": _pose(0.0),
    "T2": _pose(1.0),
    "alpha": _value(0.5),
    "camera": _camera,
    "clock": lambda library: library.sim.blockdiagram().clock(10, "Hz"),
    "direction": _value("^"),
    "func": _value(_function),
    "function": _value(_function),
    "index": _value(0),
    "init": _value(_function),
    "item": _value("a"),
    "keys": _value(["a", "b"]),
    "model": _quadrotor,
    "pose": _pose(1.0),
    "q0": _value(np.zeros(6)),
    "qf": _value(np.ones(6)),
    "robot": _puma,
    "seq": _value([(0, 0), (1, 1)]),
    "subsys": _subsystem,
    "update": _value(_function),
    "wn": _value(10.0),
    "x": _value([0.0, 1.0, 2.0]),
    "y": _value([0.0, 1.0, 4.0]),
}


def _quietly(function: Callable[[], Any]) -> Any:
    """Call something, discarding what it prints and warns about."""
    with (
        contextlib.redirect_stdout(io.StringIO()),
        contextlib.redirect_stderr(io.StringIO()),
        warnings.catch_warnings(),
    ):
        warnings.simplefilter("ignore")
        return function()


def _brief(err: BaseException) -> str:
    text = str(err).strip().split("\n")[0]
    return f"{type(err).__name__}: {text}"[:120]


def create(library: Library, cls: type) -> tuple[Any, str]:
    """
    Create a block, with stand-ins for arguments that need a value.

    :param library: the block library
    :param cls: the block class
    :return: the block and "", or None and the reason it could not be created
    """
    params = [
        p
        for p in inspect.signature(cls).parameters.values()
        if p.kind not in (p.VAR_POSITIONAL, p.VAR_KEYWORD)
    ]
    required = [p.name for p in params if p.default is p.empty]
    missing = [name for name in required if name not in STAND_INS]
    if missing:
        return None, f"no stand-in for argument {', '.join(missing)}"

    # first only what must be given, then also what defaults to nothing
    optional = [p.name for p in params if p.default is None and p.name in STAND_INS]
    attempts = [required] + ([required + optional] if optional else [])
    reason = ""
    for names in attempts:
        try:
            kwargs = {n: _quietly(lambda: STAND_INS[n](library)) for n in names}
            return (
                _quietly(lambda: cls(bd=library.sim.blockdiagram(), **kwargs)),
                "",
            )
        except Exception as err:
            reason = reason or _brief(err)
    return None, f"could not be created, {reason}"


def _inputs() -> list[Any]:
    """Values to try on every input of a block, one kind at a time."""
    from spatialmath import SE3

    return [
        0.5,
        np.ones(3),
        np.ones(6),
        np.eye(2),
        SE3(),
        np.ones(4),
        np.zeros(12),
        np.eye(4),
    ]


def smoke_test(block: Any) -> tuple[str, str] | None:
    """
    Run a block for one step.

    :param block: a block that has been created
    :return: None if all is well, otherwise ``("error", message)`` for a wrong
        result or ``("note", reason)`` if it could not be tested
    """
    if block.isgraphics:
        return "note", "a graphics block needs a running figure"
    if block.type in ("inport", "outport"):
        return "note", "a structural block has nothing to run"
    if not any(hasattr(block, m) for m in ("output", "step", "next", "deriv")):
        return "note", "a structural block has nothing to run"

    failure = wrong = ""
    not_started: list[str] = []
    for value in _inputs():
        u = [value] * block.nin

        def run() -> str:
            try:
                # as for a run of one second
                simstate = BDSimState()
                simstate.options = Options()
                simstate.t, simstate.T = 0.0, 1.0
                block.test_start(simstate)
            except Exception as err:
                not_started.append(f"start() failed, {_brief(err)}")
            x = block.getstate0() if hasattr(block, "getstate0") else None
            if hasattr(block, "output"):
                out = block.output(0.0, u, x)
                if not isinstance(out, list):
                    return f"output returns {type(out).__name__}, not a list"
                if len(out) != block.nout:
                    return f"output returns {len(out)} values for {block.nout} outputs"
            for method, size in (("deriv", "nstates"), ("next", "ndstates")):
                if hasattr(block, method):
                    result = getattr(block, method)(0.0, u, x)
                    want = getattr(block, size)
                    if np.size(result) != want:
                        return f"{method} returns {np.size(result)} values, not {want}"
            if hasattr(block, "step"):
                block.step(0.0, u)
            return ""

        try:
            result = _quietly(run)
        except Exception as err:
            failure = failure or _brief(err)
            continue
        if not result:
            return None
        wrong = wrong or result  # it may be this kind of input that it cannot take
    if wrong:
        return "error", wrong
    # a failed start() is the likelier cause of what followed
    reason = not_started[0] if not_started else failure
    return "note", f"failed with every stand-in input, {reason}"


# --------------------------------------------------------------------- checks


def _is_trivial(function: Any) -> bool:
    """Whether a method does nothing."""
    try:
        source = inspect.getsource(inspect.unwrap(function))
        node = ast.parse(inspect.cleandoc("\n" + source)).body[0]
    except (OSError, TypeError, SyntaxError):
        return False
    body = node.body  # type: ignore[attr-defined]
    return all(
        isinstance(s, ast.Pass)
        or (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant))
        for s in body
    )


def _calls_parent(function: Any, name: str) -> bool:
    try:
        source = inspect.getsource(inspect.unwrap(function))
    except (OSError, TypeError):
        return True
    return bool(re.search(rf"(super\([^)]*\)|[A-Z]\w*)\.{name}\(", source))


def _arguments(mro: list[type]) -> set[str]:
    """
    The arguments named by a block's own constructor.  Those of its parent which
    reach it through ``**kwargs`` are the parent's business, and the block may
    supply some of them itself.
    """
    init = next((k.__dict__["__init__"] for k in mro if "__init__" in k.__dict__), None)
    if init is None:
        return set()
    return {
        p.name
        for p in inspect.signature(init).parameters.values()
        if p.kind not in (p.VAR_POSITIONAL, p.VAR_KEYWORD)
    } - _NOT_PARAMS


def _fields(doc: str) -> dict[str, list[tuple[str, str]]]:
    """The reST fields of a docstring, as ``{field: [(argument, body)]}``."""
    found: dict[str, list[tuple[str, str]]] = {}
    for field, arg, body in re.findall(
        r"^[ \t]*:(param|inputs|outputs|states|blockname)(?:[ \t]+\*{0,2}(\w+))?:(.*)$",
        doc,
        re.MULTILINE,
    ):
        found.setdefault(field, []).append((arg, body.strip()))
    return found


_PORT_HEADER = ["port type", "port number", "types", "description"]


def _list_tables(doc: str) -> list[list[list[str]]]:
    """The ``list-table`` directives of a docstring, as rows of cells."""
    tables: list[list[list[str]]] = []
    lines = doc.expandtabs().splitlines()
    for start, line in enumerate(lines):
        if line.strip() != ".. list-table::":
            continue
        indent = len(line) - len(line.lstrip())
        rows: list[list[str]] = []
        column = None  # of the dash that starts each cell
        for body in lines[start + 1 :]:
            if body.strip() and len(body) - len(body.lstrip()) <= indent:
                break
            row = re.match(r"(\s*\*\s+)-(?:\s+|$)(.*)", body)
            if row:
                column = len(row[1])
                rows.append([row[2].strip()])
            elif rows and re.match(rf" {{{column}}}-(?:\s|$)", body):
                rows[-1].append(body.strip()[1:].strip())
        tables.append(rows)
    return tables


class Checker:
    """Check the blocks of a library."""

    def __init__(self, library: Library, portnames: bool = False) -> None:
        self.library = library
        self.portnames = portnames
        self.problems: dict[Problem, None] = {}  # ordered, without repeats

    def report(self, where: Any, severity: str, code: str, message: str) -> None:
        path, line, *last = where if isinstance(where, tuple) else _location(where)
        if not _ignored(path, line, last[0] if last else line, code):
            self.problems[Problem(path, line, severity, code, message)] = None

    def check(self, name: str) -> None:
        """Run every check on one block type."""
        cls = self.library.cls(name)
        mro = [
            k for k in cls.__mro__ if k.__module__ not in _FRAMEWORK and k is not object
        ]
        mro = [k for k in mro if k.__name__ != "ABC" and k.__name__ != "Port"]

        self._methods(cls, mro)
        self._icon(cls)

        block, reason = create(self.library, cls)
        self._docstrings(name, cls, mro, block)
        self._ports(cls, mro, block)
        if block is None:
            self.report(cls, "note", "not-tested", f"{name} not tested: {reason}")
            return
        self._parameters(name, cls, mro, block)
        result = smoke_test(block)
        if result:
            severity, message = result
            if severity == "error":
                self.report(cls, "error", "run", f"{name}: {message}")
            else:
                self.report(cls, "note", "not-tested", f"{name} not tested: {message}")

    def _methods(self, cls: type, mro: list[type]) -> None:
        base = next((k.__name__ for k in cls.__mro__ if k.__name__ in _FORBIDDEN), None)
        if base is None:
            self.report(cls, "error", "class", f"{cls.__name__} has no block class")
            return
        kind = base.removesuffix("Block").lower()
        for method in _FORBIDDEN[base]:
            owner = next((k for k in mro if method in k.__dict__), None)
            if owner:
                self.report(
                    owner.__dict__[method],
                    "error",
                    "method",
                    f"{owner.__name__} is a {kind} block and cannot have {method}()",
                )
        for method in _REQUIRED[base]:
            if not any(method in k.__dict__ for k in mro):
                self.report(
                    cls,
                    "error",
                    "method",
                    f"{cls.__name__} is a {kind} block and needs {method}()",
                )

        for klass in mro:
            for method, function in klass.__dict__.items():
                if not inspect.isfunction(function):
                    continue
                if method in _EXTENDS:
                    parent = next(
                        (
                            k.__dict__[method]
                            for k in klass.__mro__[1:]
                            if method in k.__dict__
                        ),
                        None,
                    )
                    if (
                        parent is not None
                        and not _is_trivial(parent)
                        and not _calls_parent(function, method)
                    ):
                        self.report(
                            function,
                            "error",
                            "super",
                            f"{klass.__name__}.{method}() does not call the parent's",
                        )
                if method.startswith("_") or method in _HOOKS:
                    continue
                if any(method in k.__dict__ for k in klass.__mro__[1:]):
                    continue
                close = difflib.get_close_matches(method, _HOOKS, n=1, cutoff=0.8)
                if close:
                    self.report(
                        function,
                        "warning",
                        "spelling",
                        f"{klass.__name__}.{method}() looks like a misspelling of "
                        f"{close[0]}()",
                    )

    def _docstrings(self, name: str, cls: type, mro: list[type], block: Any) -> None:
        doc = cls.__dict__.get("__doc__")
        owner = next((k for k in mro if "__init__" in k.__dict__), None)
        init = owner.__dict__["__init__"] if owner else None
        init_doc = inspect.getdoc(inspect.unwrap(init)) if init else None

        def warn(where: Any, message: str) -> None:
            self.report(where, "warning", "docstring", f"{name}: {message}")

        if not doc:
            warn(cls, "the class has no docstring")
        if init and not init_doc:
            warn(init, "__init__ has no docstring")

        doc = inspect.cleandoc(doc or "")
        fields = _fields(doc)
        if doc:
            self._port_table(name, cls, mro, block, doc)

        if owner and init:
            documented = {
                arg for arg, _ in _fields(f"{doc}\n{init_doc}").get("param", [])
            }
            own = {
                p.name
                for p in inspect.signature(init).parameters.values()
                if p.kind not in (p.VAR_POSITIONAL, p.VAR_KEYWORD)
            } - _NOT_PARAMS
            accepted = set(self.library.parameters(name)) | _NOT_PARAMS
            accepted |= set(inspect.signature(init).parameters)
            for arg in sorted(own - documented):
                warn(init, f"argument {arg} has no :param:")
            for arg in sorted(documented - accepted - {""}):
                warn(init, f":param {arg}: is not an argument of the block")

        blockname = [
            m for m in re.findall(r":blockname:`([^`]*)`", doc) if m.strip() != ""
        ]
        if not blockname:
            warn(cls, "the class docstring has no :blockname:")
        elif blockname[0] != name:
            warn(cls, f":blockname: says {blockname[0]}")

        for field in ("inputs", "outputs", "states"):
            if field not in fields:
                warn(cls, f"the class docstring has no :{field}:")

        # its states are those of the blocks inside a subsystem
        if "states" in fields and cls.__mro__[1].__name__ != "SubsystemBlock":
            said = fields["states"][0][1]
            if said.isdigit() and block is not None:
                actual = block.nstates + block.ndstates
                if int(said) != actual:
                    warn(cls, f":states: says {said}, the block has {actual}")

    def _port_table(
        self, name: str, cls: type, mro: list[type], block: Any, doc: str
    ) -> None:
        def warn(message: str) -> None:
            self.report(cls, "warning", "docstring", f"{name}: {message}")

        rows = next(
            (
                table
                for table in _list_tables(doc)
                if table and [c.lower() for c in table[0]] == _PORT_HEADER
            ),
            None,
        )
        if rows is None:
            warn(
                "the class docstring has no port table, a list-table headed "
                "Port type, Port number, Types, Description"
            )
            return

        ports: dict[str, list[str]] = {"input": [], "output": []}
        for i, row in enumerate(rows[1:], 1):
            if len(row) != len(_PORT_HEADER):
                warn(f"port table row {i} has {len(row)} columns, not 4")
            elif row[0].lower() not in ports:
                warn(f"port table row {i} is neither Input nor Output")
            else:
                # the number may be followed by the port's name, "0, ``X``"
                ports[row[0].lower()].append(row[1].split(",")[0].strip())

        fields = _fields(doc)
        for side, count in (("input", "nin"), ("output", "nout")):
            declared = next(
                (k.__dict__[count] for k in mro if count in k.__dict__), None
            )
            field = f":{side}s:"
            said = fields[f"{side}s"][0][1] if f"{side}s" in fields else None
            if said is None or not isinstance(declared, int):
                continue  # reported elsewhere
            numbers = ports[side]
            said = re.sub(r"\s*\[.*\]$", "", said)  # "1 [ndarray(N)]"
            # "1", "1 or 2"; anything else, such as N, says the number varies
            choices = (
                [int(n) for n in re.split(r"\s+or\s+", said)]
                if re.fullmatch(r"\d+(\s+or\s+\d+)*", said)
                else []
            )
            if not choices:
                if declared != -1:
                    warn(f"{field} says {said}, but {count} is {declared} and not -1")
                if numbers and all(n.isdigit() for n in numbers):
                    warn(f"{field} says {said}, but the port table's {side}s are fixed")
                continue

            actual = getattr(block, count) if block is not None else declared
            if declared not in (-1, *choices):
                warn(f"{field} says {said}, but {count} is {declared}")
            elif actual >= 0 and actual not in choices:
                warn(f"{field} says {said}, but the block has {actual}")
            elif (declared == -1) != (len(choices) > 1):
                # -1 is for a count that can differ, and only for that
                warn(f"{field} says {said}, but {count} is {declared}")
            if numbers != [str(i) for i in range(max(choices))]:
                warn(
                    f"{field} says {said}, but the port table's {side}s are "
                    f"{', '.join(numbers) or 'missing'}"
                )

    def _ports(self, cls: type, mro: list[type], block: Any) -> None:
        for klass in mro:
            for wrong, right in _WRONG_NAMES.items():
                if wrong in klass.__dict__:
                    self.report(
                        klass,
                        "error",
                        "port-names",
                        f"{klass.__name__}: class variable {wrong} is ignored, "
                        f"use {right}",
                    )

        for count, labels, side in (
            ("nin", "inlabels", "input"),
            ("nout", "outlabels", "output"),
        ):
            declared = next(
                (k.__dict__[count] for k in mro if count in k.__dict__), None
            )
            if declared is None:
                self.report(
                    cls,
                    "error",
                    "ports",
                    f"{cls.__name__} does not declare the class variable {count}",
                )
            elif not isinstance(declared, int) or declared < -1:
                self.report(
                    cls,
                    "error",
                    "ports",
                    f"{cls.__name__}: {count} must be an integer, or -1 if it varies",
                )

            names = next(
                (k.__dict__[labels] for k in mro if labels in k.__dict__), None
            )
            if block is not None:
                number = getattr(block, count)
                names = block._inport_names if side == "input" else block._outport_names
            else:
                number = declared if isinstance(declared, int) else -1
            if names is None:
                if self.portnames and number >= 2:
                    self.report(
                        cls,
                        "warning",
                        "port-names",
                        f"{cls.__name__} has {number} {side}s and no names for them",
                    )
                continue
            if number >= 0 and len(names) != number:
                self.report(
                    cls,
                    "error",
                    "port-names",
                    f"{cls.__name__} has {len(names)} {side} names for {number} {side}s",
                )
            if len(set(names)) != len(names):
                self.report(
                    cls,
                    "error",
                    "port-names",
                    f"{cls.__name__} has repeated {side} names",
                )
            if block is not None:
                for clash in sorted(set(names) & set(block._parameters)):
                    self.report(
                        cls,
                        "error",
                        "port-names",
                        f"{cls.__name__}: {clash} is both a parameter and an {side} name",
                    )

    def _parameters(self, name: str, cls: type, mro: list[type], block: Any) -> None:
        init = next(
            (k.__dict__["__init__"] for k in mro if "__init__" in k.__dict__), None
        )
        for arg in sorted(_arguments(mro) - set(block._parameters)):
            self.report(
                _argument_lines(init, arg),
                "error",
                "parameter",
                f"{name}: argument {arg} is not registered with add_param",
            )

    def _icon(self, cls: type) -> None:
        source = inspect.getsourcefile(cls)
        if source is None:
            return
        icon = Path(source).parent / "Icons" / f"{cls.__name__.lower()}.png"
        if not icon.exists():
            self.report(
                cls, "warning", "icon", f"{cls.__name__} has no icon Icons/{icon.name}"
            )

    # -------------------------------------------------------------- modules

    def check_module(self, module: str, path: Path) -> bool:
        """
        Check that a module of blocks can be imported and hides no block.

        :param module: the module's name
        :param path: its file
        :return: whether it could be imported
        """
        try:
            tree = ast.parse(path.read_text(encoding="utf-8-sig"))
        except SyntaxError as err:
            self.report(
                (_show(path), err.lineno or 1),
                "error",
                "load",
                f"{module} cannot be loaded: {err.msg}",
            )
            return False
        self._hidden(tree.body, path, nested=False)
        try:
            _quietly(lambda: importlib.import_module(module))
        except Exception as err:
            self.report(
                (_show(path), 1),
                "error",
                "load",
                f"{module} cannot be loaded: {_brief(err)}",
            )
            return False
        return True

    def _hidden(self, body: list[ast.stmt], path: Path, nested: bool) -> None:
        """Find block classes inside a statement, which discovery cannot see."""
        for node in body:
            if isinstance(node, ast.ClassDef):
                bases = [getattr(b, "id", getattr(b, "attr", "")) for b in node.bases]
                if nested and any(b.endswith("Block") for b in bases):
                    self.report(
                        (_show(path), node.lineno),
                        "error",
                        "hidden",
                        f"{node.name} is inside another statement, so the block "
                        "library does not see it",
                    )
            elif isinstance(node, (ast.If, ast.Try, ast.With, ast.For, ast.While)):
                for attribute in ("body", "orelse", "finalbody"):
                    self._hidden(getattr(node, attribute, []), path, nested=True)
                for handler in getattr(node, "handlers", []):
                    self._hidden(handler.body, path, nested=True)


def modules(library: Library) -> dict[str, Path]:
    """Every module in the folders that blocks were loaded from."""
    folders: dict[Path, str] = {}
    for info in library.blocks.values():
        package = info["module"].rsplit(".", 1)[0]
        for folder in info["path"]:
            folders[Path(folder)] = package
    return {
        f"{package}.{file.stem}": file
        for folder, package in folders.items()
        for file in sorted(folder.glob("*.py"))
        if not file.stem.startswith("_")
    }


def select(
    names: list[str], library: Library, found: dict[str, Path]
) -> tuple[list[str], list[str], list[str]]:
    """
    The block types and modules that the command line asks for.

    :return: block types, modules, and the names that matched nothing
    """
    blocks = [n for n, info in library.blocks.items() if not info.get("deprecated")]
    if not names:
        return blocks, list(found), []
    wanted: dict[str, None] = {}
    checked: dict[str, None] = {}
    unknown = []
    for name in names:
        if name.upper() in library.blocks:
            wanted[name.upper()] = None
            continue
        # a module, by its full name, its last part, or its package
        matches = [
            m
            for m in found
            if m == name or m.rsplit(".", 1)[1] == name or m.startswith(f"{name}.")
        ]
        if not matches:
            unknown.append(name)
        for module in matches:
            checked[module] = None
            wanted.update(
                dict.fromkeys(
                    b for b in blocks if library.blocks[b]["module"] == module
                )
            )
    return list(wanted), list(checked), unknown


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="blocklint",
        description="Check the blocks in the bdsim block library, including those "
        "of installed toolboxes and of folders named by BDSIMPATH.",
        epilog="Exit status is 0 if there are no errors, 1 if there are, and 2 if a "
        "name matched nothing.",
    )
    parser.add_argument(
        "names",
        nargs="*",
        metavar="name",
        help="a block (GAIN) or a module (sinks, bdsim.blocks.sinks, "
        "roboticstoolbox) to check, default is everything",
    )
    parser.add_argument(
        "-p",
        "--portnames",
        action="store_true",
        help="warn about blocks with two or more inputs or outputs and no names",
    )
    parser.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        help="report errors only",
    )
    return parser


def _count(n: int, noun: str) -> str:
    return f"{n} {noun}{'' if n == 1 else 's'}"


def main(argv: list[str] | None = None) -> int:
    """Entry point of the ``blocklint`` command."""
    args = _parser().parse_args(argv)
    os.environ["MPLBACKEND"] = "Agg"
    library = Library()
    found = modules(library)
    blocks, checked, unknown = select(args.names, library, found)
    for name in unknown:
        print(f"blocklint: no block or module called {name}", file=sys.stderr)

    checker = Checker(library, portnames=args.portnames)
    broken = {m for m in checked if not checker.check_module(m, found[m])}
    tested = [b for b in blocks if library.blocks[b]["module"] not in broken]
    for name in tested:
        try:
            checker.check(name)
        except Exception as err:  # a third party's block must not stop the run
            checker.report(
                (str(library.blocks[name]["module"]), 1),
                "error",
                "load",
                f"{name} could not be checked: {_brief(err)}",
            )

    count = {"error": 0, "warning": 0, "note": 0}
    for problem in sorted(checker.problems, key=lambda p: (p.path, p.line)):
        count[problem.severity] += 1
        if not args.quiet or problem.severity == "error":
            print(problem)
    if not args.quiet:
        print(
            f"{_count(len(tested), 'block')} checked: {_count(count['error'], 'error')}, "
            f"{_count(count['warning'], 'warning')}, {count['note']} not tested"
        )
    return 2 if unknown else (1 if count["error"] else 0)


if __name__ == "__main__":
    raise SystemExit(main())
