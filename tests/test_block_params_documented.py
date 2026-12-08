"""The parameters a block documents are the ones its constructor takes.

Block discovery reads the parameters of a block from the ``:param`` lines of its
``__init__`` docstring (``sim.block_library[name]["params"]``), and bdedit, bdweb and
``bdsim --blocks`` show them.  So a documented parameter that the constructor does not
take is offered to the user and then fails, and one that is not documented is not
offered at all.
"""

import importlib
import inspect
import unittest

import bdsim
from bdsim.block import Block

# the arguments every block takes, which the docstrings leave to |BlockOptions|
COMMON = {"self", "blockargs", "kwargs", "args"}


def accepted(cls: type) -> set[str]:
    """The arguments of the block's own constructor, and of those it passes them to,
    up to but not including :class:`Block`, whose options are common to all blocks."""
    names: set[str] = set()
    for base in cls.__mro__:
        if base is Block or not issubclass(base, Block):
            break
        if "__init__" in vars(base):
            names |= set(inspect.signature(base.__init__).parameters)
    return names


class ParamsDocumentedTest(unittest.TestCase):
    def setUp(self):
        library = bdsim.BDSim(sysargs=False, graphics=False).block_library
        self.blocks = {}
        for name, info in library.items():
            if info["module"].startswith("bdsim.blocks."):
                module = importlib.import_module(info["module"])
                self.blocks[name] = (getattr(module, info["classname"]), info)

    def test_every_documented_parameter_is_taken(self):
        wrong = {}
        for name, (cls, info) in sorted(self.blocks.items()):
            extra = set(info["params"]) - COMMON - accepted(cls)
            if extra:
                wrong[name] = sorted(extra)
        self.assertEqual(wrong, {}, "documented but not taken by the constructor")

    def test_every_parameter_is_documented(self):
        wrong = {}
        for name, (cls, info) in sorted(self.blocks.items()):
            own = set(inspect.signature(cls.__init__).parameters) - COMMON
            missing = own - set(info["params"])
            if missing:
                wrong[name] = sorted(missing)
        self.assertEqual(wrong, {}, "taken by the constructor but not documented")


if __name__ == "__main__":
    unittest.main()
