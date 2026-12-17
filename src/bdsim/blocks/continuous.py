"""
Continuous-time blocks:

- have inputs and outputs
- have state variables
- are a subclass of ``ContinuousBlock`` |rarr| ``Block``
"""

from __future__ import annotations
from typing import Any


import warnings
import numbers

import numpy as np
from math import pi
import spatialmath.base as smb  # type: ignore[import-not-found]
from bdsim.components import ContinuousBlock, SubsystemBlock
from bdsim.crossing import CrossingMixin

Vector1D = int | float | tuple[float, ...] | list[float] | np.ndarray


class Integrator(CrossingMixin, ContinuousBlock):
    r"""
    :blockname:`INTEGRATOR`

    Continuous-time integrator.

    :inputs: 1 or 2
    :outputs: 1
    :states: N

    .. list-table::
        :header-rows: 1

        *   - Port type
            - Port number
            - Types
            - Description
        *   - Input
            - 0
            - float, ndarray
            - :math:`x`
        *   - Input
            - 1
            - bool, float
            - enable, only if created with ``enable=True``
        *   - Output
            - 0
            - any
            - :math:`y`

    This block implements the dynamics of a continuous-time integrator with gain :math:`k`, which is given by

    .. math::

        \begin{aligned}
        x(t) &= k \int_0^T u(t) \, dt \\
        y(t) &= x(t)
        \end{aligned}

    The state can be a scalar or a vector. The initial state, and type, is given by
    ``x0``.  The shape of the input signal must match ``x0``.

    The gain is applied to the input, before integration: the state is
    :math:`x(t) = x_0 + k \int u \, dt` and the output is :math:`x`.  The limits
    ``min`` and ``max`` apply to this scaled state, which is also the output.

    The minimum and maximum output values can be:

        - a scalar, in which case the same value applies to every element of
          the state vector, or
        - a vector, of the same shape as ``x0`` that applies elementwise to
          the state.

    .. note:: A state that reaches a limit is held there exactly, and is released
        when the derivative reverses.  The solver is stopped and restarted at each
        of these events, so the time of reaching the limit is found to the solver's
        tolerance.  The initial state is assumed to be within the limits.

    If created with ``enable=True`` the block has a second input, the enable
    signal, which another block can drive.  The integrator is enabled while the
    signal is greater than zero, so a boolean works.  When it becomes false the
    state is set to zero and held there, and when it becomes true again integration
    resumes from zero.  If the signal is false at the start the state is zeroed at
    t=0, though the first logged sample is still the initial state ``x0``.  Changes
    of the enable signal are found by root-finding, like the limits.

    .. note:: ``INTEGRATOR_S`` still takes a Python function for ``enable``.

    :seealso: :class:`Deriv`
    """

    nin = -1
    nout = 1

    def __init__(
        self,
        x0: Vector1D = 0,
        gain: float = 1.0,
        min: Vector1D | None = None,
        max: Vector1D | None = None,
        enable: bool = False,
        **blockargs: Any,
    ) -> None:
        """
        :param x0: Initial state, defaults to 0
        :type x0: array_like, optional
        :param gain: gain or scaling factor, defaults to 1
        :type gain: float
        :param min: Minimum value of state, defaults to None
        :type min: float or array_like, optional
        :param max: Maximum value of state, defaults to None
        :type max: float or array_like, optional
        :param enable: add a second input port that enables integration, defaults to False
        :type enable: bool
        :param blockargs: :meth:`common block options <bdsim.Block.__init__>`
        :type blockargs: dict
        """

        if isinstance(x0, np.ndarray):
            if x0.ndim > 1:
                raise ValueError("state must be a 1D vector")
        else:
            x0 = smb.getvector(x0)

        x0 = np.array(x0, dtype=float).reshape(-1)

        nstates = x0.shape[0]

        super().__init__(nstates=nstates, nin=2 if enable else 1, **blockargs)

        self.enable = bool(enable)
        self._enabled = True
        self._x0 = x0
        self.min = min
        self.max = max
        self.gain: float = gain
        self.add_param("gain")
        self.add_param("min", coerce=False)
        self.add_param("max", coerce=False)
        self.add_param("x0", when="setup")
        self.add_param("enable", when="never")  # sets the number of inputs
        self._mode = np.zeros(nstates, dtype=int)

    # Per-element mode of a state that has limits: FREE integrates, UPPER and
    # LOWER hold the state at the limit until the derivative reverses.
    _FREE, _UPPER, _LOWER = 0, 1, -1

    @property
    def min(self) -> np.ndarray | None:
        """Lower limit of each state, or ``None`` for no limit."""
        return self._min

    @min.setter
    def min(self, value: Any) -> None:
        self._min = None if value is None else smb.getvector(value, len(self._x0))

    @property
    def max(self) -> np.ndarray | None:
        """Upper limit of each state, or ``None`` for no limit."""
        return self._max

    @max.setter
    def max(self, value: Any) -> None:
        self._max = None if value is None else smb.getvector(value, len(self._x0))

    def reset(self) -> None:
        self._mode[:] = self._FREE
        self._enabled = True

    def _enable_signal(self, u: list[Any]) -> bool:
        """True if the enable input is greater than zero."""
        return bool(np.atleast_1d(u[1])[0] > 0)

    def _rate(self, u: list[Any], i: int) -> float:
        """Derivative of state element ``i``, ignoring any limit."""
        return float(self.gain * np.atleast_1d(u[0])[i])

    def start(self, simstate: Any) -> None:
        # One detector per limit per element, plus one to release it.  Each is
        # gated by the element's mode: an inactive detector returns a nonzero
        # constant, since solve_ivp counts an exact zero as a crossing.  The
        # limits are read here, so a change between runs takes effect.
        if self.enable:
            self.declare_crossing(simstate, self._disable_detector, -1, ("disable", 0))
            self.declare_crossing(simstate, self._enable_detector, +1, ("enable", 0))

        x0 = self.getstate0()
        for i in range(self.nstates):
            hi = np.inf if self.max is None else float(self.max[i])
            lo = -np.inf if self.min is None else float(self.min[i])
            if not lo <= x0[i] <= hi:
                raise ValueError(
                    f"initial state x0[{i}]={x0[i]} is outside the limits [{lo}, {hi}]"
                )
            if np.isfinite(hi):
                self.declare_crossing(
                    simstate, self._upper_detector(i, hi), +1, ("upper", i)
                )
            if np.isfinite(lo):
                self.declare_crossing(
                    simstate, self._lower_detector(i, lo), -1, ("lower", i)
                )
            if np.isfinite(hi) or np.isfinite(lo):
                self.declare_crossing(
                    simstate, self._release_detector(i), -1, ("release", i)
                )

    # A detector that is already past its threshold when an interval starts reports
    # the crossing from the first point (see CrossingMixin.declare_crossing), since
    # the solver restarts just beyond the earliest of several simultaneous crossings.

    # The enable signal is mapped to +1 (enabled) and -1, so that a boolean, which
    # has no zero to cross, is found at its step.  Each detector is inactive,
    # a constant of the wrong sign, unless the block is in the opposite state.

    def _disable_detector(self, x: np.ndarray, u: list[Any], at_start: bool) -> float:
        if not self._enabled:
            return 1.0
        if self._enable_signal(u):
            return 1.0
        return 0.0 if at_start else -1.0

    def _enable_detector(self, x: np.ndarray, u: list[Any], at_start: bool) -> float:
        if self._enabled:
            return -1.0
        if not self._enable_signal(u):
            return -1.0
        return 0.0 if at_start else 1.0

    def _upper_detector(self, i: int, limit: float) -> Any:
        def detector(x: np.ndarray, u: list[Any], at_start: bool) -> float:
            if self._mode[i] != self._FREE or not self._enabled:
                return -1.0
            g = float(x[i] - limit)
            if g >= 0:
                # at or past the limit: a crossing only if still heading out
                if self._rate(u, i) <= 0:
                    return -1.0
                return 0.0 if at_start else g
            return g

        return detector

    def _lower_detector(self, i: int, limit: float) -> Any:
        def detector(x: np.ndarray, u: list[Any], at_start: bool) -> float:
            if self._mode[i] != self._FREE or not self._enabled:
                return 1.0
            g = float(x[i] - limit)
            if g <= 0:
                if self._rate(u, i) >= 0:
                    return 1.0
                return 0.0 if at_start else g
            return g

        return detector

    def _release_detector(self, i: int) -> Any:
        # UPPER is released when the rate falls through zero, LOWER when it rises
        # through zero, which is the rate times the mode falling through zero.
        def detector(x: np.ndarray, u: list[Any], at_start: bool) -> float:
            if self._mode[i] == self._FREE:
                return 1.0
            g = self._rate(u, i) * self._mode[i]
            return 0.0 if at_start and g <= 0 else g

        return detector

    @staticmethod
    def _limit(limits: np.ndarray | None, i: int) -> float:
        """Limit of element ``i``; a detector only fires for a limit that exists."""
        if limits is None:
            raise RuntimeError("a limit crossing fired for a limit that is not set")
        return float(limits[i])

    def crossing_event(
        self,
        tag: Any,
        t_crossing: float,
        y_crossing: Any,
        state_map: dict[Any, Any],
        simstate: Any,
    ) -> None:
        kind, i = tag
        x = state_map[self]
        if kind == "disable":
            x[:] = 0.0
            self._mode[:] = self._FREE
            self._enabled = False
        elif kind == "enable":
            self._enabled = True
        elif kind == "upper":
            x[i] = self._limit(self.max, i)
            self._mode[i] = self._UPPER
        elif kind == "lower":
            x[i] = self._limit(self.min, i)
            self._mode[i] = self._LOWER
        else:
            self._mode[i] = self._FREE

    def output(self, t: float, u: list[Any], x: np.ndarray) -> list[Any]:
        result = x
        if isinstance(result, np.ndarray) and result.ndim == 1 and result.size == 1:
            result = result.item()
        return [result]

    def deriv(self, t: float, u: list[Any], x: np.ndarray) -> np.ndarray:
        xd = smb.getvector(u[0])
        if not self._enabled:
            return np.zeros(x.shape)

        xd = self.gain * np.array(xd, dtype=float)

        # an element held at a limit does not move
        xd[self._mode != self._FREE] = 0
        return xd


