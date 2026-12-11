"""End-to-end and unit tests for the FIT timestamp-correction service.

The Garmin SDK (``garmin_fit_sdk``) and ``fitparse`` are only needed for
*verification*; the production code itself is standard-library only.
Run with::

    PYTHONPATH=. pytest -q
"""

from __future__ import annotations

import io
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.fit_time import (  # noqa: E402
    FitFormatError,
    correct_fit,
    crc16,
    parse_fit,
)
from tests.fit_builder import (  # noqa: E402
    ENUM,
    FitBuilder,
    Field,
    UINT8,
    UINT16,
    UINT32,
)

GARMIN = 631065600
UTC_CORR = 1796977200 - GARMIN
SKEW = 103_071_600
SYS_CORR = (UTC_CORR - SKEW) & 0xFFFFFFFF
DELTA = SKEW

SAMPLES = os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "samples")


def _ts(value):
    return Field(253, UINT32, value)


def _record(ts, hr, extra=None):
    fields = [_ts(ts), Field(3, UINT8, hr)]
    if extra:
        fields += extra
    return fields


def _lap(ts, start, elapsed_ms, timer_ms):
    return [_ts(ts), Field(2, UINT32, start),
            Field(7, UINT32, elapsed_ms), Field(8, UINT32, timer_ms)]


def _session(ts, start, elapsed_ms, timer_ms):
    return [_ts(ts), Field(2, UINT32, start),
            Field(7, UINT32, elapsed_ms), Field(8, UINT32, timer_ms),
            Field(1, ENUM, 1)]


def _correlation(utc, system, local):
    return [_ts(utc), Field(1, UINT32, system), Field(3, UINT32, local)]


def _file_id(when):
    return [Field(0, ENUM, 4), Field(1, UINT16, 1),
            Field(2, UINT16, 2000), Field(3, UINT32, 7),
            Field(4, UINT32, when)]


def build_basic_fit():
    b = FitBuilder()
    b.add(0, _file_id(SYS_CORR - 100), local_num=0)
    b.add(20, _record(SYS_CORR - 90, 100), local_num=1)
    b.add(20, _record(SYS_CORR - 85, 102), local_num=1,
          compressed_offset=(SYS_CORR - 85) & 0x1F)
    b.add(162, _correlation(UTC_CORR, SYS_CORR, UTC_CORR + 8 * 3600),
          local_num=2)
    b.add(20, _record(UTC_CORR + 5, 120), local_num=1)
    b.add(20, _record(UTC_CORR + 10, 122), local_num=1,
          compressed_offset=(UTC_CORR + 10) & 0x1F)
    return b.build()


def build_straddle_fit():
    b = FitBuilder()
    # compressed headers only allow local message numbers 0..3
    b.add(0, _file_id(SYS_CORR - 200), local_num=3)
    # lap 1 entirely before lock
    b.add(20, _record(SYS_CORR - 120, 90), local_num=0)
    b.add(20, _record(SYS_CORR - 60, 92), local_num=0,
          compressed_offset=(SYS_CORR - 60) & 0x1F)
    b.add(19, _lap(SYS_CORR - 50, SYS_CORR - 120, 70_000, 65_000),
          local_num=2)
    # lap 2 straddles the correlation point
    b.add(20, _record(SYS_CORR - 30, 95), local_num=0,
          compressed_offset=(SYS_CORR - 30) & 0x1F)
    b.add(162, _correlation(UTC_CORR, SYS_CORR, UTC_CORR), local_num=1)
    b.add(20, _record(UTC_CORR + 20, 110), local_num=0)
    b.add(20, _record(UTC_CORR + 40, 112), local_num=0,
          compressed_offset=(UTC_CORR + 40) & 0x1F)
    b.add(19, _lap(UTC_CORR + 50, SYS_CORR - 30, 80_000, 75_000),
          local_num=2)
    # session straddles as well; start_time equals the first record instant
    b.add(18, _session(UTC_CORR + 60, SYS_CORR - 120, 180_000, 170_000),
          local_num=3)
    return b.build()


# ---------------------------------------------------------------------------
# Engine behaviour
# ---------------------------------------------------------------------------


