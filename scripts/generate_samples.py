"""Generate the hand-crafted FIT sample set delivered under samples/.

Run with the project root on PYTHONPATH, e.g.::

    python3 scripts/generate_samples.py

The generator only depends on the small FIT writer in tests/fit_builder.py;
the produced files are verified against Garmin's official SDK by the test
suite (tests/test_samples.py).
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.fit_time import crc16  # noqa: E402
from tests.fit_builder import (  # noqa: E402
    ENUM,
    FitBuilder,
    Field,
    UINT8,
    UINT16,
    UINT32,
    f_timestamp,
)

GARMIN_EPOCH_OFFSET = 631065600  # 1989-12-31T00:00:00Z vs Unix epoch

# Real UTC instant at which the device first locks satellites and writes the
# timestamp_correlation message.
UTC_CORR = 1796977200 - GARMIN_EPOCH_OFFSET          # 2026-12-11 11:00:00 UTC
CLOCK_SKEW = 103_071_600                              # ~1193 days behind UTC
SYS_CORR = (UTC_CORR - CLOCK_SKEW) & 0xFFFFFFFF       # device RTC reading

# ---- message / field numbers (Garmin FIT profile 21.141) -----------------
MESG_FILE_ID = 0
MESG_DEVICE_INFO = 23
MESG_RECORD = 20
MESG_LAP = 19
MESG_SESSION = 18
MESG_EVENT = 21
MESG_TIMESTAMP_CORRELATION = 162
MESG_ACTIVITY = 34

OUT_DIR = os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "samples")


def file_id_mesg(time_created: int) -> list:
    return [
        Field(0, ENUM, 4),          # type: activity
        Field(1, UINT16, 1),        # manufacturer: garmin
        Field(2, UINT16, 2000),     # product
        Field(3, UINT32, 12345),    # serial_number
        Field(4, UINT32, time_created),
    ]


def record_mesg(ts: int, heart_rate: int, *, distance=None,
                speed=None) -> list:
    fields = [f_timestamp(ts), Field(3, UINT8, heart_rate)]
    if distance is not None:
        fields.append(Field(5, UINT32, distance))
    if speed is not None:
        fields.append(Field(6, UINT16, speed))
    return fields


def lap_mesg(ts: int, start_time: int, elapsed_ms: int,
             timer_ms: int) -> list:
    return [
        f_timestamp(ts),
        Field(2, UINT32, start_time),
        Field(7, UINT32, elapsed_ms),
        Field(8, UINT32, timer_ms),
        Field(3, UINT8, 1),         # lap_trigger: manual
    ]


def session_mesg(ts: int, start_time: int, elapsed_ms: int,
                 timer_ms: int) -> list:
    return [
        f_timestamp(ts),
        Field(2, UINT32, start_time),
        Field(7, UINT32, elapsed_ms),
        Field(8, UINT32, timer_ms),
        Field(1, ENUM, 1),          # sport: running
        Field(6, ENUM, 0),          # sub_sport
    ]


def event_mesg(ts: int) -> list:
    return [
        f_timestamp(ts),
        Field(0, ENUM, 0),          # event: timer
        Field(1, ENUM, 0),          # event_type: start
        Field(15, UINT32, ts),      # start_timestamp
    ]


def correlation_mesg(utc: int, system: int, local_ts: int) -> list:
    return [
        f_timestamp(utc),
        Field(1, UINT32, system),   # system_timestamp (device clock)
        Field(3, UINT32, local_ts),  # local_date_time
    ]


def activity_mesg(ts: int, local_ts: int) -> list:
    return [f_timestamp(ts), Field(5, UINT32, local_ts)]


def build_good_file() -> bytes:
    """Full scenario: compressed headers, mid-stream redefinition, cross lap."""
    b = FitBuilder(header_size=14)

    # --- pre-lock section, timestamps come from the drifting device clock ---
    b.add(MESG_FILE_ID, file_id_mesg(SYS_CORR - 180), local_num=0)
    b.add(MESG_EVENT, event_mesg(SYS_CORR - 180), local_num=1)
    b.add(MESG_DEVICE_INFO,
          [f_timestamp(SYS_CORR - 170), Field(0, UINT8, 0),
           Field(1, UINT16, 1), Field(2, UINT16, 2000)],
          local_num=2)

    # records with full timestamps first, then compressed timestamp headers
    b.add(MESG_RECORD, record_mesg(SYS_CORR - 120, 110), local_num=3)
    b.add(MESG_RECORD, record_mesg(SYS_CORR - 115, 112), local_num=3,
          compressed_offset=(SYS_CORR - 115) & 0x1F)
    b.add(MESG_RECORD, record_mesg(SYS_CORR - 110, 114), local_num=3,
          compressed_offset=(SYS_CORR - 110) & 0x1F)

    # lap 1: fully before the correlation point (closed right before lock)
    b.add(MESG_LAP,
          lap_mesg(SYS_CORR - 60, SYS_CORR - 120, 60_000, 55_000),
          local_num=4)

    # lap 2 opens before lock; first records still on the device clock
    b.add(MESG_RECORD, record_mesg(SYS_CORR - 30, 120), local_num=3,
          compressed_offset=(SYS_CORR - 30) & 0x1F)
    b.add(MESG_RECORD, record_mesg(SYS_CORR - 10, 122), local_num=3,
          compressed_offset=(SYS_CORR - 10) & 0x1F)

    # mid-stream local message redefinition: record gains a uint16 field
    b.add_definition_only(
        MESG_RECORD,
        [Field(253, UINT32, 0), Field(3, UINT8, 0), Field(7, UINT16, 0)],
        local_num=3)

    # the correlation message itself
    b.add(MESG_TIMESTAMP_CORRELATION,
          correlation_mesg(UTC_CORR, SYS_CORR, UTC_CORR + 8 * 3600),
          local_num=5)

    # --- post-lock section: UTC, first record carries a full timestamp ---
    b.add(MESG_RECORD,
          [f_timestamp(UTC_CORR + 5), Field(3, UINT8, 125),
           Field(7, UINT16, 300)],
          local_num=3)
    # subsequent records may use compressed headers again
    b.add(MESG_RECORD,
          [Field(253, UINT32, UTC_CORR + 10), Field(3, UINT8, 126),
           Field(7, UINT16, 305)],
          local_num=3,
          compressed_offset=(UTC_CORR + 10) & 0x1F)
    b.add(MESG_RECORD,
          [Field(253, UINT32, UTC_CORR + 15), Field(3, UINT8, 127),
           Field(7, UINT16, 310)],
          local_num=3,
          compressed_offset=(UTC_CORR + 15) & 0x1F)

    # lap 2 straddles the correlation point and is closed after lock
    b.add(MESG_LAP,
          lap_mesg(UTC_CORR + 30, SYS_CORR - 30, 60_000, 58_000),
          local_num=4)

    # session covers the whole activity, also straddles the point
    b.add(MESG_SESSION,
          session_mesg(UTC_CORR + 40, SYS_CORR - 180, 220_000, 200_000),
          local_num=6)
    b.add(MESG_ACTIVITY,
          activity_mesg(UTC_CORR + 45, UTC_CORR + 8 * 3600), local_num=7)
    return b.build()


def build_no_correlation_file() -> bytes:
    b = FitBuilder(header_size=12)
    b.add(MESG_FILE_ID, file_id_mesg(1_000_000_000), local_num=0)
    b.add(MESG_RECORD, record_mesg(1_000_000_060, 95), local_num=3)
    b.add(MESG_RECORD, record_mesg(1_000_000_065, 97), local_num=3,
          compressed_offset=(1_000_000_065) & 0x1F)
    b.add(MESG_LAP,
          lap_mesg(1_000_000_070, 1_000_000_060, 10_000, 9_000),
          local_num=4)
    return b.build()


def build_bad_files(good: bytes) -> dict:
    bad: dict = {}

    # 1. bad magic, offset 8
    d = bytearray(good)
    d[9] = ord("X")
    d[len(d) - 2:] = crc16(bytes(d), 0, len(d) - 2).to_bytes(2, "little")
    bad["bad_magic.fit"] = bytes(d)

    # 2. bad header size, offset 0
    d = bytearray(good)
    d[0] = 13
    bad["bad_header_size.fit"] = bytes(d)

    # 3. bad data CRC, first bad byte is the first CRC byte at data_end
    data_end = len(good) - 2
    d = bytearray(good)
    d[data_end] ^= 0xFF
    bad["bad_crc.fit"] = bytes(d)

    # 4. truncated record: chop the file before the last record ends
    d = bytearray(good)
    data_end = len(d) - 2
    # remove four payload bytes from the final activity record
    d = d[:data_end - 4]
    # adjust declared data size in the header and fix header CRC if present
    new_size = int.from_bytes(d[4:8], "little") - 4
    d[4:8] = new_size.to_bytes(4, "little")
    if d[0] == 14:
        d[12:14] = crc16(bytes(d), 0, 12).to_bytes(2, "little")
    d += crc16(bytes(d), 0, len(d)).to_bytes(2, "little")
    bad["bad_truncated_record.fit"] = bytes(d)

    # 5. data header referencing an undefined local message number
    d = bytearray(good)
    # the first data header follows the file_id definition block
    # (file header + reserved/arch/global/count + 5 field descriptors)
    first_data = d[0] + 6 + 5 * 3
    d[first_data] = 0x0E  # local message 14 was never defined
    d[len(d) - 2:] = crc16(bytes(d), 0, len(d) - 2).to_bytes(2, "little")
    bad["bad_undefined_local_msg.fit"] = bytes(d)

    return bad


def main() -> None:
    os.makedirs(OUT_DIR, exist_ok=True)
    good = build_good_file()
    with open(os.path.join(OUT_DIR, "activity_with_correlation.fit"), "wb") as f:
        f.write(good)
    no_corr = build_no_correlation_file()
    with open(os.path.join(OUT_DIR, "activity_no_correlation.fit"), "wb") as f:
        f.write(no_corr)
    for name, blob in build_bad_files(good).items():
        with open(os.path.join(OUT_DIR, name), "wb") as f:
            f.write(blob)
    print("samples written to", OUT_DIR)
    for name in sorted(os.listdir(OUT_DIR)):
        path = os.path.join(OUT_DIR, name)
        print(f"  {name}: {os.path.getsize(path)} bytes")
    print("UTC_CORR =", UTC_CORR, "SYS_CORR =", SYS_CORR,
          "delta =", (UTC_CORR - SYS_CORR) & 0xFFFFFFFF)


if __name__ == "__main__":
    main()
