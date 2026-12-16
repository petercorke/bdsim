Checking blocks with blocklint
==============================

``blocklint`` checks block classes, those of bdsim, of installed toolboxes and of
folders named by ``BDSIMPATH``, and reports each problem with its file and line::

    blocklint                   # every block
    blocklint GAIN SUM          # some blocks
    blocklint sinks             # a module, or a package such as roboticstoolbox
    blocklint --portnames       # also warn about ports with no names

It looks for:

* methods that the block's class does not allow, or needs and does not have,
  ``start``, ``reset`` and the like that do not call the parent's, and method
  names that look misspelt
* docstrings: a ``:param:`` for every argument and none for others, and
  ``:blockname:``, ``:inputs:``, ``:outputs:`` and ``:states:`` that agree with
  the block
* a port table in the class docstring, a ``list-table`` headed *Port type*,
  *Port number*, *Types*, *Description*
* agreement between ``:inputs:`` and ``:outputs:``, the class variables ``nin``
  and ``nout``, and the rows of the port table. A number such as ``2`` means
  ``nin = 2`` and rows numbered 0 and 1; ``1 or 2`` means ``nin = -1``, with a row
  for each port that there can be; ``N`` means ``nin = -1`` and symbolic row
  numbers such as ``i``
* port counts and port names (class variables ``inlabels`` and ``outlabels``)
* constructor arguments not registered with ``add_param``
* missing icons
* modules that cannot be loaded, and classes hidden from the block library

Where it can, it also creates each block and runs it for one step, using
stand-ins for arguments that have no default, such as a clock, a robot or a
camera.  A block that cannot be created or run is listed as *not tested*, with
the reason.  **This runs the block's code.**

Where a finding is deliberate, say so with a comment on the line it is reported
at, naming the code shown in brackets after the message::

    def __init__(
        self,
        shape: str = "car",  # blocklint: ignore[parameter]
        **blockargs,
    ):

A ``parameter`` finding is reported at the argument, others at the ``class`` or
``def`` line.  Several codes are separated by commas.

The exit status is 0 if there are no errors, 1 if there are, and 2 if a name
matched nothing.  Run ``blocklint --help`` for all the options.