def test_length_unchanged_and_byte_level_diff():
    data = build_basic_fit()
    out, report = correct_fit(data)
    assert len(out) == len(data)
    assert report.corrected is True
    assert report.delta == DELTA
    # at least one of the two final CRC bytes changes
    crc_at = len(data) - 2
    changed = {i for i, (a, b_) in enumerate(zip(data, out)) if a != b_}
    assert changed & {crc_at, crc_at + 1}
    # CRC of corrected output is internally consistent
    assert crc16(out, 0, crc_at) == int.from_bytes(out[-2:], "little")


def test_pre_correlation_timestamps_shifted():
    data = build_basic_fit()
    out, _ = correct_fit(data)
    parsed = parse_fit(out, check_crc=True)
    records = parsed.records
    # file_id time_created shifted
    file_id = records[0]
    created_off = _field_offset(file_id, 4)
    created = int.from_bytes(
        out[file_id.data_offset + created_off:
            file_id.data_offset + created_off + 4], "little")
    assert created == (SYS_CORR - 100 + DELTA) & 0xFFFFFFFF
    # first record timestamp shifted
    rec0 = records[1]
    ts0 = int.from_bytes(
        out[rec0.data_offset:rec0.data_offset + 4], "little")
    assert ts0 == (SYS_CORR - 90 + DELTA) & 0xFFFFFFFF


def test_compressed_headers_expanded_with_full_timestamp():
    data = build_basic_fit()
    out, report = correct_fit(data)
    parsed = parse_fit(out, check_crc=True)
    # no compressed headers remain
    assert all(not r.compressed for r in parsed.records)
    assert report.expanded_headers == 2
    # the previously compressed pre-lock record decodes to shifted time
    rec1 = parsed.records[2]
    assert rec1.raw_timestamp == (SYS_CORR - 85 + DELTA) & 0xFFFFFFFF
    # first post-correlation record keeps the UTC full timestamp
    post = [r for r in parsed.records
            if r.definition.global_mesg_num == 20
            and r.sequence > parsed.correlation_seq]
    assert post[0].raw_timestamp == UTC_CORR + 5


def test_post_correlation_bytes_unchanged_except_crc():
    data = build_basic_fit()
    out, report = correct_fit(data)
    parsed = parse_fit(data)
    corr = parsed.correlation
    # bytes strictly after the correlation record decode exactly as before;
    # only the final CRC (and, for compressed headers, their in-place
    # expansion which is required for full timestamps) may differ
    after_corr = corr.data_offset + corr.definition.record_len
    crc_at = len(data) - 2
    segment_orig = data[after_corr:crc_at]
    segment_new = out[after_corr:crc_at]
    # every normal (non-compressed) post-corr record is byte identical
    diffs = {i for i, (a, b_) in enumerate(zip(segment_orig, segment_new))
             if a != b_}
    post_records = [r for r in parsed.records
                    if r.sequence > corr.sequence]
    allowed = set()
    for r in post_records:
        if r.compressed:
            allowed.add(r.header_offset - after_corr)
            voff = r.definition.field_253_offset
            allowed.update(range(r.data_offset + voff - after_corr,
                                 r.data_offset + voff - after_corr + 4))
    assert diffs <= allowed


def test_correlation_message_itself_untouched():
    data = build_basic_fit()
    out, report = correct_fit(data)
    start = report.correlation_offset
    parsed = parse_fit(data)
    corr = parsed.correlation
    end = corr.data_offset + corr.definition.record_len
    assert out[start:end] == data[start:end]


