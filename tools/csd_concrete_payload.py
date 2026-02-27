#!/usr/bin/env python3
"""Concrete payload/spec helpers shared by backend execution paths."""

from __future__ import annotations

import json
import struct
import zipfile
from pathlib import Path
from typing import List, Tuple

WORD_BYTES = 8
CONCRETE_PAYLOAD_MAGIC = b"CSDCML01"
CONCRETE_PAYLOAD_VERSION = 1
CONCRETE_VALUE_HEADER_BYTES = 64


def pack_concrete_payload(chunks: List[bytes]) -> bytes:
    count = len(chunks)
    header = struct.pack("<8sII", CONCRETE_PAYLOAD_MAGIC, CONCRETE_PAYLOAD_VERSION, count)
    sizes = struct.pack("<" + "I" * count, *[len(c) for c in chunks]) if count else b""
    return header + sizes + b"".join(chunks)


def unpack_concrete_payload(payload: bytes) -> List[bytes]:
    if len(payload) < 16:
        raise RuntimeError("concrete payload too short")
    magic, version, count = struct.unpack_from("<8sII", payload, 0)
    if magic != CONCRETE_PAYLOAD_MAGIC:
        raise RuntimeError(f"concrete payload magic mismatch: {magic!r}")
    if int(version) != int(CONCRETE_PAYLOAD_VERSION):
        raise RuntimeError(f"concrete payload version mismatch: {version}")
    offset = 16
    sizes: Tuple[int, ...] = ()
    if count:
        sizes = struct.unpack_from("<" + "I" * count, payload, offset)
        offset += 4 * count
    chunks: List[bytes] = []
    for size in sizes:
        end = offset + int(size)
        if end > len(payload):
            raise RuntimeError("concrete payload length mismatch")
        chunks.append(payload[offset:end])
        offset = end
    return chunks


def read_concrete_specs(server_zip: Path) -> dict:
    with zipfile.ZipFile(server_zip) as zf:
        if "client.specs.json" not in zf.namelist():
            raise RuntimeError("client.specs.json missing in server.zip")
        return json.loads(zf.read("client.specs.json"))


def pick_concrete_circuit(specs: dict, func_name: str | None) -> dict:
    circuits = specs.get("circuits", [])
    if not circuits:
        raise RuntimeError("no circuits in client specs")
    if func_name:
        for circuit in circuits:
            if circuit.get("name") == func_name:
                return circuit
        raise RuntimeError(f"function not found in client specs: {func_name}")
    return circuits[0]


def concrete_entries_for_kind(circuit: dict, kind: str) -> List[dict]:
    if kind == "input":
        return list(circuit.get("inputs", []))
    if kind == "output":
        return list(circuit.get("outputs", []))
    raise RuntimeError(f"unknown concrete kind: {kind}")


def concrete_lwe_info(entry: dict) -> Tuple[int, str]:
    type_info = entry.get("typeInfo", {})
    if "lweCiphertext" not in type_info:
        raise RuntimeError("entry is not lweCiphertext")
    lwe = type_info["lweCiphertext"]
    lwe_dim = int(lwe["encryption"]["lweDimension"])
    compression = str(lwe.get("compression", "none"))
    return lwe_dim, compression


def extract_concrete_raw_lwe(
    chunk: bytes,
    lwe_dim: int,
    header_bytes: int,
    *,
    word_bytes: int = WORD_BYTES,
) -> bytes:
    raw_bytes = (int(lwe_dim) + 1) * int(word_bytes)
    end = int(header_bytes) + raw_bytes
    if end > len(chunk):
        raise RuntimeError("concrete chunk too short for raw LWE")
    return chunk[int(header_bytes) : end]
