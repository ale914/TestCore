"""TestCore driver that simulates the demo RF bench of TCSeq.

A toy power amplifier test setup: a signal generator (vsg) drives a PA powered
by a supply (psu1); power meters, a spectrum analyzer, an oscilloscope and a
temperature probe look at its output. The PA compresses and saturates, heats
up, draws more current with more output power.

One file for every instrument of the bench: TestCore loads a driver file once,
so all the instruments that use it share the simulated world below. Which
instrument this is comes from the option `role=` of IADD (the bench file):

    vsg   C:/.../drivers/rfsim.py role=vsg
    pm1   C:/.../drivers/rfsim.py role=pm1

vsg and psu1 are sources: their safe state switches the output off and
TestCore switches them off on BSAFE and on a guard that trips.
"""

import math
import random
import time

from testcore import BaseDriver, DriverError

DEFAULTS = {
    "vsg": {"FREQ": "900000000", "POWER": "-80", "OUTPUT": "OFF", "MOD_TYPE": "CW"},
    "sa": {"FREQ": "900000000", "SPAN": "10000000", "RBW": "30000", "MARKER": "-90"},
    "osc1": {"CH1": "0", "CH2": "0", "TIMEBASE": "1e-06"},
    "pm1": {"POWER": "-70"}, "pm2": {"POWER": "-90"},
    "pm3": {"POWER": "-90"}, "pm4": {"POWER": "-90"},
    "psu1": {"VOLTAGE": "0", "CURRENT": "0", "OUTPUT": "OFF"},
    "temp1": {"TEMP": "25"},
}
SOURCES = ("vsg", "psu1")

WORLD = {}                      # role -> {resource: value}, shared by every instrument
RND = random.Random(42)


def _values(role):
    if role not in WORLD:
        WORLD[role] = dict(DEFAULTS[role])
    return WORLD[role]


def _on(role):
    return str(_values(role)["OUTPUT"]).upper() in ("ON", "1")


def _pout():
    """Output power of the PA, dBm."""
    vsg = _values("vsg")
    if not _on("vsg"):
        return -70.0 + RND.gauss(0, 0.2)
    f = float(vsg["FREQ"]) / 1e9
    if not _on("psu1"):
        return float(vsg["POWER"]) - 20.0               # unbiased PA: lossy
    lin = float(vsg["POWER"]) + 46.0 - 1.5 * f
    out = lin if lin < 28 else 28 + (lin - 28) * 0.5
    psat = 33.0 - 2.0 * f
    return min(out, psat) + RND.gauss(0, 0.03)


def _live(role, resource):
    p = _pout()
    if role == "pm1" and resource == "POWER":
        return p
    if role == "pm2" and resource == "POWER":
        return p - 20.0
    if role == "pm3" and resource == "POWER":
        return p - 35.0 + RND.gauss(0, 0.1)
    if role == "psu1" and resource == "CURRENT":
        return (0.35 + max(0.0, 10 ** ((p - 30) / 10)) * 0.6) if _on("psu1") else 0.0
    if role == "temp1" and resource == "TEMP":
        return 25.0 + 0.25 * max(0.0, p - 15) + RND.gauss(0, 0.05)
    if role == "sa" and resource == "MARKER":
        return p - 30.0
    return None


def _num(x):
    return f"{x:.6g}"


class RfSimDriver(BaseDriver):

    def connect(self, config):
        role = str(config.get("role", ""))
        if role not in DEFAULTS:
            raise DriverError(f"rfsim: role={role!r} unknown, one of {', '.join(DEFAULTS)}")
        self.role = role
        self.SAFE_STATE_CRITICAL = role in SOURCES
        _values(role)

    def disconnect(self):
        pass

    def init(self, selftest=False):
        WORLD[self.role] = dict(DEFAULTS[self.role])

    def configure(self, config_path):
        pass

    def discover(self):
        return list(DEFAULTS[self.role])

    def read(self, resource):
        values = _values(self.role)
        if resource not in values:
            raise DriverError(f"unknown resource: {resource}")
        live = _live(self.role, resource)
        if live is not None:
            values[resource] = _num(live)
        return values[resource]

    def write(self, resource, value):
        values = _values(self.role)
        if resource not in values:
            raise DriverError(f"unknown resource: {resource}")
        values[resource] = str(value)

    def passthrough(self, command):
        c = command.strip().upper()
        if not c.endswith("?") and "?" not in c:
            return "OK"                         # a setting: SCPI drivers answer OK
        if c == "*IDN?":
            return f"FAKE,rfsim-{self.role},SN{sum(map(ord, self.role)) * 37 % 100000:05d},1.0"
        if c.startswith("SIM:DELAY?"):          # a slow instrument: answers after the seconds given
            time.sleep(float(c.split()[1]) if len(c.split()) > 1 else 1.0)
            return "1"
        p = _pout()
        if self.role == "sa":
            if "ACPR:ALL" in c:                 # adjacent channels L2, L1, U1, U2
                base = -48.0 + 0.9 * max(0.0, p - 24)
                return ",".join(f"{base + d + RND.gauss(0, 0.2):.2f}"
                                for d in (-6.0, 0.0, 0.4, -5.5))
            if "ACPR" in c:
                return f"{-48.0 + 0.9 * max(0.0, p - 24) + RND.gauss(0, 0.2):.2f}"
            if "OBW" in c:
                return f"{round(4.18e6 + RND.gauss(0, 0.01e6), -3):.0f}"
            if "EVM" in c:
                return f"{0.9 + 0.35 * max(0.0, p - 27) + abs(RND.gauss(0, 0.05)):.3f}"
        if self.role.startswith("osc") and "PK2PK" in c:
            return f"{2 * math.sqrt(2 * 50 * 10 ** ((p - 30) / 10)) * 0.01:.5f}"
        raise DriverError(f"rfsim {self.role}: query not simulated: {command}")

    def wait_complete(self):
        pass

    def load(self, target, file_path):
        raise DriverError("rfsim: load not simulated")

    def save(self, target, file_path):
        raise DriverError("rfsim: save not simulated")

    def safe_state(self):
        values = _values(self.role)
        if self.role == "vsg":
            values.update(OUTPUT="OFF", POWER="-80")
        elif self.role == "psu1":
            values["OUTPUT"] = "OFF"

    def info(self):
        return {"vendor": "TCSeq", "model": f"rfsim-{self.role}", "serial": "0", "version": "1"}
