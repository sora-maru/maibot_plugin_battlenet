"""Bounded protobuf wire format and Battle.net RPC framing."""

from __future__ import annotations

import asyncio
import struct
from dataclasses import dataclass

MAX_BODY = 4 * 1024 * 1024


class ProtocolError(ValueError):
    pass


def varint(value: int) -> bytes:
    if not 0 <= value < 1 << 64:
        raise ProtocolError("无效的 uint64")
    result = bytearray()
    while value > 127:
        result.append((value & 127) | 128)
        value >>= 7
    result.append(value)
    return bytes(result)


def read_varint(data: bytes, offset: int = 0) -> tuple[int, int]:
    value = 0
    for shift in range(0, 70, 7):
        if offset >= len(data):
            raise ProtocolError("截断的 varint")
        byte = data[offset]
        offset += 1
        if shift == 63 and byte > 1:
            raise ProtocolError("varint 溢出")
        value |= (byte & 127) << shift
        if byte < 128:
            return value, offset
    raise ProtocolError("varint 过长")


def uint(field: int, value: int) -> bytes:
    return varint(field << 3) + varint(value)


def blob(field: int, value: bytes) -> bytes:
    return varint((field << 3) | 2) + varint(len(value)) + value


def text(field: int, value: str) -> bytes:
    return blob(field, value.encode("utf-8"))


def fixed32(field: int, value: int) -> bytes:
    return varint((field << 3) | 5) + struct.pack("<I", value & 0xFFFFFFFF)


class Message:
    def __init__(self, data: bytes = b""):
        if len(data) > MAX_BODY:
            raise ProtocolError("消息过大")
        self.fields: dict[int, list[tuple[int, int | bytes]]] = {}
        offset = 0
        count = 0
        while offset < len(data):
            tag, offset = read_varint(data, offset)
            number, kind = tag >> 3, tag & 7
            if not 0 < number < 1 << 29:
                raise ProtocolError("无效字段号")
            if kind == 0:
                value, offset = read_varint(data, offset)
            elif kind in (1, 5):
                size = 8 if kind == 1 else 4
                if offset + size > len(data):
                    raise ProtocolError("截断的定长字段")
                value = int.from_bytes(data[offset:offset + size], "little")
                offset += size
            elif kind == 2:
                size, offset = read_varint(data, offset)
                if size > MAX_BODY or offset + size > len(data):
                    raise ProtocolError("截断或过大的字节字段")
                value = data[offset:offset + size]
                offset += size
            else:
                raise ProtocolError("不支持的 wire type")
            self.fields.setdefault(number, []).append((kind, value))
            count += 1
            if count > 100_000:
                raise ProtocolError("字段数量过多")

    def integer(self, field: int, default: int = 0) -> int:
        values = self.fields.get(field, [])
        return next((v for k, v in reversed(values) if k in (0, 1, 5)), default)

    def bytes(self, field: int, default: bytes = b"") -> bytes:
        return next((v for k, v in reversed(self.fields.get(field, [])) if k == 2), default)

    def string(self, field: int, default: str = "") -> str:
        value = self.bytes(field)
        if not value:
            return default
        try:
            return value.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ProtocolError("无效的 UTF-8") from exc

    def messages(self, field: int) -> list[Message]:
        return [Message(v) for k, v in self.fields.get(field, []) if k == 2]

    def child(self, field: int) -> Message:
        return Message(self.bytes(field))


@dataclass(frozen=True)
class Frame:
    service: int = 0
    method: int = 0
    token: int = 0
    body: bytes = b""
    status: int = 0
    service_hash: int | None = None

    def encode(self) -> bytes:
        if len(self.body) > MAX_BODY:
            raise ProtocolError("RPC body 过大")
        header = uint(1, self.service) + uint(2, self.method) + uint(3, self.token) + uint(5, len(self.body))
        if self.status:
            header += uint(6, self.status)
        if self.service_hash is not None:
            header += fixed32(11, self.service_hash)
        return struct.pack(">H", len(header)) + header + self.body

    @classmethod
    async def read(cls, reader: asyncio.StreamReader) -> Frame:
        length = struct.unpack(">H", await reader.readexactly(2))[0]
        if not 1 <= length <= 4096:
            raise ProtocolError("无效的 RPC header 长度")
        header = Message(await reader.readexactly(length))
        size = header.integer(5)
        if size > MAX_BODY:
            raise ProtocolError("RPC body 过大")
        return cls(header.integer(1), header.integer(2), header.integer(3),
                   await reader.readexactly(size), header.integer(6),
                   header.integer(11) if 11 in header.fields else None)
