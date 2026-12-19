"""Serial numbers, used by the flow (bench/flow.tcseq). Edit freely."""

import re


def next_serial(last: str, first: str = "SN-0001") -> str:
    """Propose the next UUT serial number.

    Increments the last number in the serial, keeping prefix, suffix and zero padding:
    'SN-0041' → 'SN-0042', 'A7-B' → 'A8-B'.

    Args:
        last: serial of the previous UUT (empty on the first run)
        first: serial to propose when there is no previous one

    Returns:
        the serial to propose to the operator
    """
    s = str(last or "")
    if not s:
        return first
    m = re.search(r"(\d+)(\D*)$", s)
    if not m:
        return s + "1"
    n = m.group(1)
    return s[:m.start(1)] + str(int(n) + 1).zfill(len(n)) + m.group(2)