# ------------------------------------------------------------------------ #


def _as_D(value: Any, nout: int, nin: int) -> np.ndarray | None:
    """
    A feedthrough matrix as an ``(nout, nin)`` array.

    :param value: ``D``, an array, a list, a number, or None for no ``D``
    :param nout: number of outputs, the rows of ``D``
    :param nin: number of inputs, the columns of ``D``
    :return: the array, or ``None`` if ``value`` is None
    :raises ValueError: ``value`` does not conform to ``nout`` and ``nin``
    """
    if value is None:
        return None
    D = np.asarray(value, dtype=float)
    if D.ndim < 2 and D.size == nin * nout:  # a number, or a flat list of numbers
        D = D.reshape((nout, nin))
    if D.shape != (nout, nin):
        raise ValueError(f"D must be {nout}x{nin} to conform to B and C, not {D.shape}")
    return D


def _conform_D(block: Any, value: Any) -> np.ndarray | None:
    """
    The feedthrough matrix ``D`` as an LTI block stores it.

    :param block: the LTI block, which has ``B``, ``C`` and ``feedthrough``
    :param value: the new ``D``, an array, a list, or None for zero
    :return: an ``(nout, nin)`` array, or ``None`` if it is zero and the block has no
        feedthrough
    :raises ValueError: ``D`` does not conform to ``B`` and ``C``, or it is non-zero
        and the block was created without feedthrough

    A block created with ``D = 0`` has no direct feedthrough, which decides where it
    sits in the execution order: its output is computed before its input is known.
    So ``D`` can change from one non-zero value to another, but not from zero to
    non-zero.
    """
    nout, nin = block.C.shape[0], block.B.shape[1]
    D = _as_D(value, nout, nin)
    if D is not None and np.any(D != 0) and not block.feedthrough:
        raise ValueError(
            "D cannot be non-zero: the block was created with D = 0, so it has no "
            "direct feedthrough, which fixes its place in the execution order"
        )
    if not block.feedthrough:
        return None
    return np.zeros((nout, nin)) if D is None else D