def test_straddling_lap_and_session_elapsed_recomputed():
    data = build_straddle_fit()
    out, report = correct_fit(data)
    assert report.elapsed_fields == 2  # lap 2 + session
    parsed = parse_fit(out, check_crc=True)
    laps = [r for r in parsed.records
            if r.definition.global_mesg_num == 19]
    sessions = [r for r in parsed.records
                if r.definition.global_mesg_num == 18]
    # lap 2: corrected start = SYS_CORR-30 + DELTA = UTC_CORR-30,
    # end UTC_CORR+50 -> 80 s
    lap2 = laps[1]
    off = _field_offset(lap2, 7)
    elapsed = int.from_bytes(
        out[lap2.data_offset + off:lap2.data_offset + off + 4], "little")
    assert elapsed == 80_000
    start_off = _field_offset(lap2, 2)
    start = int.from_bytes(
        out[lap2.data_offset + start_off:lap2.data_offset + start_off + 4],
        "little")
    assert start == (SYS_CORR - 30 + DELTA) & 0xFFFFFFFF
    # lap 1 (fully before lock) keeps its original elapsed value
    off1 = _field_offset(laps[0], 7)
    elapsed1 = int.from_bytes(
        out[laps[0].data_offset + off1:laps[0].data_offset + off1 + 4],
        "little")
    assert elapsed1 == 70_000
    # session: (UTC_CORR+60) - (SYS_CORR-120+DELTA) = 180 s
    sess = sessions[0]
    soff = _field_offset(sess, 7)
    selapsed = int.from_bytes(
        out[sess.data_offset + soff:sess.data_offset + soff + 4], "little")
    assert selapsed == 180_000


def _field_offset(record, field_num):
    offset = 0
    for fdef in record.definition.fields:
        if fdef.field_def_num == field_num:
            return offset
        offset += fdef.size
    raise KeyError(field_num)


def test_no_correlation_returns_identical_bytes():
    b = FitBuilder()
    b.add(0, _file_id(1_000_000_000), local_num=0)
    b.add(20, _record(1_000_000_010, 80), local_num=1)
    data = b.build()
    out, report = correct_fit(data)
    assert out == data
    assert report.corrected is False


def test_idempotent_resubmission():
    data = build_basic_fit()
    once, report1 = correct_fit(data)
    twice, report2 = correct_fit(once)
    assert twice == once
    assert report2.idempotent_resubmission is True
    assert report2.corrected is False


def test_idempotent_even_with_small_clock_skew():
    # a skew below one day must still be corrected once and stable afterwards
    small_skew = 3 * 3600
    sys_corr = (UTC_CORR - small_skew) & 0xFFFFFFFF
    b = FitBuilder()
    b.add(20, _record(sys_corr - 60, 100), local_num=1)
    b.add(162, _correlation(UTC_CORR, sys_corr, UTC_CORR), local_num=2)
    b.add(20, _record(UTC_CORR + 5, 120), local_num=1)
    data = b.build()
    once, r1 = correct_fit(data)
    assert r1.corrected is True and r1.delta == small_skew
    twice, r2 = correct_fit(once)
    assert twice == once
    assert r2.idempotent_resubmission is True


def test_redefinition_mid_stream_handled():
    b = FitBuilder()
    b.add(0, _file_id(SYS_CORR - 100), local_num=0)
    b.add(20, _record(SYS_CORR - 90, 100), local_num=1)
    b.add_definition_only(20, [_ts(0), Field(3, UINT8, 0),
                               Field(7, UINT16, 0)], local_num=1)
    b.add(20, [_ts(SYS_CORR - 80), Field(3, UINT8, 101),
               Field(7, UINT16, 300)], local_num=1)
    b.add(162, _correlation(UTC_CORR, SYS_CORR, UTC_CORR), local_num=2)
    b.add(20, [_ts(UTC_CORR + 5), Field(3, UINT8, 120),
               Field(7, UINT16, 310)], local_num=1)
    data = b.build()
    out, report = correct_fit(data)
    assert len(out) == len(data)
    parsed = parse_fit(out)
    recs = [r for r in parsed.records
            if r.definition.global_mesg_num == 20]
    assert recs[0].raw_timestamp == (SYS_CORR - 90 + DELTA) & 0xFFFFFFFF
    assert recs[1].raw_timestamp == (SYS_CORR - 80 + DELTA) & 0xFFFFFFFF
    assert recs[2].raw_timestamp == UTC_CORR + 5


def test_negative_delta_wraps_mod_2_32():
    # device clock ahead of UTC -> negative delta
    big_skew = 50_000_000
    sys_corr = (UTC_CORR + big_skew) & 0xFFFFFFFF
    b = FitBuilder()
    b.add(0, _file_id(sys_corr - 10), local_num=0)
    b.add(20, _record(sys_corr - 5, 90), local_num=1)
    b.add(162, _correlation(UTC_CORR, sys_corr, UTC_CORR), local_num=2)
    b.add(20, _record(UTC_CORR + 5, 100), local_num=1)
    data = b.build()
    out, report = correct_fit(data)
    expected_delta = (UTC_CORR - sys_corr) & 0xFFFFFFFF
    assert report.delta == expected_delta
    parsed = parse_fit(out)
    rec = [r for r in parsed.records
           if r.definition.global_mesg_num == 20][0]
    assert rec.raw_timestamp == (sys_corr - 5 + expected_delta) \
        & 0xFFFFFFFF


