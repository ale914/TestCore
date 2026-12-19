"""Demo workspace: RF PA characterization (TestCore spec §2) + default flow."""

from .model import Bench, Sequence, SeqFile, Step, Variable, Workspace

S = Step.make


def _v(scope, name, vtype, value, direction="in", required=False, description=""):
    return Variable(scope, name, vtype, value, direction, required, description)


def make_bench():
    # Every instrument is the simulated RF bench of drivers/rfsim.py, run by TestCore: the role
    # says which instrument of the bench it plays. The resources are the ones TestCore declares
    # (read at connection); these are only what the editor shows before it.
    res = {"vsg": ["FREQ", "POWER", "OUTPUT", "MOD_TYPE"], "sa": ["FREQ", "SPAN", "RBW", "MARKER"],
           "osc1": ["CH1", "CH2", "TIMEBASE"], "pm1": ["POWER"], "pm2": ["POWER"], "pm3": ["POWER"],
           "pm4": ["POWER"], "psu1": ["VOLTAGE", "CURRENT", "OUTPUT"], "temp1": ["TEMP"]}
    inst = {name: {"driver": "drivers/rfsim.py", "options": {"role": name}, "resources": r}
            for name, r in res.items()}
    bench = Bench("RF-BENCH-01", inst, [
        _v("BenchVars", "cable_loss_db", "Number", 0.8),
        _v("BenchVars", "max_temp", "Number", 85.0),
    ])
    bench.report = "scripts/report_csv.py"      # CSV report at the end of every run
    # Corrections (data/…): RF losses at a frequency from s2p files, the drop of the supply cable
    # (50 mΩ) at a current. A Read / Test chooses one and gives its x.
    bench.corrections = {
        "pm2_out": "value - s21(x, 's2p/coupler_fwd.s2p', 's2p/cable_A.s2p')",
        "vdd_cable": "value - 0.05 * x",
    }
    bench.python = {"interpreter": ".venv/Scripts/python.exe", "timeout_s": 10}     # the Python steps
    return bench


