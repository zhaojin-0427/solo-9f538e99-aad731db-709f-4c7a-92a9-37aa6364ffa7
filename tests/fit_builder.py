"""Minimal, dependency-free FIT file writer used only to build test samples.

It supports little-endian definition/data messages, local message
re-definition, compressed timestamp headers and both 12- and 14-byte file
headers.  Produced files are verified with the Garmin SDK in the test suite.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

from app.fit_time import crc16

UINT8 = 0x02
UINT16 = 0x84
UINT32 = 0x86
STRING = 0x07
ENUM = 0x00


@dataclass
class Field:
    num: int
    base_type: int
    value: object  # int, bytes/str, or list of ints

    def encode(self, endian: str) -> bytes:
        if self.base_type == STRING:
            raw = (self.value if isinstance(self.value, bytes)
                   else str(self.value).encode("utf-8"))
            raw = raw + b"\x00"
            return raw
        if isinstance(self.value, (list, tuple)):
            size = {
                UINT8: 1, ENUM: 1, UINT16: 2, UINT32: 4,
            }[self.base_type]
            return b"".join(int(v).to_bytes(size, endian) for v in self.value)
        sizes = {
            UINT8: 1, ENUM: 1, UINT16: 2, UINT32: 4,
        }
        signed = self.base_type not in sizes
        size = sizes.get(self.base_type, 4)
        return int(self.value).to_bytes(size, endian, signed=signed)

    def declared_size(self) -> int:
        return len(self.encode("little"))


@dataclass
class DevField:
    num: int
    size: int
    dev_data_index: int
    value: bytes


@dataclass
class BuilderMessage:
    global_num: int
    fields: List[Field]
    local_num: int = 0
    compressed_offset: Optional[int] = None  # set -> compressed header
    redefine: bool = False
    dev_fields: Optional[List[DevField]] = None


class FitBuilder:
    def __init__(self, header_size: int = 14):
        self.header_size = header_size
        self.messages: List[BuilderMessage] = []
        self._defined: Dict[int, Tuple[int, List[Tuple[int, int, int]]]] = {}

    def add(self, global_num: int, fields: Sequence[Field],
            local_num: int = 0,
            compressed_offset: Optional[int] = None,
            dev_fields: Optional[List["DevField"]] = None
            ) -> BuilderMessage:
        msg = BuilderMessage(global_num, list(fields), local_num,
                             compressed_offset, dev_fields=list(
                                 dev_fields or []))
        self.messages.append(msg)
        return msg

    def add_definition_only(self, global_num: int,
                            fields: Sequence[Field],
                            local_num: int) -> None:
        msg = BuilderMessage(global_num, list(fields), local_num)
        msg.redefine = True
        self.messages.append(msg)

    def _definition_bytes(self, msg: BuilderMessage) -> bytes:
        out = bytearray()
        flags = 0x40 | (msg.local_num & 0x0F)
        if msg.dev_fields:
            flags |= 0x20
        out.append(flags)
        out.append(0)  # reserved
        out.append(0)  # architecture: little endian
        out += msg.global_num.to_bytes(2, "little")
        out.append(len(msg.fields))
        for f in msg.fields:
            out += bytes((f.num, f.declared_size(), f.base_type))
        if msg.dev_fields:
            out.append(len(msg.dev_fields))
            for df in msg.dev_fields:
                out += bytes((df.num, df.size, df.dev_data_index))
        return bytes(out)

    def _data_bytes(self, msg: BuilderMessage) -> bytes:
        body = b"".join(f.encode("little") for f in msg.fields)
        for df in msg.dev_fields or []:
            assert len(df.value) == df.size
            body += df.value
        return body

    def build(self) -> bytes:
        body = bytearray()
        # local number -> signature of the definition currently in effect;
        # a new (or changed) definition must be (re)emitted before its data.
        defined: Dict[int, tuple] = {}
        for msg in self.messages:
            signature = (msg.global_num,
                         tuple((f.num, f.declared_size(), f.base_type)
                               for f in msg.fields),
                         tuple((d.num, d.size, d.dev_data_index)
                               for d in (msg.dev_fields or [])))
            if msg.redefine or defined.get(msg.local_num) != signature:
                definition = self._definition_bytes(msg)
                body += definition
                defined[msg.local_num] = signature
                if msg.redefine:
                    continue
            payload = self._data_bytes(msg)
            if msg.compressed_offset is not None:
                # 111 local-mesg(2) time-offset(5)
                body.append(0x80
                            | ((msg.local_num & 0x03) << 5)
                            | (msg.compressed_offset & 0x1F))
            else:
                body.append(msg.local_num & 0x0F)
            body += payload

        header = bytearray(self.header_size)
        header[0] = self.header_size
        header[1] = 0x10  # protocol version
        header[2:4] = (2141).to_bytes(2, "little")  # profile version
        header[4:8] = len(body).to_bytes(4, "little")
        header[8:12] = b".FIT"
        if self.header_size == 14:
            header[12:14] = crc16(bytes(header), 0, 12).to_bytes(2, "little")
        out = bytes(header) + bytes(body)
        out += crc16(out, 0, len(out)).to_bytes(2, "little")
        return out


def f_timestamp(ts: int) -> Field:
    return Field(253, UINT32, ts)


def corrupt(data: bytearray, fn) -> bytearray:
    return fn(bytearray(data))
