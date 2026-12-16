"""
``bdlint``: check ``.bd`` block diagram files, and optionally fix them.

The check is static: it reads the file and compares it with the block library.
A block is constructed, from the values written in the file, only when doing so
evaluates nothing from the file.  ``--load`` goes further and loads the diagram,
which runs the script named by the ``MAIN`` block and any ``=expression``.
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import difflib
import importlib
import inspect
import io
import json
import os
import runpy
import sys
import types
import typing
import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bdsim.bin._jsonpos import Node, Source

# parameters that decide how many ports a block has
_PORT_PARAMS = {"nin", "nout", "signs", "ops", "n", "enable", "vector", "labels"}
# constructor arguments that a file cannot set
_NOT_PARAMS = {"self", "bd", "type", "blockclass"}


@dataclass
class Problem:
    """One thing wrong with a file."""

    offset: int
    severity: str  # "error" or "warning"
    code: str
    message: str
    fixable: bool = False


def _is_expression(value: Any) -> bool:
    """Whether ``bdload`` would evaluate this parameter value."""
    if not isinstance(value, str):
        return False
    if value.startswith("="):
        return True
    # bdload also tries to evaluate a plain string; a lone name is left as text
    try:
        tree = ast.parse(value, mode="eval").body
    except SyntaxError:
        return False
    return not isinstance(tree, (ast.Name, ast.Constant))


def _may_be_variable(value: Any, hint: Any) -> bool:
    """
    Whether a string could name a variable of the main script, which ``bdload``
    would replace with its value.
    """
    return isinstance(value, str) and value.isidentifier() and hint is not str


def _calls_bdload(script: Path) -> bool:
    """
    Whether a script calls ``bdload``.  One that does not cannot be used to load a
    diagram, and running it could start a simulation of its own.
    """
    try:
        tree = ast.parse(script.read_text())
    except (SyntaxError, UnicodeDecodeError, OSError):
        return True  # running it will say what is wrong
    return any(
        isinstance(node, ast.Call)
        and getattr(node.func, "id", getattr(node.func, "attr", None)) == "bdload"
        for node in ast.walk(tree)
    )


class Library:
    """What the installed block library knows about each block type."""

    def __init__(self) -> None:
        from bdsim import BDSim

        with _argv([sys.argv[0]]):  # BDSim reads the command line
            self.sim = BDSim(graphics=False, banner=False, quiet=True)
        self.blocks: dict[str, dict] = self.sim._blocklibrary or {}

    def cls(self, block_type: str) -> type:
        info = self.blocks[block_type]
        return getattr(importlib.import_module(info["module"]), info["classname"])

    def replacement(self, block_type: str) -> str | None:
        """The type that replaces a deprecated one, or None if not deprecated."""
        if not self.blocks[block_type].get("deprecated"):
            return None
        new = self.cls(block_type).__mro__[1].__name__.upper()
        return new if new in self.blocks else None

    def parameters(self, block_type: str) -> dict[str, Any]:
        """
        The constructor arguments of a block, following ``**kwargs`` up the classes.

        :return: the annotation of each argument, by name
        """
        found: dict[str, Any] = {}
        for klass in self.cls(block_type).__mro__:
            init = klass.__dict__.get("__init__")
            if init is None:
                continue
            signature = inspect.signature(init, follow_wrapped=True)
            try:
                hints = typing.get_type_hints(init)
            except Exception:
                hints = {}
            variadic = False
            for name, p in signature.parameters.items():
                if p.kind is p.VAR_KEYWORD:
                    variadic = True
                elif p.kind is not p.VAR_POSITIONAL and name not in _NOT_PARAMS:
                    found.setdefault(name, hints.get(name))
            if not variadic or klass.__name__ == "Block":
                break
        return found


def _wrong_type(value: Any, hint: Any) -> str | None:
    """The expected type, if a literal plainly does not have it."""
    origin = typing.get_origin(hint)
    if origin not in (None, typing.Union, getattr(types, "UnionType", None)):
        return None  # a container or a Literal
    args = typing.get_args(hint) or (hint,)
    wanted = [a for a in args if a is not type(None)]
    if not wanted or any(a not in (bool, int, float, str) for a in wanted):
        return None  # too rich a type to judge from here
    allowed = set(wanted)
    if float in allowed:
        allowed.add(int)
    if type(value) in allowed:
        return None
    return " or ".join(a.__name__ for a in wanted)


class Linter:
    """Check one ``.bd`` file and work out the edits that would fix it."""

    def __init__(self, path: Path, library: Library, text: str | None = None) -> None:
        self.path = path
        self.library = library
        self.text = path.read_text() if text is None else text
        self.problems: list[Problem] = []
        self.edits: list[tuple[int, int, str]] = []
        self.source: Source | None = None

    def report(
        self,
        node: Node | None,
        severity: str,
        code: str,
        message: str,
        fix: str | None = None,
    ) -> None:
        """
        Record a problem.  ``fix``, if given, is the new text for ``node``; a
        string value must already be in JSON form.
        """
        offset = node.start if node else 0
        self.problems.append(
            Problem(offset, severity, code, message, fixable=fix is not None)
        )
        if fix is not None and node is not None:
            self.edits.append((node.start, node.end, fix))

    def fixed(self) -> str:
        """The text with all the fixes applied."""
        text = self.text
        for start, end, new in sorted(self.edits, reverse=True):
            text = text[:start] + new + text[end:]
        return text

    def lines(self) -> list[str]:
        """The problems, as ``file:line:column: severity: message``."""
        out = []
        for p in sorted(self.problems, key=lambda p: p.offset):
            line, column = self.source.position(p.offset) if self.source else (1, 1)
            fixable = " (fixable)" if p.fixable else ""
            out.append(
                f"{self.path}:{line}:{column}: {p.severity}: {p.message}"
                f" [{p.code}]{fixable}"
            )
        return out

    # ------------------------------------------------------------------ #

    def check(self) -> None:
        try:
            self.source = Source(self.text)
        except json.JSONDecodeError as err:
            self.problems.append(Problem(err.pos, "error", "json", err.msg))
            self.source = None
            return
        root = self.source.root
        blocks, wires = root.get("blocks"), root.get("wires")
        if blocks is None or wires is None:
            self.report(root, "error", "format", "no 'blocks' or 'wires' list")
            return

        self._sockets: dict[int, tuple[int, str]] = {}  # id -> (block, "in"/"out")
        try:
            self._check_blocks(blocks)
            self._check_wires(blocks, wires)
        except (KeyError, TypeError, IndexError, AttributeError) as err:
            self.report(root, "error", "format", f"not a .bd file: missing {err}")
            self.edits.clear()

    def _check_blocks(self, blocks: Node) -> None:
        titles: dict[str, int] = {}
        for index, block in enumerate(blocks.children):
            for direction, key in (("in", "inputs"), ("out", "outputs")):
                for socket in block[key].children:
                    ident = socket["id"].value
                    if ident in self._sockets:
                        self.report(
                            socket, "error", "socket-id", f"socket id {ident} reused"
                        )
                    self._sockets[ident] = (index, direction)

            block_type = block["block_type"].value
            if block_type == "CONNECTOR":
                continue
            if block_type == "MAIN":
                self._check_main(block)
                continue

            title = block["title"].value
            if title in titles:
                self.report(
                    block["title"],
                    "error",
                    "duplicate-name",
                    f"two blocks are called '{title}'",
                )
            titles[title] = index
            self._check_block(block, title, block_type)

    def _check_block(self, block: Node, title: str, block_type: str) -> None:
        library = self.library
        where = f"block '{title}'"
        type_node = block["block_type"]

        for key, num in (("inputs", "inputsNum"), ("outputs", "outputsNum")):
            count = len(block[key].children)
            if block.get(num) is not None and block[num].value != count:
                self.report(
                    block[num],
                    "error",
                    "port-count",
                    f"{where}: {num} is {block[num].value} but it has {count} {key}",
                    fix=str(count),
                )

        if block_type not in library.blocks:
            same = [t for t in library.blocks if t.upper() == block_type.upper()]
            close = difflib.get_close_matches(block_type, library.blocks, n=1)
            hint = f", did you mean {close[0]}?" if close else ""
            self.report(
                type_node,
                "error",
                "unknown-block",
                f"{where}: no block of type {block_type}{hint}",
                fix=json.dumps(same[0]) if len(same) == 1 else None,
            )
            return

        new = library.replacement(block_type)
        if new is not None:
            self.report(
                type_node,
                "warning",
                "deprecated-block",
                f"{where}: {block_type} is deprecated, use {new}",
                fix=json.dumps(new),
            )
            block_type = new

        params = self._check_parameters(block, where, block_type)
        if params is not None:
            self._check_construction(block, where, title, block_type, params)

    def _check_parameters(
        self, block: Node, where: str, block_type: str
    ) -> dict[str, Any] | None:
        """
        Check the names and types of the parameters.

        :return: the parameters as ``bdload`` would pass them, or None if a name
            is wrong, so that the block cannot be constructed
        """
        assert self.source is not None
        known = self.library.parameters(block_type)
        common = self.library.parameters("GAIN")  # every block takes Block's own
        array = block["parameters"]
        params: dict[str, Any] = {}
        seen: dict[str, Any] = {}
        drop: set[int] = set()
        good = True

        for k, pair in enumerate(array.children):
            name, value = pair[0].value, pair[1].value
            if name in seen:
                same = seen[name] == value
                if same:
                    drop.add(k)
                self.problems.append(
                    Problem(
                        pair.start,
                        "warning" if same else "error",
                        "duplicate-parameter",
                        f"{where}: parameter '{name}' is given twice"
                        + ("" if same else " with different values"),
                        fixable=same,
                    )
                )
            seen[name] = value

            if name == "blockargs":
                for key in value or {}:
                    if key not in known and key not in common:
                        self.report(
                            pair[1],
                            "error",
                            "unknown-parameter",
                            f"{where}: {block_type} has no option '{key}'",
                        )
                        good = False
                params.update(value or {})
                continue

            if name not in known:
                if value is None:
                    # bdload passes it anyway, and the constructor refuses it
                    drop.add(k)
                    self.problems.append(
                        Problem(
                            pair.start,
                            "error",
                            "unknown-parameter",
                            f"{where}: {block_type} has no parameter '{name}' "
                            "(it is null, so it can be removed)",
                            fixable=True,
                        )
                    )
                    continue
                same_name = [n for n in known if n.lower() == name.lower()]
                close = difflib.get_close_matches(name, known, n=1, cutoff=0.75)
                hint = f", did you mean '{close[0]}'?" if close else ""
                self.report(
                    pair[0],
                    "error",
                    "unknown-parameter",
                    f"{where}: {block_type} has no parameter '{name}'{hint}",
                    fix=json.dumps(same_name[0]) if len(same_name) == 1 else None,
                )
                good = False
                continue

            if value is not None and not _is_expression(value):
                expected = _wrong_type(value, known[name])
                if expected:
                    self.report(
                        pair[1],
                        "warning",
                        "parameter-type",
                        f"{where}: parameter '{name}' should be {expected}, "
                        f"not {type(value).__name__} {value!r}",
                    )
            params[name] = value

        self.edits += self.source.removals(array, drop)
        return params if good else None

    def _check_construction(
        self,
        block: Node,
        where: str,
        title: str,
        block_type: str,
        params: dict[str, Any],
    ) -> None:
        """
        Construct the block, if that evaluates nothing from the file, to check the
        values of its parameters and the number of its ports.
        """
        if block_type == "SUBSYSTEM":
            self._check_subsystem(block, where, params)
            return

        expressions = {k for k, v in params.items() if _is_expression(v)}
        if expressions & _PORT_PARAMS:
            return
        literal = {k: v for k, v in params.items() if k not in expressions}
        known = self.library.parameters(block_type)
        # values that only the main script knows
        expressions |= {
            k for k, v in literal.items() if _may_be_variable(v, known.get(k))
        }
        if block_type == "SCOPE" and "nin" not in literal:
            literal["nin"] = len(block["inputs"].children)  # as bdload does
        literal.pop("name", None)

        try:
            with warnings.catch_warnings(), contextlib.redirect_stdout(io.StringIO()):
                warnings.simplefilter("ignore")
                bd = self.library.sim.blockdiagram()
                made = self.library.cls(block_type)(name=title, bd=bd, **literal)
        except Exception as err:
            if not expressions:  # otherwise it may be the missing values
                self.report(
                    block["parameters"],
                    "error",
                    "bad-parameters",
                    f"{where}: {block_type} cannot be created: {err}",
                )
            return

        for key, want, word in (
            ("inputs", made.nin, "input"),
            ("outputs", made.nout, "output"),
        ):
            have = len(block[key].children)
            if want != have:
                self.report(
                    block[key],
                    "error",
                    "port-count",
                    f"{where}: {block_type} with these parameters has {want} "
                    f"{word}(s), the file has {have}",
                )

    def _check_subsystem(self, block: Node, where: str, params: dict[str, Any]) -> None:
        subsys = params.get("subsys")
        if subsys is None:
            self.report(
                block["parameters"],
                "error",
                "subsystem",
                f"{where}: no subsystem file or module is given",
            )
        elif str(subsys).endswith(".bd") and not Path(subsys).is_file():
            # bdload looks for it from the current directory
            self.report(
                block["parameters"],
                "error",
                "subsystem",
                f"{where}: no file '{subsys}' in the current directory",
            )

    def _check_main(self, block: Node) -> None:
        """The script a MAIN block names must exist, spelled exactly."""
        pair = block["parameters"].children[0]
        value = pair[1].value
        if not value:
            self.report(
                pair[1], "error", "main-script", "the main block names no script"
            )
            return

        stripped = value.lstrip("=")
        # bdedit looks beside the .bd file, and supplies the .py
        folder = self.path.resolve().parent
        if Path(stripped).is_absolute():
            folder = Path(stripped).parent
        wanted = Path(stripped).with_suffix(".py").name
        names = os.listdir(folder) if folder.is_dir() else []
        if wanted in names:
            actual = wanted
        else:
            matches = [n for n in names if n.lower() == wanted.lower()]
            if len(matches) != 1:
                self.report(
                    pair[1], "error", "main-script", f"no script '{wanted}' beside it"
                )
                return
            actual = matches[0]

        if not _calls_bdload(folder / actual):
            self.report(
                pair[1],
                "warning",
                "main-script",
                f"main script '{actual}' never calls bdload()",
            )

        new = stripped
        if actual != wanted:
            new = new.replace(Path(stripped).stem, Path(actual).stem)
        if new != value:
            what = []
            if stripped != value:
                what.append("has a stray '='")
            if actual != wanted:
                what.append(f"differs in case from the file '{actual}'")
            self.report(
                pair[1],
                "error",
                "main-script",
                f"main script '{value}' {' and '.join(what)}",
                fix=json.dumps(new),
            )

    def _check_wires(self, blocks: Node, wires: Node) -> None:
        assert self.source is not None
        sockets = self._sockets
        feeds: dict[int, int] = {}  # input socket -> output socket
        used: set[int] = set()
        drop: set[int] = set()

        for k, wire in enumerate(wires.children):
            start, end = wire["start_socket"], wire["end_socket"]
            missing = [n for n in (start, end) if n.value not in sockets]
            if missing:
                drop.add(k)
                self.problems.append(
                    Problem(
                        missing[0].start,
                        "error",
                        "dangling-wire",
                        "wire has an end that is not connected to any block",
                        fixable=True,
                    )
                )
                continue

            a, b = start.value, end.value
            kinds = sockets[a][1], sockets[b][1]
            if kinds == ("in", "out"):
                self.report(
                    start, "error", "reversed-wire", "wire runs from input to output"
                )
                self.problems[-1].fixable = True
                self.edits.append((start.start, start.end, str(b)))
                self.edits.append((end.start, end.end, str(a)))
                a, b = b, a
            elif kinds != ("out", "in"):
                self.report(wire, "error", "bad-wire", f"wire joins two {kinds[0]}puts")
                continue

            if b in feeds:
                if feeds[b] == a:
                    drop.add(k)
                    self.problems.append(
                        Problem(
                            wire.start,
                            "warning",
                            "duplicate-wire",
                            "wire repeats an earlier one",
                            fixable=True,
                        )
                    )
                else:
                    into = blocks[sockets[b][0]].get("title")
                    title = into.value if into else "CONNECTOR"
                    self.report(
                        wire,
                        "error",
                        "multiple-wires",
                        f"block '{title}': an input has more than one wire",
                    )
                continue
            feeds[b] = a
            used.add(a)

        self.edits += self.source.removals(wires, drop)

        for block in blocks.children:
            title_node = block.get("title")
            title = title_node.value if title_node else block["block_type"].value
            for port, socket in enumerate(block["inputs"].children):
                if socket["id"].value not in feeds:
                    self.report(
                        socket,
                        "error",
                        "unconnected-input",
                        f"block '{title}': input {port} has no wire",
                    )
            for port, socket in enumerate(block["outputs"].children):
                if socket["id"].value not in used:
                    self.report(
                        socket,
                        "warning",
                        "unconnected-output",
                        f"block '{title}': output {port} has no wire",
                    )


# ---------------------------------------------------------------------- #


@contextlib.contextmanager
def _argv(argv: list[str]):
    saved = sys.argv
    sys.argv = argv
    try:
        yield
    finally:
        sys.argv = saved


class _Loaded(BaseException):
    """Stops a main script once its diagram has loaded."""


def load(path: Path, library: Library) -> str | None:
    """
    Load and compile the diagram, running the script its ``MAIN`` block names as
    far as that script's call of ``bdload``.

    :param path: the ``.bd`` file
    :return: what went wrong, or None

    This runs code from the script and from the file.
    """
    import bdsim
    import bdsim.blockdiagram

    real = bdsim.blockdiagram.bdload
    path = path.resolve()

    def stand_in(bd: Any, filename: Any, *args: Any, **kwargs: Any) -> Any:
        kwargs.setdefault("allow_eval", True)
        bd = real(bd, str(path), *args, **kwargs)
        if bd.compile() is False:
            raise RuntimeError("the diagram does not compile")
        raise _Loaded

    script = None
    model = json.loads(path.read_text())
    for block in model["blocks"]:
        if block["block_type"] == "MAIN":
            name = dict(block["parameters"]).get("file name")
            if not name:
                return "the main block names no script"
            script = path.parent / Path(name.lstrip("=")).with_suffix(".py")
            if not script.is_file():
                return f"no script '{script.name}' beside it"
            if not _calls_bdload(script):
                return f"{script.name} never calls bdload, so it was not run"

    output = io.StringIO()
    saved_path, saved_cwd = list(sys.path), os.getcwd()
    saved_backend = os.environ.get("MPLBACKEND")
    os.environ["MPLBACKEND"] = "Agg"
    bdsim.bdload = bdsim.blockdiagram.bdload = stand_in  # type: ignore[assignment]
    try:
        os.chdir(path.parent)
        with contextlib.redirect_stdout(output), warnings.catch_warnings():
            warnings.simplefilter("ignore")
            if script is None:
                with _argv([sys.argv[0]]):
                    stand_in(library.sim.blockdiagram(), path)
            else:
                sys.path.insert(0, str(script.parent))
                with _argv([str(script)]):
                    runpy.run_path(str(script), run_name="__main__")
        return f"{script.name if script else path.name} never called bdload"
    except _Loaded:
        return None
    except (Exception, SystemExit) as err:
        message = str(err).split("\nTriggered by")[0]
        return f"{type(err).__name__}: {message}"
    finally:
        bdsim.bdload = bdsim.blockdiagram.bdload = real  # type: ignore[assignment]
        os.chdir(saved_cwd)
        sys.path[:] = saved_path
        if saved_backend is None:
            del os.environ["MPLBACKEND"]
        else:
            os.environ["MPLBACKEND"] = saved_backend


# ---------------------------------------------------------------------- #


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bdlint",
        description="Check .bd block diagram files, and optionally fix them.",
        epilog=(
            "Problems are reported as file:line:column.  Only problems with one "
            "right answer are marked (fixable); the rest are yours to sort out.\n\n"
            "exit status: 0 no errors, 1 errors remain, 2 bad usage or unreadable file\n\n"
            "examples:\n"
            "  bdlint model.bd             check\n"
            "  bdlint -d *.bd              show what --fix would change\n"
            "  bdlint -f -l model.bd       fix, then load the result"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        add_help=False,
    )
    # keep these in alphabetical order, it is the order of the help
    parser.add_argument(
        "-d",
        "--diff",
        action="store_true",
        help="show the changes --fix would make, as a unified diff; "
        "on its own nothing is written",
    )
    parser.add_argument(
        "-f", "--fix", action="store_true", help="rewrite files to fix what can be"
    )
    parser.add_argument(
        "-h", "--help", action="help", help="show this message and exit"
    )
    parser.add_argument(
        "-l",
        "--load",
        action="store_true",
        help="also load and compile each diagram, running its main script up to "
        "bdload().  This runs code: only use it on files you trust",
    )
    parser.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        help="report errors only, not warnings or the summary",
    )
    parser.add_argument("files", nargs="+", metavar="FILE", help=".bd files to check")
    return parser


def main(argv: list[str] | None = None) -> int:
    """Entry point of the ``bdlint`` command."""
    args = _parser().parse_args(argv)
    library = Library()
    status = 0
    errors = warnings_ = fixed = 0

    for name in args.files:
        path = Path(name)
        try:
            linter = Linter(path, library)
        except (OSError, UnicodeDecodeError) as err:
            print(f"bdlint: {name}: {err}", file=sys.stderr)
            status = 2
            continue
        linter.check()
        new = linter.fixed()

        if args.diff and new != linter.text:
            sys.stdout.writelines(
                difflib.unified_diff(
                    linter.text.splitlines(keepends=True),
                    new.splitlines(keepends=True),
                    fromfile=name,
                    tofile=f"{name} (fixed)",
                )
            )
            print()

        if args.fix and new != linter.text:
            path.write_text(new)
            fixed += sum(p.fixable for p in linter.problems)
            linter = Linter(path, library)  # report what is left
            linter.check()

        for problem, line in zip(
            sorted(linter.problems, key=lambda p: p.offset), linter.lines()
        ):
            if problem.severity == "error":
                errors += 1
            else:
                warnings_ += 1
                if args.quiet:
                    continue
            print(line)

        if args.load:
            failure = load(path, library)
            if failure:
                errors += 1
                print(f"{name}:1:1: error: load failed: {failure} [load]")

    if not args.quiet:
        done = f", {fixed} fixed" if args.fix else ""
        print(
            f"bdlint: {len(args.files)} file(s), {errors} error(s), "
            f"{warnings_} warning(s){done}"
        )
    return status or (1 if errors else 0)


if __name__ == "__main__":
    raise SystemExit(main())