def make_client():
    main = Sequence("Entry", "PA characterization over a frequency list: ramp to target power, then measure.")
    main.params = [_v("Params", "serial", "String", "", "in", True, "UUT serial number")]
    main.locals = [_v("Locals", "f", "Number", 0.0),
                   _v("Locals", "p_out", "Number", 0.0),
                   _v("Locals", "idd", "Number", 0.0)]
    main.groups["Setup"] = [
        S("Write", "VSG output OFF", instrument="vsg", resource="OUTPUT", value='"OFF"'),
        S("Write", "W-CDMA modulation", instrument="vsg", resource="MOD_TYPE", value='"W-CDMA"'),
        S("Write", "PSU 28 V", instrument="psu1", resource="VOLTAGE", value="28"),
        S("Write", "PSU ON", instrument="psu1", resource="OUTPUT", value='"ON"'),
        S("Test", "Supply voltage", result="vdd", instrument="psu1", mode="Resource",
          resource="VOLTAGE", unit="V", comp="EQ", nominal="28", tol="0.5"),
        S("Test", "SA identity", result="sa_idn", instrument="sa", mode="Raw",
          command="*IDN?", comp="STARTS", expected='"FAKE"'),
        S("Command", "Overcurrent guard",
          line='IWATCH psu1 CURRENT 100 MAX={FileVars.i_max} DO "ISAFE vsg"'),
    ]
    main.groups["Main"] = [
        S("Comment", "Frequency sweep: ramp to target power, then run the tests",
          details="below target the tests are not run"),
        S("Log", "Start", text="UUT {Params.serial}: {len(read_list('freqs.txt'))} frequencies"),
        S("ForEach", "For each frequency", var="Locals.f", items='read_list("freqs.txt")'),
        S("Write", "Set frequency", instrument="vsg", resource="FREQ", value="Locals.f"),
        S("Sub Sequence", "Ramp to target", sequence="Ramp",
          params={"target": "FileVars.target_power", "p_reached": "Locals.p_out"}),
        S("If", "Target reached?", cond="not TC.tripped and Locals.p_out >= FileVars.target_power"),
        S("Test", "ACPR", result="acpr", instrument="sa", mode="Raw",
          command=":CALC:ACPR:RES?", unit="dBc", comp="LE", high="-40"),
        S("Test", "ACPR channels", result="acpr_ch", instrument="sa", mode="Raw",
          command=":CALC:ACPR:ALL?", unit="dBc", comp="LE", high="-38"),
        S("Test", "OBW", result="obw", instrument="sa", mode="Raw",
          command=":CALC:OBW:RES?", unit="Hz", comp="LOG"),
        S("Test", "EVM", result="evm", instrument="sa", mode="Raw",
          command=":CALC:EVM:RES?", unit="%", comp="LE", high="2.5"),
        S("Test", "Pk-Pk", result="pk2pk", instrument="osc1", mode="Raw",
          command=":MEASURE:PK2PK? CH1", unit="V"),
        S("Test", "Output power", result="p_out", instrument="pm2", mode="Resource",
          resource="POWER", unit="dBm", comp="GE", low="FileVars.target_power - 1",
          corr="pm2_out", corr_at="Locals.f"),
        S("Test", "Drain current", result="idd", instrument="psu1",
          mode="Resource", resource="CURRENT", unit="A", comp="LE", high="3", target="Locals.idd"),
        S("Test", "Drain voltage at the UUT", result="vdd_uut", instrument="psu1", mode="Resource",
          resource="VOLTAGE", unit="V", comp="LOG", corr="vdd_cable", corr_at="Locals.idd"),
        S("Test", "UUT temperature", result="temp", instrument="temp1",
          mode="Resource", resource="TEMP", unit="°C", comp="LT", high="BenchVars.max_temp"),
        S("Else", "Else"),
        S("Log", "Target not reached", precondition="not TC.tripped",
          text="Target not reached at {Locals.f/1e6} MHz (pm1 = {round(Locals.p_out, 2)} dBm)"),
        S("End", "End"),
        S("Test", "No overcurrent", result="overcurrent_ok", mode="Expression",
          expr="not TC.tripped", comp="TRUE"),
        S("If", "Overcurrent?", cond="TC.tripped"),
        S("Log", "Overcurrent", text="Overcurrent at {Locals.f/1e6} MHz: {TC.trip} → next frequency"),
        S("Command", "Confirm the trip", line="BCLEAR"),
        S("End", "End"),
        S("Write", "VSG OFF", instrument="vsg", resource="OUTPUT", value='"OFF"'),
        S("Write", "VSG -80 dBm", instrument="vsg", resource="POWER", value="-80"),
        S("End", "End"),
    ]
    main.groups["Cleanup"] = [
        S("Write", "VSG output OFF", instrument="vsg", resource="OUTPUT", value='"OFF"'),
        S("Write", "VSG -80 dBm", instrument="vsg", resource="POWER", value="-80"),
        S("Write", "PSU OFF", instrument="psu1", resource="OUTPUT", value='"OFF"'),
    ]

    ramp = Sequence("Ramp", "Closed-loop ramp: raise VSG power until pm1 ≥ target.")
    ramp.params = [_v("Params", "target", "Number", 30.0, "in", False, "Target output power at pm1 [dBm]"),
                   _v("Params", "p_reached", "Number", 0.0, "out", False,
                      "Power actually reached at the end of the ramp [dBm]")]
    ramp.locals = [_v("Locals", "pset", "Number", 0.0),
                   _v("Locals", "p", "Number", 0.0),
                   _v("Locals", "n", "Number", 0.0)]
    ramp.groups["Main"] = [
        S("Assign", "Initial power", target="Locals.pset", expr="FileVars.start_power"),
        S("Assign", "Reset counter", target="Locals.n", expr="0"),
        S("Write", "Set power", instrument="vsg", resource="POWER", value="Locals.pset"),
        S("Write", "VSG ON", instrument="vsg", resource="OUTPUT", value='"ON"'),
        S("Read", "Read pm1", instrument="pm1", resource="POWER", target="Locals.p"),
        S("While", "While below target", cond="Locals.p < Params.target and Locals.n < FileVars.max_steps and not TC.tripped"),
        S("Python", "Compute step", module="rf_utils", function="ramp_step",
          inputs={"target": "Params.target", "measured": "Locals.p", "current": "Locals.pset"},
          outputs={"next": "Locals.pset"}),
        S("Write", "Set power", instrument="vsg", resource="POWER", value="Locals.pset"),
        S("Read", "Read pm1", instrument="pm1", resource="POWER", target="Locals.p"),
        S("Assign", "Count steps", target="Locals.n", expr="Locals.n + 1"),
        S("End", "End"),
        S("Test", "No overshoot", result="ramp_overshoot_ok", mode="Expression",
          expr="Locals.p <= Params.target + 3", comp="TRUE"),
        S("Assign", "Return power", target="Params.p_reached", expr="Locals.p"),
        S("Log", "Ramp result", text="Ramp: {Locals.n} steps, pm1 = {round(Locals.p, 2)} dBm"),
    ]

    f = SeqFile("rf_char.tcseq", "client", [
        _v("FileVars", "target_power", "Number", 30.0),
        _v("FileVars", "start_power", "Number", -20.0),
        _v("FileVars", "max_steps", "Number", 25.0),
        _v("FileVars", "i_max", "Number", 3.0),
    ], [main, ramp])
    return f


