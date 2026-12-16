"""Tests for blocklint, the checker of block classes."""

import contextlib
import io
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

from bdsim import BDSim
from bdsim.bin import blocklint

MODULE = '''
from bdsim.block import FunctionBlock, SourceBlock


class Tidy(FunctionBlock):
    """
    :blockname:`TIDY`

    :inputs: 1 [float]
    :outputs: 1
    :states: 0

    .. list-table::
        :header-rows: 1

        *   - Port type
            - Port number
            - Types
            - Description
        *   - Input
            - 0, ``u``
            - float
            - a list in a cell:

              - is not another cell
        *   - Output
            - 0
            - float
            - gain times the input
    """

    nin = 1
    nout = 1

    def __init__(self, k: float = 2.0, **blockargs):
        """
        :param k: gain
        """
        super().__init__(**blockargs)
        self.k = k
        self.add_param("k")

    def output(self, t, u, x):
        return [self.k * u[0]]


class Untidy(FunctionBlock):
    """
    :blockname:`WRONG`

    :inputs: 2
    :outputs: 1

    .. list-table::

        * - Port type
          - Port number
          - Types
          - Description
        * - Input
          - 0
          - float
          - x
        * - Input
          - 1
          - float
          - y
        * - Output
          - 0
          - float
    """

    nin = 1
    nout = 2
    onames = ("a", "b")

    def __init__(self, k: float = 2.0, **blockargs):
        """
        :param gain: gain
        """
        super().__init__(**blockargs)
        self.k = k

    def output(self, t, u, x):
        return [u[0]]

    def reset(self):
        pass

    def ouput(self):
        pass


class Special(Tidy):
    def deriv(self, t, u, x):
        return x

    def check(self):
        pass


class Needy(SourceBlock):
    nin = 0
    nout = 1

    def __init__(self, widget, **blockargs):
        super().__init__(**blockargs)

    def output(self, t, u, x):
        return [0]


class Pair(FunctionBlock):
    nin = 2
    nout = 1

    def output(self, t, u, x):
        return [u[0]]


class Meant(FunctionBlock):  # blocklint: ignore[docstring, icon]
    nin = 1
    nout = 1

    def __init__(
        self,
        shape: str = "car",  # blocklint: ignore[parameter]
        other: int = 1,  # blocklint: ignore[docstring]
        **blockargs,
    ):
        super().__init__(**blockargs)

    def output(self, t, u, x):
        return [u[0]]


if True:

    class Hidden(FunctionBlock):
        pass
'''


class BlockLintTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory()
        blocks = Path(cls.folder.name) / "lintpkg" / "blocks"
        blocks.mkdir(parents=True)
        (blocks.parent / "__init__.py").write_text("")
        (blocks / "__init__.py").write_text("")
        (blocks / "things.py").write_text(textwrap.dedent(MODULE))
        (blocks / "broken.py").write_text("import no_such_module\n")
        sys.path.insert(0, cls.folder.name)
        with mock.patch.dict("os.environ", {"BDSIMPATH": "lintpkg"}):
            cls.everything = cls.run_tool("lintpkg")

    @classmethod
    def tearDownClass(cls):
        sys.path.remove(cls.folder.name)
        for name in [m for m in sys.modules if m.startswith("lintpkg")]:
            del sys.modules[name]
        cls.folder.cleanup()

    @staticmethod
    def run_tool(*args):
        out, err = io.StringIO(), io.StringIO()
        with (
            # the library is loaded once per process, so it must be loaded again
            mock.patch.object(BDSim, "_blocklibrary", None),
            mock.patch.object(BDSim, "_moduledicts", BDSim._moduledicts, create=True),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            status = blocklint.main(list(args))
        return status, out.getvalue(), err.getvalue()

    def run_lint(self, *args):
        with mock.patch.dict("os.environ", {"BDSIMPATH": "lintpkg"}):
            return self.run_tool(*args)

    def assertSays(self, text):
        self.assertIn(text, self.everything[1])

    def test_a_good_block_is_not_mentioned(self):
        status, out, _ = self.run_lint("TIDY")
        self.assertEqual(status, 0)
        self.assertEqual(out.count("[icon]"), 1)
        self.assertIn("1 block checked: 0 errors, 1 warning, 0 not tested", out)

    def test_status_is_one_when_there_are_errors(self):
        self.assertEqual(self.everything[0], 1)

    def test_methods(self):
        self.assertSays("Special is a function block and cannot have deriv()")
        self.assertSays("Untidy.ouput() looks like a misspelling of output()")
        self.assertSays("Special.check() does not call the parent's")

    def test_docstrings(self):
        self.assertSays("UNTIDY: :blockname: says WRONG")
        self.assertSays("UNTIDY: argument k has no :param:")
        self.assertSays("UNTIDY: :param gain: is not an argument of the block")
        self.assertSays("UNTIDY: the class docstring has no :states:")
        self.assertSays("UNTIDY: :blockname: says WRONG")
        self.assertSays("NEEDY: the class has no docstring")

    def test_port_table(self):
        self.assertSays("UNTIDY: :inputs: says 2, but nin is 1")
        self.assertSays("UNTIDY: port table row 3 has 3 columns, not 4")
        self.assertSays("UNTIDY: :outputs: says 1, but nout is 2")
        self.assertSays("PAIR: the class docstring has no :blockname:")

    def test_ports_and_parameters(self):
        self.assertSays("Untidy: class variable onames is ignored, use outlabels")
        self.assertSays("UNTIDY: argument k is not registered with add_param")

    def test_a_pragma_ignores_only_what_it_names(self):
        _, out, _ = self.run_lint("MEANT")
        self.assertNotIn("argument shape is not registered", out)
        self.assertNotIn("[icon]", out)
        # the wrong code on its line does not ignore it
        self.assertIn("argument other is not registered", out)

    def test_run(self):
        self.assertSays("UNTIDY: output returns 1 values for 2 outputs")
        self.assertSays("NEEDY not tested: no stand-in for argument widget")

    def test_modules(self):
        self.assertSays("lintpkg.blocks.broken cannot be loaded")
        self.assertSays("Hidden is inside another statement")

    def test_portnames_is_asked_for(self):
        message = "Pair has 2 inputs and no names for them"
        self.assertNotIn(message, self.everything[1])
        self.assertIn(message, self.run_lint("--portnames", "PAIR")[1])

    def test_quiet_reports_errors_only(self):
        _, out, _ = self.run_lint("-q", "lintpkg")
        self.assertIn(": error: ", out)
        self.assertNotIn(": warning: ", out)
        self.assertNotIn("checked:", out)

    def test_select_by_module(self):
        _, out, _ = self.run_lint("things")
        self.assertIn("6 blocks checked", out)
        self.assertNotIn("broken", out)

    def test_an_unknown_name(self):
        status, _, err = self.run_lint("NOSUCHBLOCK")
        self.assertEqual(status, 2)
        self.assertIn("no block or module called NOSUCHBLOCK", err)


if __name__ == "__main__":
    unittest.main()