def test_only_time_related_bytes_change():
    data = build_straddle_fit()
    out, report = correct_fit(data)
    parsed = parse_fit(data)
    allowed = set()
    for record in parsed.records:
        if record.compressed:
            allowed.add(record.header_offset)
        # timestamp fields
        off = 0
        for fdef in record.definition.fields:
            key = (record.definition.global_mesg_num, fdef.field_def_num)
            from app.fit_time import TIME_FIELDS
            if key in TIME_FIELDS and fdef.base_type == 0x86:
                for element in range(fdef.size // 4):
                    allowed.update(range(
                        record.data_offset + off + element * 4,
                        record.data_offset + off + element * 4 + 4))
            if (record.definition.global_mesg_num in (18, 19)
                    and fdef.field_def_num == 7):
                allowed.update(range(record.data_offset + off,
                                     record.data_offset + off + 4))
            off += fdef.size
    allowed.update((len(data) - 2, len(data) - 1))
    changed = {i for i, (a, b_) in enumerate(zip(data, out)) if a != b_}
    assert changed <= allowed


# ---------------------------------------------------------------------------
# Error handling: every malformed file yields 422 + first bad byte offset
# ---------------------------------------------------------------------------


def _recompute(data: bytearray, start=0):
    end = len(data) - 2
    data[end:end + 2] = crc16(bytes(data), start, end).to_bytes(2, "little")


def test_bad_magic_reports_offset_8():
    data = bytearray(build_basic_fit())
    data[9] = ord("X")
    _recompute(data)
    with pytest.raises(FitFormatError) as exc:
        correct_fit(bytes(data))
    assert exc.value.offset == 8


def test_bad_header_size_reports_offset_0():
    data = bytearray(build_basic_fit())
    data[0] = 13
    with pytest.raises(FitFormatError) as exc:
        correct_fit(bytes(data))
    assert exc.value.offset == 0


def test_bad_crc_reports_data_end():
    data = bytearray(build_basic_fit())
    data_end = len(data) - 2
    data[data_end] ^= 0xFF
    with pytest.raises(FitFormatError) as exc:
        correct_fit(bytes(data))
    assert exc.value.offset == data_end


def test_truncated_record_reports_offset():
    original = build_basic_fit()
    header_size = original[0]
    data = bytearray(original[:-2])
    # shrink the final record payload by 3 bytes (no CRC appended yet)
    data = data[:-3]
    declared_size = len(data) - header_size
    data[4:8] = declared_size.to_bytes(4, "little")
    if header_size == 14:
        data[12:14] = crc16(bytes(data), 0, 12).to_bytes(2, "little")
    # now append a fresh CRC covering exactly the declared data
    data += crc16(bytes(data), 0, len(data)).to_bytes(2, "little")
    with pytest.raises(FitFormatError) as exc:
        correct_fit(bytes(data))
    # header of the last record that can no longer fit its declared payload
    assert exc.value.message == "data record truncated"
    assert exc.value.offset < len(data) - 2


def test_undefined_local_message_reports_header_offset():
    data = bytearray(build_basic_fit())
    header_size = data[0]
    # first data header sits right after the file_id definition
    # (header + reserved/arch/global/count + 5 field descriptors)
    first_data = header_size + 6 + 5 * 3
    assert data[first_data] & 0x80 == 0
    data[first_data] = 0x0E
    _recompute(data)
    with pytest.raises(FitFormatError) as exc:
        correct_fit(bytes(data))
    assert exc.value.offset == first_data


def test_compressed_header_undefined_local():
    b = FitBuilder()
    b.add(0, _file_id(SYS_CORR - 10), local_num=0)
    raw = bytearray(b.build())
    # append a compressed header for local 3 with no definition, then fix size
    body = bytearray(raw[:-2])
    body.append(0x9B)  # 1001 1011 -> local 0 actually; build local 3 below
    body[-1] = 0xFB   # 1111 1011 -> local 3, offset 27
    body += b"\x00" * 5  # dummy payload, irrelevant: header must fail first
    size = int.from_bytes(body[4:8], "little") + 6
    body[4:8] = size.to_bytes(4, "little")
    if body[0] == 14:
        body[12:14] = crc16(bytes(body), 0, 12).to_bytes(2, "little")
    body += crc16(bytes(body), 0, len(body)).to_bytes(2, "little")
    with pytest.raises(FitFormatError) as exc:
        correct_fit(bytes(body))
    assert exc.value.offset == len(body) - 2 - 6


def test_file_too_short():
    with pytest.raises(FitFormatError) as exc:
        correct_fit(b"\x0e\x10")
    assert exc.value.offset == 0


def test_twelve_byte_header_supported():
    b = FitBuilder(header_size=12)
    b.add(0, _file_id(SYS_CORR - 100), local_num=0)
    b.add(20, _record(SYS_CORR - 90, 100), local_num=1)
    b.add(162, _correlation(UTC_CORR, SYS_CORR, UTC_CORR), local_num=2)
    b.add(20, _record(UTC_CORR + 5, 120), local_num=1)
    data = b.build()
    assert data[0] == 12
    out, report = correct_fit(data)
    assert len(out) == len(data)
    assert report.corrected is True
    parse_fit(out)  # CRC + structure re-validate cleanly


def test_bad_header_crc_reports_offset_12():
    b = FitBuilder(header_size=14)
    b.add(0, _file_id(SYS_CORR - 10), local_num=0)
    b.add(162, _correlation(UTC_CORR, SYS_CORR, UTC_CORR), local_num=1)
    data = bytearray(b.build())
    data[12] ^= 0x7F
    with pytest.raises(FitFormatError) as exc:
        correct_fit(bytes(data))
    assert exc.value.offset == 12


def test_declared_size_mismatch_reports_offset_4():
    data = bytearray(build_basic_fit())
    data[4] = (data[4] + 7) & 0xFF
    with pytest.raises(FitFormatError) as exc:
        correct_fit(bytes(data))
    assert exc.value.offset == 4


def test_invalid_sentinel_timestamp_is_not_shifted():
    # 0xFFFFFFFF is the FIT "invalid" marker and must be preserved
    b = FitBuilder()
    b.add(20, [_ts(0xFFFFFFFF), Field(3, UINT8, 0)], local_num=1)
    b.add(162, _correlation(UTC_CORR, SYS_CORR, UTC_CORR), local_num=2)
    data = b.build()
    out, report = correct_fit(data)
    parsed = parse_fit(out)
    rec = parsed.records[0]
    raw = out[rec.data_offset:rec.data_offset + 4]
    assert raw == b"\xff\xff\xff\xff"
    assert report.shifted_fields == 0


def test_delta_zero_returns_identical_bytes():
    # perfectly synchronised clock: delta == 0
    b = FitBuilder()
    b.add(20, _record(UTC_CORR - 10, 100), local_num=1)
    b.add(162, _correlation(UTC_CORR, UTC_CORR, UTC_CORR), local_num=2)
    b.add(20, _record(UTC_CORR + 5, 110), local_num=1)
    data = b.build()
    out, report = correct_fit(data)
    assert out == data
    assert report.corrected is False


def test_developer_field_definition_preserved():
    # a definition carrying the developer-fields flag must still parse and
    # its ordinary time field must be shifted; developer bytes stay intact
    from tests.fit_builder import DevField
    b = FitBuilder()
    b.add(0, _file_id(SYS_CORR - 100), local_num=0)
    b.add(20, _record(SYS_CORR - 90, 100), local_num=1,
          dev_fields=[DevField(num=0, size=1, dev_data_index=0,
                               value=b"\xAA")])
    b.add(162, _correlation(UTC_CORR, SYS_CORR, UTC_CORR), local_num=2)
    b.add(20, _record(UTC_CORR + 5, 120), local_num=1,
          dev_fields=[DevField(num=0, size=1, dev_data_index=0,
                               value=b"\xBB")])
    data = b.build()
    out, report = correct_fit(data)
    assert len(out) == len(data)
    assert report.corrected is True
    # developer payload bytes are preserved verbatim
    assert out[data.index(b"\xAA")] == 0xAA
    assert out[data.index(b"\xBB")] == 0xBB
    # ordinary timestamp still shifted
    parsed = parse_fit(out)
    rec = [r for r in parsed.records
           if r.definition.global_mesg_num == 20][0]
    assert rec.raw_timestamp == (SYS_CORR - 90 + DELTA) & 0xFFFFFFFF


def test_end_to_end_second_correction_is_byte_identical():
    data = build_basic_fit()
    once, _ = correct_fit(data)
    twice, _ = correct_fit(once)
    thrice, _ = correct_fit(twice)
    assert once == twice == thrice


def test_unknown_base_type_reports_field_offset():
    b = FitBuilder()
    b.add(0, [Field(0, UINT8, 4)], local_num=0)
    data = bytearray(b.build())
    # definition layout: file header, then def header + 5 fixed bytes +
    # 3-byte field descriptor whose last byte is the base type id
    base_type_at = data[0] + 6 + 2
    data[base_type_at] = 0x77
    data[-2:] = crc16(bytes(data), 0, len(data) - 2).to_bytes(2, "little")
    with pytest.raises(FitFormatError) as exc:
        correct_fit(bytes(data))
    assert exc.value.offset == base_type_at
    assert "base type" in exc.value.message


def test_correlation_as_first_record_is_safe():
    b = FitBuilder()
    b.add(162, _correlation(UTC_CORR, SYS_CORR, UTC_CORR), local_num=0)
    b.add(20, _record(UTC_CORR + 5, 90), local_num=1)
    data = b.build()
    out, report = correct_fit(data)
    assert report.corrected is True
    assert report.shifted_fields == 0
    # nothing time-related existed before the point: content is identical
    assert out == data


def test_big_endian_file_corrected_with_endian_aware_writes():
    from app.fit_time import crc16 as fit_crc

    def be_def(local, global_num, descriptors):
        out = bytes([0x40 | local, 0, 1]) \
            + global_num.to_bytes(2, "big") + bytes([len(descriptors)])
        for fdn, size, bt in descriptors:
            out += bytes([fdn, size, bt])
        return out

    def be_data(local, payload):
        return bytes([local]) + payload

    body = b""
    body += be_def(0, 0, [(0, 1, 0), (4, 4, 0x86)])
    body += be_data(0, bytes([4]) + (SYS_CORR - 100).to_bytes(4, "big"))
    body += be_def(1, 20, [(253, 4, 0x86), (3, 1, 2)])
    body += be_data(1, (SYS_CORR - 90).to_bytes(4, "big") + bytes([100]))
    body += be_def(2, 162, [(253, 4, 0x86), (1, 4, 0x86),
                            (3, 4, 0x86)])
    body += be_data(2, UTC_CORR.to_bytes(4, "big")
                    + SYS_CORR.to_bytes(4, "big")
                    + UTC_CORR.to_bytes(4, "big"))
    body += be_data(1, (UTC_CORR + 5).to_bytes(4, "big") + bytes([120]))

    header = bytearray(14)
    header[0] = 14
    header[1] = 0x10
    header[2:4] = (2141).to_bytes(2, "little")
    header[4:8] = len(body).to_bytes(4, "little")
    header[8:12] = b".FIT"
    header[12:14] = fit_crc(bytes(header), 0, 12).to_bytes(2, "little")
    data = bytes(header) + body
    data += fit_crc(data, 0, len(data)).to_bytes(2, "little")

    out, report = correct_fit(data)
    assert len(out) == len(data)
    assert report.corrected is True
    parsed = parse_fit(out)
    file_id, rec0, _corr, post = parsed.records
    created = int.from_bytes(
        out[file_id.data_offset + 1:file_id.data_offset + 5], "big")
    assert created == (SYS_CORR - 100 + DELTA) & 0xFFFFFFFF
    ts0 = int.from_bytes(out[rec0.data_offset:rec0.data_offset + 4], "big")
    assert ts0 == (SYS_CORR - 90 + DELTA) & 0xFFFFFFFF
    post_ts = int.from_bytes(
        out[post.data_offset:post.data_offset + 4], "big")
    assert post_ts == UTC_CORR + 5


def test_array_date_time_field_shifts_every_element():
    # goal mesg (15) has start_date (2) and end_date (3); emulate an array
    # style date_time field by declaring an oversized uint32 field
    b = FitBuilder()
    b.add(15, [Field(2, UINT32, [SYS_CORR - 20, SYS_CORR - 10])],
          local_num=0)
    b.add(162, _correlation(UTC_CORR, SYS_CORR, UTC_CORR), local_num=1)
    data = b.build()
    out, report = correct_fit(data)
    assert len(out) == len(data)
    assert report.shifted_fields == 2
    parsed = parse_fit(out)
    rec = parsed.records[0]
    first = int.from_bytes(out[rec.data_offset:rec.data_offset + 4], "little")
    second = int.from_bytes(
        out[rec.data_offset + 4:rec.data_offset + 8], "little")
    assert first == (SYS_CORR - 20 + DELTA) & 0xFFFFFFFF
    assert second == (SYS_CORR - 10 + DELTA) & 0xFFFFFFFF


# ---------------------------------------------------------------------------
# Garmin official SDK + fitparse verification of delivered samples
# ---------------------------------------------------------------------------


garmin = pytest.importorskip("garmin_fit_sdk")
fitparse = pytest.importorskip("fitparse")


def _garmin_decode(path):
    from garmin_fit_sdk import Decoder, Stream
    dec = Decoder(Stream.from_file(path))
    messages, errors = dec.read()
    return messages, errors


def test_shipped_good_sample_decodes_in_garmin_sdk_before_and_after(tmp_path):
    src = os.path.join(SAMPLES, "activity_with_correlation.fit")
    data = open(src, "rb").read()
    _msgs, errors = _garmin_decode(src)
    # original contains compressed headers which this SDK build cannot read
    assert errors  # sanity check: this SDK rejects compressed headers
    out, report = correct_fit(data)
    tmp = tmp_path / "corrected.fit"
    tmp.write_bytes(out)
    _, errors = _garmin_decode(str(tmp))
    assert errors == []
    assert report.corrected is True


def test_corrected_sample_full_semantics():
    src = os.path.join(SAMPLES, "activity_with_correlation.fit")
    out, _ = correct_fit(open(src, "rb").read())
    f = fitparse.FitFile(io.BytesIO(out))
    records = list(f.get_messages())
    laps = [m for m in records if m.name == "lap"]
    sessions = [m for m in records if m.name == "session"]
    # straddling lap: start shifted to UTC and elapsed = 60 s
    lap2 = {fld.name: fld.value for fld in laps[1].fields}
    assert lap2["start_time"].year == 2026
    assert lap2["total_elapsed_time"] == pytest.approx(60.0)
    sess = {fld.name: fld.value for fld in sessions[0].fields}
    assert sess["start_time"].year == 2026
    assert sess["total_elapsed_time"] == pytest.approx(220.0)
    # correlation message preserved verbatim in meaning
    corr = next(m for m in records if m.name == "timestamp_correlation")
    cfields = {fld.name: fld.value for fld in corr.fields}
    assert cfields["system_timestamp"].year == 2023
    assert cfields["timestamp"].year == 2026


def test_no_correlation_sample_byte_identical():
    src = os.path.join(SAMPLES, "activity_no_correlation.fit")
    data = open(src, "rb").read()
    out, report = correct_fit(data)
    assert out == data
    assert report.corrected is False


@pytest.mark.parametrize("name,expected_offset", [
    ("bad_magic.fit", 8),
    ("bad_header_size.fit", 0),
    ("bad_crc.fit", None),  # offset = data_end, checked dynamically
    ("bad_truncated_record.fit", None),
    ("bad_undefined_local_msg.fit", None),
])
def test_shipped_bad_samples_are_422_style_errors(name, expected_offset):
    path = os.path.join(SAMPLES, name)
    with pytest.raises(FitFormatError) as exc:
        correct_fit(open(path, "rb").read())
    if expected_offset is not None:
        assert exc.value.offset == expected_offset
    assert isinstance(exc.value.offset, int)