class LTI_SS(ContinuousBlock):
    r"""
    :blockname:`LTI_SS`

    Continuous-time state-space LTI dynamics

    :inputs: 1
    :outputs: 1
    :states: N

    .. list-table::
        :header-rows: 1

        *   - Port type
            - Port number
            - Types
            - Description
        *   - Input
            - 0
            - float, ndarray
            - :math:`u`
        *   - Output
            - 0
            - float, ndarray
            - :math:`y`

    Implements the dynamics of a continuous-time multi-input multi-output (MIMO) linear
    time invariant (LTI) system described in statespace form.  The dynamics are given by

    .. math::

        \begin{aligned}
        \dot{x} &= A x + B u \\
        y &= C x + D u
        \end{aligned}

    ``D`` is optional and defaults to zero.  If it is nonzero the block has direct
    feedthrough, the output depends on the input at the same instant, which creates an
    algebraic loop if the output feeds back to the input without a delay.

    The output is a single port: a float if ``C`` has one row, and otherwise an
    ndarray with one element for each row of ``C``, so a system with several outputs
    is one wire, which a ``DEMUX`` block can split.  The input has one port for each
    column of ``B``, each carrying a scalar.

    Examples::

        lti = bd.LTI_SS(A=np.array([[-2.0]]), B=np.array([1.0]), C=np.array([-1.0]))

    is the system :math:`\dot{x}=-2x+u, y=-x`.

    :seealso: :class:`~bdsim.blocks.continuous.LTI_SISO` :class:`~bdsim.blocks.sampled.LTI_SS_S`
    """

    nin = 1
    nout = 1

    def __init__(
        self,
        A: np.ndarray,
        B: np.ndarray,
        C: np.ndarray,
        D: np.ndarray | None = None,
        x0: Vector1D | None = None,
        **blockargs: Any,
    ) -> None:
        r"""
        :param A: system matrix
        :type A: ndarray(n,n)
        :param B: input matrix; a 1D array is a column vector
        :type B: ndarray(n,m)
        :param C: output matrix; a 1D array is a row vector
        :type C: ndarray(p,n)
        :param D: feedthrough matrix, defaults to zero
        :type D: ndarray(p,m), optional
        :param x0: initial states, defaults to None
        :type x0: array_like, optional
        :param blockargs: :meth:`common block options <bdsim.Block.__init__>`
        :type blockargs: dict
        """
        # print('in SS constructor')
        if A.shape[0] != A.shape[1]:
            raise ValueError("A must be square")
        n = A.shape[0]
        if len(B.shape) == 1:
            # 1D array, assume it's a column vector and reshape to (n,1)
            nin = 1
            B = B.reshape((n, 1))
        else:
            nin = B.shape[1]
        if B.shape[0] != n:
            raise ValueError("B must have same number of rows as A")

        if len(C.shape) == 1:
            # 1D array, assume it's a row vector and reshape to (1,n)
            p = 1
            if C.shape[0] != n:
                raise ValueError("C must have same number of columns as A")
            C = C.reshape((1, n))
        else:
            p = C.shape[0]
            if C.shape[1] != n:
                raise ValueError("C must have same number of columns as A")

        D = _as_D(D, p, nin)

        self.A = A
        self.B = B
        self.C = C

        # a nonzero D is direct feedthrough, which may create an algebraic loop, so the
        # base class is told; without one there is no D to store
        feedthrough = D is not None and bool(np.any(D != 0))
        self._D: np.ndarray | None = D if feedthrough else None

        # one output port, whatever the number of rows of C: see the class docstring
        super().__init__(
            nstates=n, nin=nin, nout=1, x0=x0, feedthrough=feedthrough, **blockargs
        )
        self.add_param("A")
        self.add_param("B")
        self.add_param("C")
        self.add_param("D")
        self.add_param("x0", when="setup")

    @property
    def D(self) -> np.ndarray | None:
        """The feedthrough matrix, ``None`` if it is zero."""
        return self._D

    @D.setter
    def D(self, value: Any) -> None:
        self._D = _conform_D(self, value)

    def output(self, t: float, u: list[Any], x: np.ndarray) -> list[Any]:
        y = self.C @ x
        if self._D is not None:
            y = y + self._D @ np.array(u)
        if y.size == 1:
            return [y.item()]
        return [y]

    def deriv(self, t: float, u: list[Any], x: np.ndarray) -> np.ndarray:
        # Reshape u and x to (N,1), i.e. column vectors, so
        # no problems with broadcasting between A@x and B@u
        x = x.reshape(-1, 1)
        u_arr = np.array(u).reshape(-1, 1)
        xd = self.A @ x + self.B @ u_arr
        return xd.flatten()


# ------------------------------------------------------------------------ #


def _expand_poly(x: Any) -> np.ndarray:
    """
    Coefficients of a polynomial given as coefficients or as factors.

    :param x: a number, a vector of coefficients in descending powers, or a sequence of
        factors to be convolved
    :return: the coefficients as a float array

    * ``[1, 2]`` is already the coefficients of :math:`s+2`
    * ``[[1, 1], [1, 2]]`` is the factors :math:`(s+1)(s+2)`, convolved to give the
      coefficients of :math:`s^2 + 3s + 2`
    * ``[2, [1, 1], [1, 2]]`` is :math:`2(s+1)(s+2)`
    """
    if isinstance(x, (int, float)):
        return np.array([x], dtype=float)
    if smb.isvector(x):
        # directly equivalent to a 1D array
        return smb.getvector(x, dtype="float")

    coeffs: Any = [1]
    for t in x:
        coeffs = np.convolve(coeffs, t)
    return np.asarray(coeffs, dtype=float)


