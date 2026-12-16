#!/usr/bin/env python3
"""Blocks inside a subsystem that use their diagram while the simulation runs:
those with zero-crossing detectors, and STOP.  Flattening the subsystem has to
make the outer diagram theirs.
"""

import unittest

import numpy.testing as nt

import bdsim


def quiet():
    return bdsim.BDSim(graphics=False, progress=False, banner=False, quiet=True)


class SubsystemCrossingTest(unittest.TestCase):
    def nested(self, sim, inner, levels=1):
        """A diagram with ``inner`` wrapped in ``levels`` subsystems, fed a ramp."""
        for _ in range(levels - 1):
            wrap = sim.blockdiagram()
            inport, outport = wrap.INPORT(1), wrap.OUTPORT(1)
            sub = wrap.SUBSYSTEM(inner)
            wrap.connect(inport, sub)
            wrap.connect(sub, outport)
            inner = wrap

        bd = sim.blockdiagram()
        block = bd.SUBSYSTEM(inner, name="block")
        bd.connect(bd.TIME(), block)
        bd.connect(block, bd.NULL(1))
        return bd, block

    def inner(self, sim, make):
        """inport -> the made block -> outport"""
        ss = sim.blockdiagram()
        inport, outport = ss.INPORT(1), ss.OUTPORT(1)
        block = make(ss)
        ss.connect(inport, block)
        ss.connect(block, outport)
        return ss

    def run_diagram(self, sim, bd, block):
        bd.compile(verbose=False)
        for b in bd.blocklist:
            self.assertIs(b.bd, bd, b.name)
        return sim.run(bd, T=2.0, dt=0.1, watch=[block[0]])

    def test_clip(self):
        for levels in (1, 2):
            with self.subTest(levels=levels):
                sim = quiet()
                ss = self.inner(sim, lambda ss: ss.CLIP(min=-0.5, max=0.5))
                out = self.run_diagram(sim, *self.nested(sim, ss, levels))
                nt.assert_allclose(out.y[-1], [0.5])

    def test_limited_integrator(self):
        sim = quiet()
        ss = self.inner(sim, lambda ss: ss.INTEGRATOR(0, max=0.5))
        out = self.run_diagram(sim, *self.nested(sim, ss))
        nt.assert_allclose(out.y[-1], [0.5])

    def test_stop(self):
        sim = quiet()
        ss = sim.blockdiagram()
        inport, outport = ss.INPORT(1), ss.OUTPORT(1)
        ss.connect(inport, outport, ss.STOP(lambda t: t > 1.05))  # fan-out
        bd, block = self.nested(sim, ss)
        # STOP is only found between samples when the diagram has a state
        integrator = bd.INTEGRATOR(0)
        bd.connect(bd.CONSTANT(0), integrator)
        bd.connect(integrator, bd.NULL(1))
        out = self.run_diagram(sim, bd, block)
        self.assertAlmostEqual(out.t[-1], 1.05, places=3)


if __name__ == "__main__":
    unittest.main()
