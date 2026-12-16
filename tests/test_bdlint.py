#!/usr/bin/env python3
"""The bdlint command: what it reports about a .bd file, what it fixes, and --load."""

import json
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

from bdsim.bin import bdlint


class Diagram:
    """Builds the dictionary of a .bd file."""

    def __init__(self):
        self.blocks, self.wires, self.ids = [], [], iter(range(1, 1000))

    def block(self, block_type, title, nin, nout, **params):
        sockets = {
            key: [{"id": next(self.ids), "index": i} for i in range(n)]
            for key, n in (("inputs", nin), ("outputs", nout))
        }
        block = {
            "id": next(self.ids),
            "block_type": block_type,
            "title": title,
            "inputsNum": nin,
            "outputsNum": nout,
            **sockets,
            "parameters": [list(p) for p in params.items()],
        }
        self.blocks.append(block)
        return block

    def wire(self, source, sink, port=0):
        self.wires.append(
            {
                "id": next(self.ids),
                "start_socket": source["outputs"][0]["id"],
                "end_socket": sink["inputs"][port]["id"],
            }
        )

    def text(self):
        return json.dumps({"blocks": self.blocks, "wires": self.wires}, indent=4)


def chain(**gain):
    """CONSTANT -> GAIN -> NULL, which has nothing wrong with it."""
    d = Diagram()
    c = d.block("CONSTANT", "c", 0, 1, value=1)
    g = d.block("GAIN", "g", 1, 1, **(gain or {"K": 2}))
    n = d.block("NULL", "n", 1, 0)
    d.wire(c, g)
    d.wire(g, n)
    return d


class LintTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.library = bdlint.Library()

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def lint(self, diagram):
        path = self.folder / "model.bd"
        path.write_text(diagram if isinstance(diagram, str) else diagram.text())
        linter = bdlint.Linter(path, self.library)
        linter.check()
        return linter

    def codes(self, linter):
        return sorted(p.code for p in linter.problems)

    def assertFixes(self, diagram, *codes):
        """These problems are found, and the fixed file has none."""
        linter = self.lint(diagram)
        self.assertEqual(self.codes(linter), sorted(codes))
        self.assertEqual(self.codes(self.lint(linter.fixed())), [])

    def test_clean(self):
        self.assertEqual(self.codes(self.lint(chain())), [])

    def test_line_number(self):
        linter = self.lint(chain(gamma=2))
        line = linter.text.splitlines().index(
            next(x for x in linter.text.splitlines() if '"gamma"' in x)
        )
        self.assertIn(f"model.bd:{line + 1}:", linter.lines()[0])

    def test_not_json(self):
        self.assertEqual(self.codes(self.lint("{")), ["json"])

    def test_unknown_parameter(self):
        self.assertEqual(self.codes(self.lint(chain(gamma=2))), ["unknown-parameter"])

    def test_wrong_case_and_null_parameters(self):
        self.assertFixes(
            chain(k=2, junk=None), "unknown-parameter", "unknown-parameter"
        )

    def test_repeated_parameter(self):
        d = chain()
        d.blocks[1]["parameters"] *= 3
        self.assertFixes(d, "duplicate-parameter", "duplicate-parameter")

    def test_parameter_type_and_value(self):
        self.assertEqual(
            self.codes(self.lint(chain(K=2, premul="no"))), ["parameter-type"]
        )
        d = chain()
        d.blocks[1]["block_type"] = "SUM"
        d.blocks[1]["parameters"] = [["signs", "+?"]]
        self.assertIn("bad-parameters", self.codes(self.lint(d)))

    def test_expressions_and_variables_are_not_judged(self):
        for value in ("=gain", "gain", "np.eye(2)", "(1, 2)"):
            with self.subTest(value=value):
                self.assertEqual(self.codes(self.lint(chain(K=value))), [])

    def test_port_count(self):
        d = chain()
        d.blocks[1]["inputsNum"] = 3
        self.assertFixes(d, "port-count")
        d = chain()
        d.blocks[1]["block_type"] = "SUM"
        d.blocks[1]["parameters"] = [["signs", "++"]]
        self.assertEqual(self.codes(self.lint(d)), ["port-count"])

    def test_block_types(self):
        d = chain()
        d.blocks[1]["block_type"] = "Gain"
        self.assertFixes(d, "unknown-block")
        d = Diagram()
        c = d.block("CONSTANT", "c", 0, 1, value=1)
        i = d.block("DINTEGRATOR", "i", 1, 1, clock="=clock")
        d.wire(c, i)
        d.wire(i, d.block("NULL", "n", 1, 0))
        self.assertFixes(d, "deprecated-block")

    def test_wires(self):
        d = chain()
        d.wires.append({"id": 900, "start_socket": 800, "end_socket": 801})
        d.wires.append(dict(d.wires[0]))
        self.assertFixes(d, "dangling-wire", "duplicate-wire")

        d = chain()
        w = d.wires[0]
        w["start_socket"], w["end_socket"] = w["end_socket"], w["start_socket"]
        self.assertFixes(d, "reversed-wire")

        d = chain()
        del d.wires[0]
        self.assertEqual(
            self.codes(self.lint(d)), ["unconnected-input", "unconnected-output"]
        )

    def test_main_script(self):
        (self.folder / "Model-main.py").write_text("bdload(bd, 'model.bd')\n")
        d = chain()
        main = d.block("MAIN", "main", 0, 0, **{"file name": "model-main.py"})
        self.assertFixes(d, "main-script")  # wrong case
        for name in (None, "absent.py", "=Model-main.py"):
            main["parameters"] = [["file name", name]]
            linter = self.lint(d)
            self.assertEqual(self.codes(linter), ["main-script"])
            self.assertEqual(linter.fixed(), linter.text)
        self.assertIn('main script "=Model-main.py" not found', linter.lines()[0])

    def test_summary(self):
        path = self.folder / "model.bd"
        path.write_text(chain(k=2).text())
        _, out = self.run_main(str(path))
        self.assertIn("1 error (1 fixable), 0 warnings (0 fixable)", out)

    def run_main(self, *args):
        with redirect_stdout(StringIO()) as out:
            status = bdlint.main(list(args))
        return status, out.getvalue()

    def test_diff_does_not_write_and_fix_does(self):
        path = self.folder / "model.bd"
        text = chain(k=2).text()
        path.write_text(text)

        status, out = self.run_main("--diff", str(path))
        self.assertEqual(status, 1)
        self.assertIn('+                    "K",', out)
        self.assertEqual(path.read_text(), text)

        status, out = self.run_main("--fix", str(path))
        self.assertEqual(status, 0)
        self.assertEqual(path.read_text(), text.replace('"k"', '"K"'))

    def test_load_uses_the_main_scripts_variables(self):
        d = chain(K="=gain")
        d.block("MAIN", "main", 0, 0, **{"file name": "main.py"})
        (self.folder / "model.bd").write_text(d.text())
        (self.folder / "main.py").write_text(
            "from pathlib import Path\n"
            "from bdsim import BDSim, bdload\n"
            "sim = BDSim(graphics=False, banner=False, quiet=True)\n"
            "gain = 3\n"
            "bdload(sim.blockdiagram(), 'model.bd', globalvars=globals())\n"
            "Path('ran-on').touch()\n"
        )
        status, out = self.run_main("--load", str(self.folder / "model.bd"))
        self.assertEqual(status, 0, out)
        self.assertFalse((self.folder / "ran-on").exists())

    def test_load_does_not_run_a_script_without_bdload(self):
        d = chain()
        d.block("MAIN", "main", 0, 0, **{"file name": "main.py"})
        (self.folder / "model.bd").write_text(d.text())
        (self.folder / "main.py").write_text("open('ran', 'w')\n")
        status, out = self.run_main("--load", str(self.folder / "model.bd"))
        self.assertEqual(status, 1)
        self.assertIn("was not run", out)
        self.assertFalse((self.folder / "ran").exists())


if __name__ == "__main__":
    unittest.main()