def _tf2ss(
    num: Vector1D,
    den: Vector1D,
    form: str = "ccf",
    order: str = "backward",
    verbose: bool = False,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    r"""
    :param num: Numerator coefficients in descending powers of :math:`s`.
    :type num: array_like
    :param den: Denominator coefficients in descending powers of :math:`s`.
        Does not have to be normalized.
    :type den: array_like
    :param form: The canonical form of the realization, defaults to 'ccf'.
    :type form: str, optional
    :param order: The state ordering convention
    :type order: str, optional
    :param verbose: print the state-space matrices, defaults to False
    :type verbose: bool, optional
    :return: the state-space matrices ``A``, ``B``, ``C`` and ``D``
    :rtype: tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]

    Coefficients can be specified in the form of an array of coefficients, or an array of factors.
    For example:

        * ``[1, 2]`` is the polynomial :math:`s+2`,
        * ``[[1, 1], [1, 2]]`` is the factors :math:`(s+1)(s+2)` which are convolved to obtain the coefficients of :math:`s^2 + 3s + 2`.
        * ``[2,[1,1], [1,2]]`` is the factors :math:`2(s+1)(s+2)` which are convolved to obtain the coefficients of :math:`2s^2 + 6s + 4`

    The ``form`` of the realization can be one of:

        * ``'ccf'`` : Controller Canonical Form. The characteristic equation
          coefficients appear in a row of **A**. Useful for control design.
        * ``'ocf'`` : Observer Canonical Form. The characteristic equation
          coefficients appear in a column of **A**. Useful for estimation.

    The ``order`` of the integrator chain can be one of:

        * ``'forward'`` : :math:`x_0` is the output of the first integrator,
          :math:`x_n-1` is the last. Results in 1s on the super-diagonal for 'ccf'.
        * ``'backward'``: :math:`x_n-1` is the output of the first integrator,
          :math:`x_0` is the last. Results in 1s on the sub-diagonal for 'ccf'.

    .. note::
        - The transfer function must be *proper* (:math:`deg(N) <= deg(D)`).
        - If the transfer function is *strictly proper* (:math:`deg(N) < deg(D)`) then the D matrix is zero.
        - The default ``form='ccf', order='backward'`` corresponds to the state-space realization returned by ``scipy.signal.tf2ss`` and MATLAB's ``tf2ss``.
        - The state-space matrices are available in the ``A``, ``B``, ``C`` and ``D`` attributes of the block.
    """
    # normalize polynomials so leading coefficient of denominator is one

    num_arr = _expand_poly(num)
    den_arr = _expand_poly(den)

    D0 = den_arr[0]
    den_arr = den_arr / D0
    num_arr = num_arr / D0

    n = len(den_arr) - 1
    m = len(num_arr) - 1

    if m > n:
        raise ValueError(
            "System is non-causal (numerator degree > denominator degree)."
        )

    # Handle the D matrix (direct feedthrough)
    if m == n:
        D = np.array([[num_arr[0]]])
        # Update numerator: num_new = num - D * den
        # This effectively performs the division to get the strictly proper part
        b_coeffs_full = num_arr - D[0, 0] * den_arr
    else:
        D = np.array([[0.0]])
        b_coeffs_full = num_arr

    # Pad the updated numerator to length n (the strictly proper part)
    # b_coeffs will be [b1, b2, ... bn] for the strictly proper part
    b_coeffs = np.zeros(n)
    if n > 0:
        # Use the last n terms of the modified numerator
        b_coeffs[-len(b_coeffs_full[1:] if m == n else b_coeffs_full) :] = (
            b_coeffs_full[1:] if m == n else b_coeffs_full
        )

    # Denominator coefficients (ignoring leading 1)
    a_coeffs = den_arr[1:]

    # Initialize matrices
    A = np.zeros((n, n))
    B = np.zeros((n, 1))
    C = np.zeros((1, n))

    if form == "ccf":
        # --- Controller Canonical Form ---
        if order == "forward":
            # Bottom row coeffs, super-diagonal 1s
            A[:-1, 1:] = np.eye(n - 1)
            A[-1, :] = -a_coeffs[::-1]
            B[-1, 0] = 1
            C[0, :] = b_coeffs[::-1]
        else:  # backward
            # Top row coeffs, sub-diagonal 1s (Matlab/Scipy style)
            A[1:, :-1] = np.eye(n - 1)
            A[0, :] = -a_coeffs
            B[0, 0] = 1
            C[0, :] = b_coeffs

    elif form == "ocf":
        # --- Observer Canonical Form ---
        if order == "forward":
            # Right column coeffs, sub-diagonal 1s
            A[1:, :-1] = np.eye(n - 1)
            A[:, -1] = -a_coeffs[::-1]
            B[:, 0] = b_coeffs[::-1]
            C[0, -1] = 1
        else:  # backward
            # Left column coeffs, super-diagonal 1s
            A[:-1, 1:] = np.eye(n - 1)
            A[:, 0] = -a_coeffs
            B[:, 0] = b_coeffs
            C[0, 0] = 1

    if verbose:
        print("A=", np.array2string(A, prefix="A="))
        print("B=", np.array2string(B, prefix="B="))
        print("C=", np.array2string(C, prefix="C="))
        print("D=", np.array2string(D, prefix="D="))

    return A, B, C, D


def _old_tf_names(num: Any, den: Any, blockargs: dict[str, Any]) -> tuple[Any, Any]:
    """
    Accept the old ``N=`` and ``D=`` keywords of the transfer function blocks.

    :param num: the ``num`` argument as received
    :param den: the ``den`` argument as received
    :param blockargs: the remaining keyword arguments, from which ``N`` and ``D`` are removed
    :return: ``(num, den)``
    :raises TypeError: both an old and its new keyword were given

    The numerator and denominator were ``N`` and ``D``, and ``D`` clashed with the
    ``D`` matrix of the state-space parent.  They are ``num`` and ``den``.  The old
    keywords still work, with a ``DeprecationWarning``, and are not in the signature
    so that they are not offered as parameters.
    """
    defaults: dict[str, Any] = {"num": 1, "den": [1, 1]}
    given: dict[str, Any] = {"num": num, "den": den}
    for old, new in (("N", "num"), ("D", "den")):
        if old in blockargs:
            if not np.array_equal(given[new], defaults[new]):
                raise TypeError(f"give '{new}', not both '{old}' and '{new}'")
            warnings.warn(
                f"the '{old}' argument is deprecated, use '{new}'",
                DeprecationWarning,
                stacklevel=3,
            )
            given[new] = blockargs.pop(old)
    return given["num"], given["den"]


class _TFParams:
    """
    The numerator ``num`` and denominator ``den`` of a transfer function block as parameters.

    A mixin for :class:`LTI_SISO` and :class:`LTI_SISO_S`.  The state-space matrices
    ``A``, ``B``, ``C`` and ``D`` are derived from the two polynomials, so changing
    either rebuilds ``A``, ``B`` and ``C`` from it and the other.  The order of the
    system cannot change, because that is the number of states, and a numerator that
    makes the system non-causal is refused.
    """

    def _init_tf(
        self: Any, num: Any, den: Any, form: str, order: str, verbose: bool
    ) -> None:
        """Keep what is needed to rebuild the realisation; call after ``super().__init__``."""
        self._num = _expand_poly(num)
        self._den = _expand_poly(den)
        self.form = form
        self.order = order
        self.verbose = verbose

        # A, B, C and D are derived from num and den, so they are not parameters; the
        # subclass registers num and den itself
        for name in "ABCD":
            self.remove_param(name)

    @property
    def num(self) -> np.ndarray:
        """Numerator coefficients in descending powers of :math:`s` (or :math:`z`)."""
        return self._num  # type: ignore[attr-defined, no-any-return]

    @num.setter
    def num(self, value: Any) -> None:
        self._set_tf(value, self._den)  # type: ignore[attr-defined]

    @property
    def den(self) -> np.ndarray:
        """Denominator coefficients in descending powers of :math:`s` (or :math:`z`)."""
        return self._den  # type: ignore[attr-defined, no-any-return]

    @den.setter
    def den(self, value: Any) -> None:
        self._set_tf(self._num, value)  # type: ignore[attr-defined]

    def _set_tf(self: Any, num: Any, den: Any) -> None:
        """Rebuild the realisation from a new numerator and denominator, or raise."""
        # A is set by LTI_SS, the other class this is mixed into, not by this one
        # pylint: disable=access-member-before-definition
        num_c, den_c = _expand_poly(num), _expand_poly(den)
        if den_c.size == 0 or den_c[0] == 0:
            raise ValueError(
                "the leading coefficient of the denominator cannot be zero"
            )
        A, B, C, D = _tf2ss(num_c, den_c, form=self.form, order=self.order)
        if A.shape != self.A.shape:
            raise ValueError(
                f"the order of the system cannot change: it has {self.A.shape[0]} "
                f"states and the new denominator would have {A.shape[0]}"
            )
        if np.any(D != 0) and not self.feedthrough:
            raise ValueError(
                "the new numerator would give direct feedthrough, but the block was "
                "created strictly proper, which fixes its place in the execution order"
            )
        self.A, self.B, self.C = A, B, C
        self._D = D if self.feedthrough else None
        self._num, self._den = num_c, den_c


class LTI_SISO(_TFParams, LTI_SS):
    r"""
    :blockname:`LTI_SISO`

    Continuous-time SISO LTI dynamics.

    :inputs: 1
    :outputs: 1
    :states: N

    .. list-table::
        :header-rows: 1

        *   - Port type
            - Port number
            - Types
            - Description
        *   - Input
            - 0
            - float
            - :math:`u`
        *   - Output
            - 0
            - float
            - :math:`y`

    Implements the dynamics of a continuous-time single-input single-output (SISO) linear
    time invariant (LTI) system described by numerator and denominator
    polynomial coefficients.  The dynamics are given by

    .. math::

        \frac{Y(s)}{U(s)} = \frac{N(s)}{D(s)}

    Coefficients are given in the order from highest order to zeroth
    order, ie. :math:`2s^2 - 4s +3` is ``[2, -4, 3]``, :math:`s^3` is ``[1, 0, 0, 0]``.

    The state-space form can be either controller canonical form or observer canonical
    form, as specified by the ``form`` argument.

    Examples::

        lti = bd.LTI_SISO(N=[1, 2], D=[2, 3, -4])

    is the transfer function :math:`\frac{s+2}{2s^2+3s-4}`.

    .. note::
      * The state-space realization is not unique. The controller canonical form is more common
        in control design, while the observer canonical form is more common in estimation.
      * The state ordering convention (the direction of the integrator chain) can be
        specified by the ``order`` argument, and results in either 1s on the super-diagonal
        or sub-diagonal of the A matrix for the controller canonical form.

    .. note:: This block is single-input single-output.  For a system with more than
        one input or output, convert the transfer function to state-space form with
        :func:`scipy.signal.tf2ss`, which takes several numerators with a common
        denominator, or :func:`control.tf2ss` for a full transfer function matrix,
        and create the block with :class:`~bdsim.blocks.continuous.LTI_SS`.

    :seealso: :class:`~bdsim.blocks.continuous.LTI_SS` :class:`~bdsim.blocks.sampled.LTI_SISO_S`
    """

    nin = 1
    nout = 1

    def __init__(
        self,
        num: Vector1D = 1,
        den: Vector1D = [1, 1],
        x0: np.ndarray | None = None,
        form: str = "ccf",
        order: str = "backward",
        verbose: bool = False,
        **blockargs: Any,
    ) -> None:
        r"""
        :param num: Numerator coefficients in descending powers of :math:`s`.
        :type num: array_like
        :param den: Denominator coefficients in descending powers of :math:`s`.
            Does not have to be normalized.
        :type den: array_like
        :param x0: initial state, in the state coordinates given by ``form`` and ``order``,
            defaults to zero
        :type x0: array_like, optional
        :param form: The canonical form of the realization, defaults to 'ccf'.
        :type form: str, optional
        :param order: The state ordering convention
        :type order: str, optional
        :param verbose: If True, print the state-space matrices, defaults to False
        :type verbose: bool, optional
        :return: LTI_SISO block
        :rtype: ``LTI_SISO`` instance

        Coefficients ``num`` and ``den`` can be specified in the form of an array of coefficients, or an array of factors.
        The coefficients and factors are arrays of coefficients in decreasing powers of :math:`s`.
        For example:

            * ``[1, 2]`` is the polynomial :math:`s+2`,
            * ``[[1, 1], [1, 2]]`` is the factors :math:`(s+1)(s+2)` which are convolved to obtain the coefficients of :math:`s^2 + 3s + 2`.
            * ``[2,[1,1], [1,2]]`` is the factors :math:`2(s+1)(s+2)` which are convolved to obtain the coefficients of :math:`2s^2 + 6s + 4`

        The ``form`` of the realization can be one of:

                        * ``'ccf'`` : Controller Canonical Form. The characteristic equation
                            coefficients appear in a row of **A**. Useful for control design.

                        * ``'ocf'`` : Observer Canonical Form. The characteristic equation
                            coefficients appear in a column of **A**. Useful for estimation.

        The ``order`` of the integrator chain can be one of:

                        * ``'forward'`` : :math:`x_0` is the output of the first integrator,
                            :math:`x_n-1` is the last. Results in 1s on the super-diagonal for ``'ccf'``.

                        * ``'backward'``: :math:`x_n-1` is the output of the first integrator,
                            :math:`x_0` is the last. Results in 1s on the sub-diagonal for ``'ccf'``.

        .. note::
            - The transfer function is assumed to be strictly proper (:math:`deg(N) < deg(D)`).
            - The default ``form='ccf', order='backward'`` corresponds to the state-space realization returned by ``scipy.signal.tf2ss`` and MATLAB's ``tf2ss``.
            - ``num`` and ``den`` are attributes holding the numerator and denominator coefficients (expanded
              if they were given as factors), and can be changed after the block is created (they are
              parameters).  The state-space matrices are rebuilt from them.  The order of the system, the
              length of ``den`` minus one, cannot change.
            - The state-space matrices are available in the ``A``, ``B``, ``C``, and ``D`` attributes of the block.
            - If the numerator degree is less than the denominator degree, the block has no feedthrough and ``D`` is None.
              The ``feedthrough`` attribute of the block is set to True otherwise. It is used
              by the scheduler to ensure correct block evaluation order.

        .. versionchanged:: next
            The arguments ``N`` and ``D`` are renamed ``num`` and ``den``, because ``D`` is also the feedthrough
            matrix of the state-space realisation.  The old keywords still work, with a ``DeprecationWarning``,
            and will be removed in a later release.

        """

        num, den = _old_tf_names(num, den, blockargs)
        A, B, C, _D = _tf2ss(num, den, form=form, order=order, verbose=verbose)

        n = A.shape[0]
        if x0 is None:
            x0 = np.zeros((n,))

        super().__init__(A=A, B=B, C=C, D=_D, x0=x0, **blockargs)
        self._init_tf(num, den, form, order, verbose)
        self.add_param("num", coerce=False)  # a polynomial may change length
        self.add_param("den", coerce=False)
        self.add_param("form", when="never")
        self.add_param("order", when="never")
        self.add_param("verbose", when="never")
        self.add_param("x0", when="setup")


# ------------------------------------------------------------------------ #


class Deriv2(LTI_SS):
    r"""
    :blockname:`DERIV2`

    Continuous-time derivative with second-order filter.

    :inputs: 1
    :outputs: 1
    :states: N

    .. list-table::
        :header-rows: 1

        *   - Port type
            - Port number
            - Types
            - Description
        *   - Input
            - 0
            - float
            - :math:`x`
        *   - Output
            - 0
            - float
            - :math:`y`

    Implements the dynamics of a derivative filter, but to be causal it includes a
    second-order low-pass filter.  The dynamics are

    .. math:: \frac{Y(s)}{U(s)} = \frac{s}{s^2 + 2\omega_n \zeta s + \omega_n^2}

    It is implemented in state-space form using an ``LTI_SS`` block. The state-space model is in observer canonical form, with the state
    vector being the output of the first and second integrators in the chain.  The
    initial state of the integrators is given by ``x0``.  The initial output of the
    derivative block is given by ``x0[0]``.


    :seealso: :class:`Integrator`
    """

    nin = 1
    nout = 1

    def __init__(
        self,
        wn: float,
        unit: str = "rad/s",
        zeta: float = 1,
        x0: Vector1D = (0, 0),
        gain: float = 1.0,
        **blockargs: Any,
    ) -> None:
        r"""
        :param wn: natural frequency in units of rad/s
        :type wn: float
        :param unit: units of wn, defaults to "rad/s"
        :type unit: str, optional
        :param zeta: damping ratio, defaults to 1
        :type zeta: float, optional
        :param x0: initial states, defaults to (0, 0)
        :type x0: array_like, optional
        :param gain: gain or scaling factor, defaults to 1
        :type gain: float, optional
        :param blockargs: :meth:`common block options <bdsim.Block.__init__>`
        :type blockargs: dict

        Damping factor defaults to critical damping, which results in the fastest response without overshoot.
        A smaller value of ``zeta`` results in a faster response but with overshoot, while a larger value results in a slower response with no overshoot.
        Choose ``zeta=0.707`` (:math:`1/\sqrt{2}`) for optimal rise time and overshoot (4.3%).
        """

        A, B, C = self._realisation(wn, unit, zeta, gain)

        # this model is strictly proper, D is zero and can be ommitted.
        super().__init__(A=A, B=B, C=C, x0=x0, **blockargs)
        self.unit = unit
        self._wn, self._zeta, self._gain = wn, zeta, gain

        # A, B and C are derived from wn, zeta and gain, so they are not parameters
        for name in "ABCD":
            self.remove_param(name)
        self.add_param("wn")
        self.add_param("zeta")
        self.add_param("gain")
        self.add_param("unit", when="never")
        self.add_param("x0", when="setup")

    @staticmethod
    def _realisation(
        wn: float, unit: str, zeta: float, gain: float
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """State-space matrices A, B and C of ``gain * wn^2 s / (s^2 + 2 zeta wn s + wn^2)``."""
        if unit == "Hz":
            wn = 2 * pi * wn
        N = [gain * wn**2, 0]  # wn^2 s
        D = [1, 2 * zeta * wn, wn**2]  # s^2 + 2 zeta wn s + wn^2

        A, B, C, _ = _tf2ss(N, D, form="ocf")
        return A, B, C

    def _rebuild(self, wn: float, zeta: float, gain: float) -> None:
        """Change the dynamics, or raise and leave the block as it was."""
        if wn <= 0:
            raise ValueError("wn must be positive")
        self.A, self.B, self.C = self._realisation(wn, self.unit, zeta, gain)
        self._wn, self._zeta, self._gain = wn, zeta, gain

    @property
    def wn(self) -> float:
        """Natural frequency, in ``unit``."""
        return self._wn

    @wn.setter
    def wn(self, value: float) -> None:
        self._rebuild(value, self._zeta, self._gain)

    @property
    def zeta(self) -> float:
        """Damping ratio."""
        return self._zeta

    @zeta.setter
    def zeta(self, value: float) -> None:
        self._rebuild(self._wn, value, self._gain)

    @property
    def gain(self) -> float:
        """Gain or scaling factor."""
        return self._gain

    @gain.setter
    def gain(self, value: float) -> None:
        self._rebuild(self._wn, self._zeta, value)


# ------------------------------------------------------------------------ #


class Deriv(SubsystemBlock):
    r"""
    :blockname:`DERIV`

    Continuous-time derivative.

    :inputs: 1
    :outputs: 1
    :states: N

    .. list-table::
        :header-rows: 1

        *   - Port type
            - Port number
            - Types
            - Description
        *   - Input
            - 0
            - float
            - :math:`x`
        *   - Output
            - 0
            - float
            - :math:`y`

    Implements the dynamics of a derivative filter, but to be causal (proper) it
    includes a first-order low-pass filter.  The dynamics is

    .. math:: \frac{s}{\frac{s}{\alpha} + 1}

    The pole is at :math:`s=-\alpha`. A small value of ``alpha`` corresponds to a
    long-time constant in the step reponse.   The parameter ``alpha`` can be used to
    achieve the desired tradeoff between noise reduction and phase lag.

    The derivative calculation is performed using a complementary filter,
    implemented as a subsystem with an integrator and a feedback loop.  The initial
    state of the integrator is given by ``x0``::


            +
        u ───> SUM ───────> GAIN(alpha) ──┬───>  GAIN(k) ───> y
                ▲ ─                       │
                │                         │
                └───  INTEGRATOR(x0) <────┘



    If the initial output of the derivative block is known it can be provided as
    ``y0`` from which ``x0`` is calculated by :math:`x_0 = - \alpha y_0`.

    The final GAIN block is only included if ``gain`` is not 1.0, and can be used to
    scale the output of the derivative block.

    .. warning::
        This derivative block has a direct feedthrough term, and depending on how it is used
        in a system it may introduce an an algebraic loop which will be flagged at
        ``compile`` time. The ``Deriv2`` blockis an alternative implementation without direct
        feedthrough and includes a second-order filter which may be more suitable for some applications.

    .. versionchanged:: 1.2.0
        The pole is now at :math:`s=-\alpha` instead of :math:`s=-1/\alpha`.

    :seealso: :class:`Integrator`
    """

    nin = 1
    nout = 1

    def __init__(
        self,
        alpha: float,
        x0: Vector1D = 0,
        y0: Vector1D | None = None,
        gain: float = 1.0,
        **blockargs: Any,
    ) -> None:
        r"""
        :param alpha: filter pole in units of rad/s
        :type alpha: float
        :param x0: initial states, defaults to 0
        :type x0: array_like, optional
        :param y0: inital outputs
        :type y0: array_like
        :param gain: gain or scaling factor, defaults to 1
        :type gain: float, optional
        :param blockargs: :meth:`common block options <bdsim.Block.__init__>`
        :type blockargs: dict
        """

        bd = blockargs["bd"]
        subsystem = bd.runtime.blockdiagram(name="PID")

        if y0 is not None:
            y0 = np.array(smb.getvector(y0), dtype=float).reshape(-1)
            x0 = -y0 * alpha

        integrator = subsystem.INTEGRATOR(x0=x0)
        inp = subsystem.INPORT(1, name="IN")
        outp = subsystem.OUTPORT(1, name="OUT")
        sum = subsystem.SUM("+-", name="SUM")
        alpha_block = subsystem.GAIN(alpha, name="alpha")
        gain_block = subsystem.GAIN(
            gain, name="K"
        )  # always present, so gain can be set

        subsystem.connect(inp, sum[0])
        subsystem.connect(sum[0], alpha_block)
        subsystem.connect(alpha_block, integrator)
        subsystem.connect(integrator, sum[1])
        subsystem.connect(alpha_block, gain_block)
        subsystem.connect(gain_block, outp)

        super().__init__(subsystem=subsystem, **blockargs)
        self._integrator = integrator
        self._alpha_block = alpha_block
        self.add_param("alpha", forward=(alpha_block, "K"))
        self.add_param("gain", forward=(gain_block, "K"))
        self.add_param("x0", forward=(integrator, "x0"))
        self.add_param("y0", when="setup")

    @property
    def y0(self) -> np.ndarray:
        """
        The initial output, which is the initial state :math:`x_0` scaled by the pole
        :math:`\\alpha`: :math:`y_0 = -x_0/\\alpha`.  Setting it sets the state.
        """
        return -self._integrator.x0 / self._alpha_block.K  # type: ignore[no-any-return]

    @y0.setter
    def y0(self, value: Any) -> None:
        y0 = np.array(smb.getvector(value), dtype=float).reshape(-1)
        self._integrator.set_param("x0", -y0 * self._alpha_block.K)


# ------------------------------------------------------------------------ #


def _integral_limits(I_limit: Any) -> tuple[float | None, float | None]:
    """
    The lower and upper limit of the integral term of a PID block.

    :param I_limit: ``None`` for no limit, a number for the symmetric limit
        :math:`\\pm` that number, or a lower and an upper limit, either of which can be
        ``None``
    :raises ValueError: it is none of these
    """
    if I_limit is None:
        return None, None
    if isinstance(I_limit, numbers.Real) and not isinstance(I_limit, bool):
        return -float(I_limit), float(I_limit)
    if isinstance(I_limit, (tuple, list, np.ndarray)) and len(I_limit) == 2:
        lo, hi = I_limit
        return (None if lo is None else float(lo)), (None if hi is None else float(hi))
    raise ValueError("I_limit must be None, a number, or a lower and an upper limit")


_NO_I = "the block was built without an integral term (I=0), which cannot be added"
_NO_D = "the block was built without a derivative term (D=0), which cannot be added"


class PID(SubsystemBlock):
    r"""
    :blockname:`PID`

    Continuous-time PID control.

    :inputs: 2
    :outputs: 1
    :states: 2

    .. list-table::
        :header-rows: 1

        *   - Port type
            - Port number
            - Types
            - Description
        *   - Input
            - 0
            - float
            - :math:`x`, plant output
        *   - Input
            - 1
            - float
            - :math:`x^*`, demanded output
        *   - Output
            - 0
            - any
            - :math:`u`, control to plant

    Implements the dynamics of a continuous-timePID controller as a ``bdsim`` subsystem.
    There are three possible structures:

    * Parallel structure::

              ┌───> P ──────┐
              │             │
              │             ▼
        e ────┼───> Ds ──> SUM ───> y
              │             ▲
              │             │
              └───> I/s ────┘

    .. math::

            \begin{aligned}
            e &= x^* - x \\
            \frac{Y(s)}{E(s)} &= P + \frac{I}{s} + D s
            \end{aligned}


    * Ideal or standard structure. Described by ANSI/ISA-S75::

                    ┌─────────────┐
                    │             │
                    │             ▼
        e ────> P ──┼───> Ds ──> SUM ───> y
                    │             ▲
                    │             │
                    └───> I/s ────┘

    .. math::

        \begin{aligned}
        e &= x^* - x \\
        \frac{Y(s)}{E(s)} &= P \left(1 + \frac{I}{s} + D s\right)
        \end{aligned}


    * Series structure. Archaic form, essentially a PI controller followed by a PD controller::

                    ┌──────────────┐    ┌─────────────┐
                    │              │    │             │
                    │              ▼    │             ▼
        e ────> P ──┴──> I/s ───> SUM ──┴──>  Ds ──> SUM ───> y


    .. math::

        \begin{aligned}
        e &= x^* - x \\
        \frac{Y(s)}{E(s)} &= P \left(1 + \frac{I}{s}\right)\left(1 + D s\right)
        \end{aligned}

    Sometimes the gains are written in terms of time constants :math:`T_i = 1/I` and :math:`Td = D`.

    The PID controller is a subsytem comprising a number of blocks.

    **Which terms are built.**  The controller is a subsystem of ordinary blocks, and a
    term whose gain is zero is normally left out, to save blocks and states.  The
    proportional term is always built.

    * By default (``terms=None``) the I term is built only if ``I`` is not zero, and the D
      term only if ``D`` is not zero.  So ``bd.PID(P=3, I=1)`` is a PI controller and
      ``bd.PID(P=3)`` is proportional only.
    * ``terms`` overrides this.  It is one of ``"P"``, ``"PI"``, ``"PD"`` or ``"PID"``, and
      exactly those terms are built, **even if their gain is zero**.  A term that is
      built can have its gain changed after the block is created; a term that was left
      out cannot be added later, because the structure is fixed when the block is
      created.  For example, a PD controller that starts with no derivative action::

          pid = bd.PID(P=3, D=0, terms="PD")

    * A non-zero gain for a term that ``terms`` does not build is an error, not silently
      ignored.  So is a value of ``terms`` other than the four above.
    * The cost of building a term at zero gain is its state: an integrator state that
      stays at zero, or the state of the derivative filter.

    The gain equivalence between the three structures is given by

    .. list-table::
        :header-rows: 1
        :align: center

        *   - structure
            - :math:`P`
            - :math:`I`
            - :math:`D`
        *   - parallel
            - :math:`P_p`
            - :math:`I_p`
            - :math:`D_p`
        *   - ideal
            - :math:`P_i`
            - :math:`P_i I_i`
            - :math:`P_i D_i`
        *   - series
            - :math:`P_s (1 + D_s I_s)`
            - :math:`P_s I_s`
            - :math:`P_s D_s`

    The derivative is computed by a `DERIV` block which implements a
    first-order system

    .. math::

        \frac{s}{s/a + 1}

    where the real pole :math:`a=` ``-D_filt`` can be positioned appropriately.

    If ``I_limit`` is provided it specifies the limits of the integrator output.  The
    integrator state is clipped to these limits, which can be used to prevent integrator
    windup.  The limits can be specified as:

    * a scalar :math:`a` the integrator state is clipped to the interval :math:`[-a, a]`
    * a 2-tuple :math:`(a,b)` the integrator state is clipped to the interval :math:`[a,
      b]`

    Examples::

        pid = bd.PID(P=3, D=2, I=1)               # PID
        pid = bd.PID(P=3, I=1)                    # PI, no D block
        pid = bd.PID(P=3)                         # P only
        pid = bd.PID(P=3, D=0, terms="PD")        # PD, with a D block that starts at zero

    ..note:: The result is a subsystem which will be expanded into 12 blocks for the
        PID case, fewer for the PI or PD cases.

    .. warning::
        This block has a direct feedthrough term (by definition), and depending on how it is used
        in a system it may introduce an an algebraic loop which will be flagged at
        ``compile`` time.

    .. versionchanged:: 1.2.0
        The pole is now at ``-D_pole`` instead of ``-1/D_pole``.

    :seealso: :class:`Deriv` :class:`Integrator`
    """

    nin = 2
    nout = 1

    def __init__(
        self,
        P: float = 0.0,
        I: float = 0.0,
        D: float = 0.0,
        D_pole: float = 1,
        I_limit: float | tuple[float, ...] | list[float] | None = None,
        structure: str = "parallel",
        terms: str | None = None,
        **blockargs: Any,
    ) -> None:
        r"""
        :param P: proportional gain, defaults to 0
        :type P: float
        :param D: derivative gain, defaults to 0
        :type D: float
        :param I: integral gain, defaults to 0
        :type I: float
        :param D_pole: filter pole for derivative estimate, defaults to 1 rad/s
        :type D_pole: float
        :param I_limit: integral limit
        :type I_limit: float or 2-tuple
        :param structure: the structure of the PID implementation, "parallel" (default), "series", "standard|ideal"
        :param terms: the terms to build, one of "P", "PI", "PD" or "PID", even if a gain is zero; the default is P, plus I and D if their gain is not zero
        :type terms: str, optional
        :raises ValueError: ``terms`` is not one of those, or a gain is non-zero for a term that is not built
        :param blockargs: :meth:`common block options <bdsim.Block.__init__>`
        :type blockargs: dict
        """

        bd = blockargs["bd"]
        subsystem = bd.runtime.blockdiagram()

        Pblock = subsystem.GAIN(P, name="P")  # proportional gain block

        if terms is None:
            # the terms with a non-zero gain; P is always built
            terms = "P" + ("I" if I != 0 else "") + ("D" if D != 0 else "")
        elif terms not in ("P", "PI", "PD", "PID"):
            raise ValueError(
                f"terms must be one of 'P', 'PI', 'PD' or 'PID', got {terms!r}"
            )
        else:
            for name, gain in (("I", I), ("D", D)):
                if gain != 0 and name not in terms:
                    raise ValueError(
                        f"{name}={gain} but terms={terms!r} does not build the {name} term"
                    )

        if "I" in terms:
            # if the I term is required, create the block
            lo, hi = _integral_limits(I_limit)
            Iblock = subsystem.INTEGRATOR(
                gain=I, name="I", min=lo, max=hi
            )  # integral block with gain I

        if "D" in terms:
            # if the D term is required, create the blocks
            Dblock = subsystem.DERIV(alpha=D_pole, gain=D, name="D")  # derivative block

        error_sum = subsystem.SUM("-+", name="ERR")  # error summing junction
        inp = subsystem.INPORT(2, name="INP")  # PID block inputs
        outp = subsystem.OUTPORT(1, name="OUTP")  # PID block output

        subsystem.connect(inp, error_sum)

        # for each case sum the various terms
        if structure == "parallel":
            if terms == "PID":
                out_sum = subsystem.SUM("+++", name="SUM")
                subsystem.connect(error_sum, Pblock, Dblock, Iblock)
                subsystem.connect(Pblock, out_sum[0])
                subsystem.connect(Iblock, out_sum[1])
                subsystem.connect(Dblock, out_sum[2])
            elif terms == "PI":
                out_sum = subsystem.SUM("++", name="SUM")
                subsystem.connect(error_sum, Pblock, Iblock)
                subsystem.connect(Pblock, out_sum[0])
                subsystem.connect(Iblock, out_sum[1])
            elif terms == "PD":
                out_sum = subsystem.SUM("++", name="SUM")
                subsystem.connect(error_sum, Pblock, Dblock)
                subsystem.connect(Pblock, out_sum[0])
                subsystem.connect(Dblock, out_sum[1])
            else:  # "P": no summing junction
                out_sum = Pblock
                subsystem.connect(error_sum, Pblock)

            subsystem.connect(out_sum, outp)

        elif structure == "series":
            # cascade of P, I and D blocks with summing junctions between them

            subsystem.connect(error_sum, Pblock)

            if "I" in terms:
                sum1 = subsystem.SUM("++", name="SUM_I")

                subsystem.connect(Pblock, Iblock, sum1[1])
                subsystem.connect(Iblock, sum1[0])
                I_out = sum1
            else:
                I_out = Pblock

            if "D" in terms:
                sum2 = subsystem.SUM("++", name="SUM_D")
                subsystem.connect(I_out, Dblock, sum2[1])
                subsystem.connect(Dblock, sum2[0])
                D_out = sum2
            else:
                D_out = I_out

            subsystem.connect(D_out, outp)

        elif structure in ("standard", "ideal"):
            # P in series with parallel D and I
            if terms == "PID":
                out_sum = subsystem.SUM("+++", name="SUM")
                subsystem.connect(error_sum, Pblock)
                subsystem.connect(Pblock, out_sum[0], Iblock, Dblock)
                subsystem.connect(Iblock, out_sum[1])
                subsystem.connect(Dblock, out_sum[2])
            elif terms == "PI":
                out_sum = subsystem.SUM("++", name="SUM")
                subsystem.connect(error_sum, Pblock)
                subsystem.connect(Pblock, out_sum[0], Iblock)
                subsystem.connect(Iblock, out_sum[1])
            elif terms == "PD":
                out_sum = subsystem.SUM("++", name="SUM")
                subsystem.connect(error_sum, Pblock)
                subsystem.connect(Pblock, out_sum[0], Dblock)
                subsystem.connect(Dblock, out_sum[1])
            else:  # "P": no summing junction
                out_sum = Pblock
                subsystem.connect(error_sum, Pblock)

            subsystem.connect(out_sum, outp)

        super().__init__(subsystem=subsystem, **blockargs)
        self._Iblock = Iblock if "I" in terms else None
        self.add_param("P", forward=(Pblock, "K"))
        if "I" in terms:
            self.add_param("I", forward=(Iblock, "gain"))
            self.add_param("I_limit", coerce=False)
        else:
            self.add_param("I", unavailable=_NO_I)
            self.add_param("I_limit", unavailable=_NO_I)
        if "D" in terms:
            self.add_param("D", forward=(Dblock, "gain"))
            self.add_param("D_pole", forward=(Dblock, "alpha"))
        else:
            self.add_param("D", unavailable=_NO_D)
            self.add_param("D_pole", unavailable=_NO_D)
        self.add_param("structure", when="never")
        self.add_param("terms", when="never")

    @property
    def I_limit(self) -> float | tuple[float | None, float | None] | None:
        """
        Limit on the integral term: ``None`` for none, a number for the limit
        :math:`\\pm` that number, or a (lower, upper) pair.
        """
        if self._Iblock is None:
            return None
        lo, hi = self._Iblock.min, self._Iblock.max
        lo = None if lo is None else float(lo[0])
        hi = None if hi is None else float(hi[0])
        if lo is None and hi is None:
            return None
        if lo is not None and hi is not None and lo == -hi:
            return hi
        return lo, hi

    @I_limit.setter
    def I_limit(self, value: Any) -> None:
        if self._Iblock is None:
            raise ValueError(_NO_I)
        lo, hi = _integral_limits(value)
        self._Iblock.set_param("min", lo)
        self._Iblock.set_param("max", hi)


if __name__ == "__main__":  # pragma: no cover
    from pathlib import Path
    import subprocess
    import sys

    root = Path(__file__).resolve().parents[3]
    test_file = (
        root / "tests" / "blocks" / f"test_blocks_{Path(__file__).stem.lower()}.py"
    )

    if not test_file.exists():
        print(f"No module unit tests found for {Path(__file__).name}: {test_file}")
        raise SystemExit(0)

    raise SystemExit(subprocess.call([sys.executable, "-m", "pytest", str(test_file)]))
