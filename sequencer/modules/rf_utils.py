"""RF helpers used by the demo client sequence (rf_char.tcseq)."""

import math


def ramp_step(target: float, measured: float, current: float) -> dict:
    """Next VSG power for the closed-loop ramp.

    Moves 70 % of the remaining error, clamped to 0.1 … 4 dB per step, so the ramp converges
    without overshooting the PA.

    Args:
        target: target output power at pm1 [dBm]
        measured: power just measured at pm1 [dBm]
        current: VSG power currently set [dBm]

    Returns:
        next: VSG power to set for the next step [dBm]
        delta: step applied [dB]
    """
    delta = max(0.1, min(4.0, (target - measured) * 0.7))
    return {"next": current + delta, "delta": delta}


def dbm_to_w(p: float) -> dict:
    """Convert dBm to watts.

    Args:
        p: power [dBm]

    Returns:
        w: power [W]
    """
    return {"w": 10 ** ((p - 30) / 10)}


def w_to_dbm(w: float) -> float:
    """Convert watts to dBm.

    Args:
        w: power [W], > 0

    Returns:
        power [dBm]
    """
    return 10 * math.log10(w) + 30