def make_flow():
    run = Sequence("Run", "Entry point: one UUT, sequential execution. Cleanup always closes the DB "
                          "record with the UUT outcome and releases the bench.")
    run.groups["Setup"] = [
        S("Hook", "BenchSetup", hook="BenchSetup", params={}),
    ]
    run.groups["Main"] = [
        S("Hook", "BeforeUUT", hook="BeforeUUT", params={"serial": "FileVars.serial"}),
        S("DB Open", "Open DB run", serial="FileVars.serial"),
        S("Hook", "Entry", hook="Entry", params={"serial": "FileVars.serial"}),
        S("Hook", "AfterUUT", hook="AfterUUT", params={}),
    ]
    run.groups["Cleanup"] = [
        S("DB Close", "Close DB run (UUT outcome)", status="uut_outcome()"),
        S("Hook", "BenchCleanup", hook="BenchCleanup", params={}),
    ]
    setup = Sequence("BenchSetup", "Default: lock and initialize the whole bench. The test sequence "
                                     "file may override it (e.g. warm-up, self-check, config files).")
    setup.locals = [_v("Locals", "idn", "String", ""), _v("Locals", "t_amb", "Number", 0.0)]
    setup.groups["Main"] = [
        S("Take", "Take bench"),
        S("Init", "Initialize instruments", instruments="*"),
        S("Raw", "SA identity", instrument="sa", command="*IDN?", target="Locals.idn"),
        S("Tag", "SA firmware", key="sa_idn", value="Locals.idn"),
        S("Read", "Ambient temperature", instrument="temp1", resource="TEMP", target="Locals.t_amb"),
        S("Tag", "Ambient", key="ambient_temp_C", value="round(Locals.t_amb, 1)"),
    ]
    cleanup = Sequence("BenchCleanup", "Default: release the bench (TC applies safe_state).")
    cleanup.groups["Main"] = [
        S("Release", "Release bench"),
    ]
    pre = Sequence("BeforeUUT", "Default: ask the operator for the serial number, proposing the last one "
                             "+ 1. The test sequence file may override it (barcode, MES lookup, …).")
    pre.params = [_v("Params", "serial", "String", "", "out", False, "Serial entered by the operator")]
    pre.locals = [_v("Locals", "proposed", "String", "")]
    pre.groups["Main"] = [
        S("Python", "Propose serial", module="serials", function="next_serial",
          inputs={"last": "FileVars.last_serial"}, outputs={"return": "Locals.proposed"}),
        S("Message", "UUT serial", text="UUT serial number", buttons="OK/Cancel",
          target="Params.serial", default="Locals.proposed"),
        S("Assign", "Remember serial", target="FileVars.last_serial", expr="Params.serial"),
    ]
    post = Sequence("AfterUUT", "Default: log the UUT outcome.")
    post.groups["Main"] = [S("Log", "UUT outcome", text="UUT {FileVars.serial}: {uut_outcome()}")]
    last = _v("FileVars", "last_serial", "String", "")
    last.persistent = True
    return SeqFile("flow.tcseq", "flow", [
        _v("FileVars", "serial", "String", ""),
        last,
    ], [run, setup, pre, post, cleanup], entry="Run")


def make_workspace():
    return Workspace(make_client(), make_flow(), make_bench())
