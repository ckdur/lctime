# SPDX-FileCopyrightText: 2024 Thomas Kramer <code@tkramer.ch>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
Leakage power: the static current drawn from the supply in every input state (and, for
flip-flops, with both values of the stored state), written as `leakage_power` groups with their
`when` conditions and the mean as `cell_leakage_power`.
"""

from .util import *
from .piece_wise_linear import PieceWiseLinear
from ..cell_types import Combinational, SingleEdgeDFF

import logging
from itertools import product
from typing import Dict, List, Optional

import numpy as np
import sympy
from liberty.types import Group, EscapedString

logger = logging.getLogger(__name__)

## Simulated time after the inputs settle (the floating nodes between off transistors take tens of
## ns); the current is averaged over the last tenth. The integration is Gear: with the default
## trapezoidal rule the current of nearly unloaded nodes rings from one time point to the next
## (+-6 uA around a 1 nA leakage in a flip-flop).
SETTLE_TIME = 20e-9
## Time of the clock edge that writes the state of a flip-flop, and of the switch to the measured state
WRITE_EDGE = 1e-9
TARGET_TIME = 2e-9
## The most input states measured (2^10): more inputs are not characterized for leakage
MAX_STATES = 1024


def _leakage_unit(library: Group) -> float:
    """ The leakage power unit of the library in watts (default 1nW). """
    s = str(library['leakage_power_unit'] or '"1nW"').strip('"').strip().lower()
    scale = {'w': 1.0, 'mw': 1e-3, 'uw': 1e-6, 'nw': 1e-9, 'pw': 1e-12, 'fw': 1e-15}
    num = ''.join(ch for ch in s if ch.isdigit() or ch == '.') or '1'
    unit = s[len(num):].strip() if s.startswith(num) else s.lstrip('0123456789.').strip()
    return float(num) * scale.get(unit, 1e-9)


def _when(assignment: Dict[str, bool]) -> str:
    return " & ".join(p if v else f"!{p}" for p, v in assignment.items())


def _write_values(cell_type: SingleEdgeDFF, data_pins: List[str], value: bool) -> Optional[Dict[str, bool]]:
    """ Values of the data pins that load `value` into the flip-flop whatever its state. """
    iq = cell_type.internal_state
    for bits in product([False, True], repeat=len(data_pins)):
        a = {sympy.Symbol(p): b for p, b in zip(data_pins, bits)}
        ok = True
        for state in (False, True):
            v = cell_type.next_state.subs(a).subs({iq: state})
            if bool(v) != value:
                ok = False
                break
        if ok:
            return dict(zip(data_pins, bits))
    return None


def characterize_leakage_power(
        simulation,
        library: Group,
        cell_group: Group,
        conf: CharacterizationConfig,
        cell_type,
        cell_conf: CellConfig,
        input_pins: List[str],
        output_pins: List[str],
):
    vdd = conf.supply_voltage
    supply = f"V{cell_conf.supply_net}"
    unit = _leakage_unit(library)

    if not isinstance(cell_type, (Combinational, SingleEdgeDFF)):
        logger.info("Leakage power: only combinational cells and flip-flops.")
        return
    if 2 ** len(input_pins) * (2 if isinstance(cell_type, SingleEdgeDFF) else 1) > MAX_STATES:
        logger.warning(f"Leakage power: too many input states ({len(input_pins)} inputs), skipped.")
        return

    # States: (assignment of the inputs, stored value or None)
    states = []
    for bits in product([False, True], repeat=len(input_pins)):
        a = dict(zip(input_pins, bits))
        if isinstance(cell_type, SingleEdgeDFF):
            states.extend([(a, False), (a, True)])
        else:
            states.append((a, None))

    clock = data_pins = None
    asyncs: Dict[str, bool] = {}
    if isinstance(cell_type, SingleEdgeDFF):
        clock = str(cell_type.clock_signal())
        rising = cell_type.clock_edge_polarity()
        for expr in (cell_type.async_clear, cell_type.async_preset):
            if expr is None or expr is False or expr == sympy.false:
                continue
            # The value of each control pin that keeps it inactive
            for sym in expr.atoms(sympy.Symbol):
                for val in (False, True):
                    if not bool(expr.subs({sym: val})):
                        asyncs[str(sym)] = val
                        break
        data_pins = [p for p in input_pins if p != clock and p not in asyncs]

    t_step = conf.time_step
    groups = []
    simulation.simulator.cmd("option method=gear")
    for assignment, stored in states:
        simulation.reset()
        sources = {}
        if stored is None:
            for p in input_pins:
                sources[p] = vdd if assignment[p] else 0.0
            t_stop = SETTLE_TIME
        else:
            write = _write_values(cell_type, data_pins, stored)
            if write is None:
                logger.warning(f"Leakage power: cannot load {stored} into the flip-flop, skipped.")
                return
            t_ramp = 20e-12
            for p in input_pins:
                target = vdd if assignment[p] else 0.0
                if p == clock:
                    before, after = (0.0, vdd) if rising else (vdd, 0.0)
                    # The active edge, then the measured level (never another active edge)
                    sources[p] = PieceWiseLinear(
                        [0, WRITE_EDGE, WRITE_EDGE + t_ramp, TARGET_TIME, TARGET_TIME + t_ramp],
                        [before, before, after, after, target])
                else:
                    first = vdd if (asyncs[p] if p in asyncs else write[p]) else 0.0
                    sources[p] = PieceWiseLinear([0, TARGET_TIME, TARGET_TIME + t_ramp],
                                                 [first, first, target])
            t_stop = TARGET_TIME + SETTLE_TIME

        for net, value in sources.items():
            simulation.set_initial_voltage(net, float(value) if isinstance(value, float) else float(value(0)))
        # No output load (the timing measurements leave their last load and output voltage): the
        # outputs start at their value, so what is measured is the static current
        for o in output_pins:
            simulation.set_capacitance(f"Cload_{o}", 1e-18)
            expected = None
            if stored is None:
                out = cell_type.outputs.get(sympy.Symbol(o))
                if out is not None:
                    v = out.function.subs({sympy.Symbol(p): b for p, b in assignment.items()})
                    if v in (sympy.true, sympy.false, True, False):
                        expected = bool(v)
            if expected is not None:
                simulation.set_initial_voltage(o, vdd if expected else 0.0)
        simulation.simulator.cmd("reset")
        for net, value in sources.items():
            simulation.set_source(f"V{net}", value)

        time, voltages, currents = simulation.tran(t_step=t_step, t_stop=t_stop,
                                                   output_voltages=list(output_pins), output_currents=[supply])
        i = -np.asarray(currents[supply])
        t = np.asarray(time)
        sel = t >= t_stop - SETTLE_TIME / 10
        if np.count_nonzero(sel) >= 2:
            # time-weighted mean (the time points are not uniform)
            mean_i = float(getattr(np, "trapezoid", getattr(np, "trapz", None))(i[sel], t[sel]) / (t[sel][-1] - t[sel][0]))
        else:
            mean_i = float(i[-1])
        power = abs(mean_i) * vdd / unit
        logger.debug(f"Leakage {assignment} stored={stored}: t_end={time[-1] if len(time) else None}, "
                     f"{len(time)} points, i[0]={i[0] if len(i) else None}, i_end={i[-1] if len(i) else None}, "
                     f"i_mid={i[len(i) // 2] if len(i) else None}")

        cond = dict(assignment)
        if stored is not None:
            # The stored value through the outputs as simulated (when conditions use pins only;
            # with a clear or set active the state is not the one written)
            for o in output_pins:
                v = np.asarray(voltages[o])
                if len(v):
                    level = float(v[-1])
                    if level > 0.8 * vdd:
                        cond[o] = True
                    elif level < 0.2 * vdd:
                        cond[o] = False
        groups.append((cond, power))

    simulation.simulator.cmd("option method=trap")

    # Two states that differ only in the stored value but give the same pin conditions (a clear
    # or set active) are one condition: keep their mean
    merged: Dict[str, List[float]] = {}
    for cond, power in groups:
        merged.setdefault(_when(cond), []).append(power)
    for when, powers in merged.items():
        g = Group("leakage_power")
        if when:
            g["when"] = EscapedString(when)
        g["value"] = float(np.mean(powers))
        cell_group.groups.append(g)
    all_powers = [p for _, p in groups]
    cell_group["cell_leakage_power"] = float(np.mean(all_powers))
    logger.info(f"Leakage power: {len(merged)} states, mean {np.mean(all_powers):.4g} "
                f"(unit {unit:g} W), max {np.max(all_powers):.4g}")
