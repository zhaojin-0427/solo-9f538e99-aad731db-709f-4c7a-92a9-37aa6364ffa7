"""FIT timestamp-correction engine (standard library only).

Implements the correction described in the project specification:

* A FIT file whose device clock was not yet GPS-synchronised contains a
  ``timestamp_correlation`` message (global mesg 162).  Its ``timestamp``
  field (253) is the real UTC second, its ``system_timestamp`` field (1) is
  the device clock reading at the same instant.
* Every absolute time field whose value belongs to the device-clock domain
  is shifted by ``delta = timestamp - system_timestamp`` (mod 2**32).  This
  covers records before the correlation message as well as fields such as a
  lap ``start_time`` embedded in a message written after the point.
* Compressed-timestamp headers are expanded in place into normal headers
  (identical byte length) so the output decodes on SDKs without compressed
  header support; pre-lock instances receive the shifted full timestamp and
  the first post-correlation record of every local message chain therefore
  carries a complete timestamp.
* ``total_elapsed_time`` of laps / sessions straddling the correlation point
  is recomputed from the corrected start time and the unchanged end time.
* Nothing else changes; the file keeps its exact length and only time-related
  bytes plus the final CRC differ.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

FIT_MAGIC = b".FIT"
HEADER_SIZE_FIXED = 12
HEADER_SIZE_WITH_CRC = 14
CRC_SIZE = 2
DEFINITION_HEADER_MASK = 0x40
DEVELOPER_FIELDS_MASK = 0x20
COMPRESSED_HEADER_MASK = 0x80
LOCAL_MESG_MASK = 0x0F
COMPRESSED_LOCAL_MESG_MASK = 0x03
COMPRESSED_TIME_OFFSET_MASK = 0x1F

MESG_TIMESTAMP_CORRELATION = 162
MESG_SESSION = 18
MESG_LAP = 19
FIELD_TIMESTAMP = 253
FIELD_SYSTEM_TIMESTAMP = 1
FIELD_START_TIME = 2
FIELD_TOTAL_ELAPSED_TIME = 7

# FIT base-type id -> (size in bytes, signed?)
_BASE_TYPES: Dict[int, Tuple[int, bool]] = {
    0x00: (1, False),  # enum
    0x01: (1, True),   # sint8
    0x02: (1, False),  # uint8
    0x07: (1, False),  # string (special-cased)
    0x83: (2, True),   # sint16
    0x84: (2, False),  # uint16
    0x85: (4, True),   # sint32
    0x86: (4, False),  # uint32
    0x88: (4, True),   # float32
    0x89: (8, True),   # float64
    0x8A: (1, False),  # uint8z
    0x8B: (2, False),  # uint16z
    0x8C: (4, False),  # uint32z
    0x8D: (1, False),  # byte
    0x8E: (8, True),   # sint64
    0x8F: (8, False),  # uint64
    0x90: (8, False),  # uint64z
}

# Every (global mesg number, field number) whose profile type is
# date_time or local_date_time (Garmin FIT SDK Profile 21.141.00).
# Values in these fields are absolute seconds (UTC for date_time, local
# timezone for local_date_time) and therefore receive the same rigid shift.
TIME_FIELDS: Dict[Tuple[int, int], str] = {}


def _init_time_fields() -> None:
    table = (
        (0, 4), (2, 39), (15, 2), (15, 3),
        (18, 2), (18, 253),
        (19, 2), (19, 253),
        (20, 253),
        (21, 15), (21, 253),
        (23, 253),
        (28, 3), (28, 6),
        (30, 253),
        (32, 1),
        (33, 253),
        (34, 5), (34, 253),
        (51, 253),
        (55, 11), (55, 253),
        (72, 4), (72, 253),
        (80, 253), (81, 253),
        (101, 2), (101, 253),
        (103, 0), (103, 253),
        (128, 9), (128, 253),
        (129, 1), (129, 2), (129, 253),
        (132, 253),
        (142, 2), (142, 253),
        (160, 6), (160, 253),
        (161, 253),
        (162, 1), (162, 3), (162, 253),
        (164, 253), (165, 253), (167, 253), (169, 253),
        (174, 6), (174, 253),
        (177, 253), (178, 253),
        (187, 1), (187, 3),
        (188, 253),
        (208, 253), (209, 253), (210, 253), (211, 253),
        (216, 253),
        (225, 6), (225, 254),
        (227, 1), (229, 0),
        (258, 253), (268, 253), (269, 253), (275, 253),
        (285, 253), (289, 253), (290, 253), (297, 253),
        (302, 253), (304, 253), (305, 253), (306, 253),
        (307, 253), (308, 253),
        (312, 9), (312, 27),
        (314, 253), (315, 253), (317, 253),
        (319, 253), (323, 253),
        (370, 253), (371, 253), (372, 253),
        (375, 253), (376, 253),
        (387, 253), (388, 253), (389, 253),
        (398, 0), (398, 253),
        (409, 253),
    )
    for mesg_num, field_num in table:
        TIME_FIELDS[(mesg_num, field_num)] = "date_time"


_init_time_fields()


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class FitFormatError(Exception):
    """Raised for an invalid FIT file.  ``offset`` is the first bad byte."""

    def __init__(self, message: str, offset: int):
        super().__init__(f"{message} at byte {offset}")
        self.message = message
        self.offset = offset


# ---------------------------------------------------------------------------
# CRC (identical algorithm to Garmin's CrcCalculator)
# ---------------------------------------------------------------------------

_CRC_TABLE = (
    0x0000, 0xCC01, 0xD801, 0x1400, 0xF001, 0x3C00, 0x2800, 0xE401,
    0xA001, 0x6C00, 0x7800, 0xB401, 0x5000, 0x9C01, 0x8801, 0x4400,
)


def crc16(data: bytes, start: int = 0, end: Optional[int] = None) -> int:
    if end is None:
        end = len(data)
    crc = 0
    for i in range(start, end):
        byte = data[i]
        # low nibble
        tmp = _CRC_TABLE[crc & 0xF]
        crc = (crc >> 4) & 0x0FFF
        crc = crc ^ tmp ^ _CRC_TABLE[byte & 0xF]
        # high nibble
        tmp = _CRC_TABLE[crc & 0xF]
        crc = (crc >> 4) & 0x0FFF
        crc = crc ^ tmp ^ _CRC_TABLE[(byte >> 4) & 0xF]
    return crc


# ---------------------------------------------------------------------------
# Parsed structures
# ---------------------------------------------------------------------------


@dataclass
class FieldDef:
    field_def_num: int
    size: int
    base_type: int


@dataclass
class DeveloperFieldDef:
    field_num: int
    size: int
    dev_data_index: int


@dataclass
class Definition:
    local_num: int
    global_mesg_num: int
    endian: str  # "little" / "big"
    record_len: int
    fields: List[FieldDef]
    dev_fields: List[DeveloperFieldDef]
    header_offset: int
    has_253: bool = False
    field_253: Optional[FieldDef] = None
    field_253_offset: int = -1


@dataclass
class DataRecord:
    local_num: int
    definition: Definition
    header_offset: int
    data_offset: int  # first byte of data payload
    compressed: bool
    time_offset: int  # compressed-header time offset, or -1
    raw_timestamp: Optional[int]  # decoded absolute timestamp (uint32 view)
    sequence: int  # global index of this data record, 0-based


@dataclass
class ParsedFile:
    header_size: int
    data_size: int
    data_start: int
    data_end: int  # index just past data section; CRC starts here
    records: List[DataRecord]
    definitions: Dict[int, Definition]
    correlation: Optional[DataRecord]
    correlation_seq: int


# ---------------------------------------------------------------------------
# Low level helpers
# ---------------------------------------------------------------------------


def _uint32(value: int) -> int:
    return value & 0xFFFFFFFF


def _int32(value: int) -> int:
    value &= 0xFFFFFFFF
    return value - 0x100000000 if value & 0x80000000 else value


def _read_uint(data: bytes, offset: int, size: int, endian: str) -> int:
    if offset + size > len(data):
        raise FitFormatError("record truncated", offset)
    return int.from_bytes(data[offset:offset + size], endian, signed=False)


def _write_uint32(buf: bytearray, offset: int, value: int,
                  endian: str) -> None:
    buf[offset:offset + 4] = _uint32(value).to_bytes(4, endian)


def _field_value_offset(definition: Definition, field_num: int) -> int:
    offset = 0
    for fdef in definition.fields:
        if fdef.field_def_num == field_num:
            return offset
        offset += fdef.size
    return -1


# ---------------------------------------------------------------------------
# Header / whole-file validation
# ---------------------------------------------------------------------------


def validate_header(data: bytes) -> Tuple[int, int, int]:
    """Return (header_size, data_size, data_end). Raises FitFormatError."""
    if len(data) < HEADER_SIZE_FIXED:
        raise FitFormatError("file shorter than FIT header", 0)
    header_size = data[0]
    if header_size not in (HEADER_SIZE_FIXED, HEADER_SIZE_WITH_CRC):
        raise FitFormatError("invalid header size", 0)
    if len(data) < header_size:
        raise FitFormatError("file shorter than declared header", 0)
    if data[8:12] != FIT_MAGIC:
        raise FitFormatError("bad FIT magic number", 8)
    data_size = int.from_bytes(data[4:8], "little", signed=False)
    data_start = header_size
    data_end = data_start + data_size
    if data_end + CRC_SIZE != len(data):
        raise FitFormatError(
            "declared data size does not match file length", 4)
    if header_size == HEADER_SIZE_WITH_CRC:
        stored_header_crc = int.from_bytes(data[12:14], "little")
        if stored_header_crc != crc16(data, 0, 12):
            raise FitFormatError("bad header CRC", 12)
    return header_size, data_size, data_end


def validate_file_crc(data: bytes, data_end: int) -> None:
    stored = int.from_bytes(data[data_end:data_end + 2], "little")
    actual = crc16(data, 0, data_end)
    if stored != actual:
        raise FitFormatError("bad file CRC", data_end)


# ---------------------------------------------------------------------------
# Definition / data parsing
# ---------------------------------------------------------------------------


def _parse_definition(data: bytes, offset: int,
                      local_num: int) -> Tuple[Definition, int]:
    header_offset = offset
    start = offset + 1
    if start + 5 > len(data):
        raise FitFormatError("truncated definition message", offset)
    if data[start] != 0:
        raise FitFormatError("invalid definition reserved byte", start)
    arch = data[start + 1]
    if arch == 0:
        endian = "little"
    elif arch == 1:
        endian = "big"
    else:
        raise FitFormatError("invalid endianness in definition", start + 1)
    global_mesg_num = int.from_bytes(
        data[start + 2:start + 4], endian, signed=False)
    num_fields = data[start + 4]
    pos = start + 5

    fields: List[FieldDef] = []
    record_len = 0
    for _ in range(num_fields):
        if pos + 3 > len(data):
            raise FitFormatError("truncated field definition", pos)
        fdn = data[pos]
        size = data[pos + 1]
        base_type = data[pos + 2]
        pos += 3
        if (base_type & 0x9F) not in _BASE_TYPES:
            raise FitFormatError("unknown field base type", pos - 1)
        if size == 0:
            raise FitFormatError("zero-sized field definition", pos - 2)
        fields.append(FieldDef(fdn, size, base_type))
        record_len += size

    dev_fields: List[DeveloperFieldDef] = []
    if data[offset] & DEVELOPER_FIELDS_MASK:
        if pos >= len(data):
            raise FitFormatError("missing developer field count", pos)
        num_dev = data[pos]
        pos += 1
        for _ in range(num_dev):
            if pos + 3 > len(data):
                raise FitFormatError(
                    "truncated developer field definition", pos)
            field_num = data[pos]
            size = data[pos + 1]
            dev_data_index = data[pos + 2]
            pos += 3
            if size == 0:
                raise FitFormatError("zero-sized developer field", pos - 2)
            dev_fields.append(DeveloperFieldDef(field_num, size,
                                                dev_data_index))
            record_len += size

    definition = Definition(
        local_num=local_num,
        global_mesg_num=global_mesg_num,
        endian=endian,
        record_len=record_len,
        fields=fields,
        dev_fields=dev_fields,
        header_offset=header_offset,
    )
    for fdef in fields:
        if fdef.field_def_num == FIELD_TIMESTAMP:
            definition.has_253 = True
            definition.field_253 = fdef
            definition.field_253_offset = _field_value_offset(
                definition, FIELD_TIMESTAMP)
    return definition, pos


def parse_fit(data: bytes, *, check_crc: bool = True) -> ParsedFile:
    header_size, _data_size, data_end = validate_header(data)
    if check_crc:
        validate_file_crc(data, data_end)

    data_start = header_size
    definitions: Dict[int, Definition] = {}
    records: List[DataRecord] = []
    correlation: Optional[DataRecord] = None
    correlation_seq = -1

    pos = data_start
    seq = 0
    # last decoded full timestamp per local message number
    last_timestamp: Dict[int, int] = {}

    while pos < data_end:
        header_offset = pos
        header = data[pos]
        if header & COMPRESSED_HEADER_MASK:
            # compressed timestamp header: 1 1 1 local-mesg(2) time-offset(5)
            local_num = (header >> 5) & COMPRESSED_LOCAL_MESG_MASK
            if local_num not in definitions:
                raise FitFormatError(
                    "compressed header references undefined local message",
                    header_offset)
            definition = definitions[local_num]
            if not definition.has_253:
                raise FitFormatError(
                    "compressed header for definition without timestamp field",
                    header_offset)
            time_offset = header & COMPRESSED_TIME_OFFSET_MASK
            data_offset = pos + 1
            if data_offset + definition.record_len > data_end:
                raise FitFormatError("data record truncated", header_offset)
            prev = last_timestamp.get(local_num)
            if prev is None:
                raise FitFormatError(
                    "compressed timestamp without prior full timestamp",
                    header_offset)
            ts = (prev & 0xFFFFFFE0) + time_offset
            if ts < (prev & 0xFFFFFFE0):
                ts += 32
            record = DataRecord(
                local_num=local_num,
                definition=definition,
                header_offset=header_offset,
                data_offset=data_offset,
                compressed=True,
                time_offset=time_offset,
                raw_timestamp=ts,
                sequence=seq,
            )
            last_timestamp[local_num] = ts
            records.append(record)
            pos = data_offset + definition.record_len
        else:
            local_num = header & LOCAL_MESG_MASK
            if header & DEFINITION_HEADER_MASK:
                definition, new_pos = _parse_definition(
                    data, pos, local_num)
                definitions[local_num] = definition
                pos = new_pos
                continue
            # normal data header
            if local_num not in definitions:
                raise FitFormatError(
                    "data record references undefined local message",
                    header_offset)
            definition = definitions[local_num]
            data_offset = pos + 1
            if data_offset + definition.record_len > data_end:
                raise FitFormatError("data record truncated", header_offset)
            raw_ts: Optional[int] = None
            if definition.has_253:
                fdef = definition.field_253
                if fdef.base_type != 0x86:  # date_time must be uint32
                    raise FitFormatError(
                        "timestamp field is not uint32",
                        data_offset + definition.field_253_offset)
                raw_ts = _read_uint(
                    data, data_offset + definition.field_253_offset, 4,
                    definition.endian)
                last_timestamp[local_num] = raw_ts
            record = DataRecord(
                local_num=local_num,
                definition=definition,
                header_offset=header_offset,
                data_offset=data_offset,
                compressed=False,
                time_offset=-1,
                raw_timestamp=raw_ts,
                sequence=seq,
            )
            records.append(record)
            pos = data_offset + definition.record_len
        seq += 1

        if (definition.global_mesg_num == MESG_TIMESTAMP_CORRELATION
                and correlation is None):
            correlation = record
            correlation_seq = record.sequence

    if pos != data_end:
        raise FitFormatError("data section overrun", data_end)

    return ParsedFile(
        header_size=header_size,
        data_size=data_end - data_start,
        data_start=data_start,
        data_end=data_end,
        records=records,
        definitions=definitions,
        correlation=correlation,
        correlation_seq=correlation_seq,
    )


# ---------------------------------------------------------------------------
# Correction
# ---------------------------------------------------------------------------


@dataclass
class CorrectionReport:
    corrected: bool
    delta: int
    correlation_offset: int = -1
    shifted_fields: int = 0
    expanded_headers: int = 0
    elapsed_fields: int = 0
    idempotent_resubmission: bool = False
    notes: List[str] = field(default_factory=list)


def _read_field_uint32(data: bytes, record: DataRecord,
                       field_num: int) -> Optional[int]:
    definition = record.definition
    offset = 0
    for fdef in definition.fields:
        if fdef.field_def_num == field_num:
            if fdef.base_type != 0x86 or fdef.size < 4:
                return None
            return _read_uint(data, record.data_offset + offset, 4,
                              definition.endian)
        offset += fdef.size
    return None


def _correlation_delta(data: bytes,
                       record: DataRecord) -> Tuple[int, int, int]:
    """Return (delta, utc_timestamp, system_timestamp) from mesg 162."""
    definition = record.definition
    utc: Optional[int] = None
    system: Optional[int] = None
    offset = 0
    for fdef in definition.fields:
        if fdef.field_def_num == FIELD_TIMESTAMP and fdef.base_type == 0x86:
            utc = _read_uint(data, record.data_offset + offset, 4,
                             definition.endian)
        elif (fdef.field_def_num == FIELD_SYSTEM_TIMESTAMP
              and fdef.base_type == 0x86):
            system = _read_uint(data, record.data_offset + offset, 4,
                                definition.endian)
        offset += fdef.size
    if utc is None or system is None:
        raise FitFormatError(
            "timestamp_correlation missing timestamp/system_timestamp",
            record.header_offset)
    return _uint32(utc - system), utc, system


def _write_total_elapsed_ms(buf: bytearray, record: DataRecord,
                            value_ms: int) -> None:
    definition = record.definition
    offset = 0
    for fdef in definition.fields:
        if (fdef.field_def_num == FIELD_TOTAL_ELAPSED_TIME
                and fdef.base_type == 0x86 and fdef.size >= 4):
            _write_uint32(buf, record.data_offset + offset,
                          _uint32(value_ms), definition.endian)
            return
        offset += fdef.size


def correct_fit(data: bytes) -> Tuple[bytes, CorrectionReport]:
    """Return the corrected FIT file (same length) plus a report."""
    parsed = parse_fit(data, check_crc=True)

    if parsed.correlation is None:
        # No correlation message: return the bytes untouched.
        return bytes(data), CorrectionReport(corrected=False, delta=0)

    corr = parsed.correlation
    delta, utc_ts, sys_ts = _correlation_delta(data, corr)

    # Idempotency: in an uncorrected file the pre-lock timestamps share the
    # device-clock domain with system_timestamp (same value modulo 2**32 at
    # the correlation instant).  After correction those instants instead sit
    # next to the UTC timestamp, so compare the closest pre-lock record.
    already = False
    pre_records = [r for r in parsed.records
                   if r.sequence < corr.sequence
                   and r.raw_timestamp is not None]
    if pre_records:
        last_pre = max(r.raw_timestamp for r in pre_records)
        dist_sys = abs(_int32(_uint32(last_pre - sys_ts)))
        dist_utc = abs(_int32(_uint32(last_pre - utc_ts)))
        already = dist_utc < dist_sys
    if already or delta == 0:
        return bytes(data), CorrectionReport(
            corrected=False, delta=delta,
            correlation_offset=corr.header_offset,
            idempotent_resubmission=True)

    buf = bytearray(data)
    report = CorrectionReport(
        corrected=True, delta=delta,
        correlation_offset=corr.header_offset)

    shifted = 0
    expanded = 0
    elapsed_fields = 0

    # corrected full timestamp per local message number (compressed anchors)
    corrected_ts: Dict[int, int] = {}

    def belongs_to_device_clock(value: int) -> bool:
        """Classify an absolute second as a device-clock (pre-lock) value."""
        if value == 0xFFFFFFFF:
            return False  # FIT "invalid" sentinel: never touch
        dist_sys = abs(_int32(_uint32(value - sys_ts)))
        dist_utc = abs(_int32(_uint32(value - utc_ts)))
        return dist_sys <= dist_utc

    for record in parsed.records:
        definition = record.definition
        gnum = definition.global_mesg_num
        is_correlation = gnum == MESG_TIMESTAMP_CORRELATION
        payload = record.data_offset
        field_offset = 0

        # ---- shift every profile time field in the device-clock domain ----
        for fdef in definition.fields:
            if ((gnum, fdef.field_def_num) in TIME_FIELDS
                    and fdef.base_type == 0x86):
                if fdef.size < 4 or fdef.size % 4 != 0:
                    raise FitFormatError(
                        "invalid size for date_time field",
                        payload + field_offset)
                # date_time fields may be arrays of uint32 seconds
                for element in range(fdef.size // 4):
                    at = payload + field_offset + element * 4
                    old = _read_uint(buf, at, 4, definition.endian)
                    if not is_correlation and belongs_to_device_clock(old):
                        new_value = _uint32(old + delta)
                        _write_uint32(buf, at, new_value, definition.endian)
                        shifted += 1
                        if fdef.field_def_num == FIELD_TIMESTAMP:
                            corrected_ts[record.local_num] = new_value
            field_offset += fdef.size

        # ---- expand compressed timestamp headers in place ----
        # Both header kinds are one byte; a compressed-header definition must
        # contain field 253, so length is unchanged and the first record of
        # each post-correlation chain carries a complete timestamp.
        if record.compressed:
            if not definition.has_253:
                raise FitFormatError(
                    "cannot expand compressed header without timestamp field",
                    record.header_offset)
            if record.sequence < corr.sequence:
                new_ts = corrected_ts.get(record.local_num)
                if new_ts is None:
                    raise FitFormatError(
                        "compressed timestamp without decodable anchor",
                        record.header_offset)
            else:
                new_ts = _uint32(record.raw_timestamp)
            voff = definition.field_253_offset
            if voff < 0:
                voff = _field_value_offset(definition, FIELD_TIMESTAMP)
            buf[record.header_offset] = record.local_num & LOCAL_MESG_MASK
            _write_uint32(buf, record.data_offset + voff,
                          new_ts, definition.endian)
            expanded += 1
            if record.sequence > corr.sequence:
                report.notes.append(
                    f"local message {record.local_num} first post-correlation "
                    f"record at byte {record.header_offset} carries a full "
                    f"timestamp ({new_ts})")

    # ---- recompute total_elapsed_time for straddling laps / sessions ----
    # Ordered list of (absolute second, sequence) for every record carrying a
    # full timestamp, used to locate start/end instants by value with a
    # positional fallback when no record shares the exact second.
    timed_points = sorted(
        (_uint32(r.raw_timestamp), r.sequence)
        for r in parsed.records if r.raw_timestamp is not None)

    def locate_seq(value: int, *, prefer_first: bool) -> Optional[int]:
        value = _uint32(value)
        exact = [seq for ts, seq in timed_points if ts == value]
        if exact:
            return exact[0] if prefer_first else exact[-1]
        # fallback: position of the nearest record instant
        if not timed_points:
            return None
        nearest = min(
            timed_points,
            key=lambda point: abs(_int32(value - point[0])))
        return nearest[1]

    for record in parsed.records:
        gnum = record.definition.global_mesg_num
        if gnum not in (MESG_LAP, MESG_SESSION):
            continue
        original_start = _read_field_uint32(data, record, FIELD_START_TIME)
        corrected_start = _read_field_uint32(buf, record, FIELD_START_TIME)
        if (original_start is None or corrected_start is None
                or record.raw_timestamp is None):
            continue
        start_seq = locate_seq(original_start, prefer_first=True)
        end_seq = locate_seq(record.raw_timestamp, prefer_first=False)
        if start_seq is None or end_seq is None:
            continue
        if not (start_seq < corr.sequence <= end_seq):
            continue
        # corrected start already sits in the buffer; end decodes unchanged
        new_elapsed_s = _uint32(record.raw_timestamp - corrected_start)
        _write_total_elapsed_ms(buf, record, new_elapsed_s * 1000)
        elapsed_fields += 1

    # ---- recompute CRC over everything up to the old CRC ----
    new_crc = crc16(buf, 0, parsed.data_end)
    buf[parsed.data_end:parsed.data_end + 2] = new_crc.to_bytes(2, "little")

    report.shifted_fields = shifted
    report.expanded_headers = expanded
    report.elapsed_fields = elapsed_fields
    return bytes(buf), report
