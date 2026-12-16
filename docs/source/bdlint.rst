Checking block diagram files with bdlint
========================================

``bdlint`` checks ``.bd`` files and reports each problem with its file, line and
column::

    bdlint model.bd             # check
    bdlint --diff model.bd      # show what --fix would change, write nothing
    bdlint --fix model.bd       # make those changes
    bdlint --load model.bd      # also load and compile the diagram

It looks for unknown and deprecated blocks, unknown or repeated parameters,
values a block will not accept, wrong numbers of inputs and outputs, wires that
are dangling, reversed or duplicated, unconnected ports, and a main block whose
script is missing or misspelled.

``--fix`` changes only what has one right answer, such as a deprecated block
name, the case of a parameter or file name, or a wire with a loose end.  The rest
of the file is left exactly as it was.

The check evaluates nothing from the file, so it cannot judge a value given by a
``=expression`` or by a variable of the main script.  ``--load`` can: it runs
the script named by the main block as far as that script's call of ``bdload``,
then compiles the diagram.  **That runs code**, so use it only on files you
trust.  A script that never calls ``bdload`` is not run.

Run ``bdlint --help`` for all the options.
