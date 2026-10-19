"""Typed QueryPie results without the CLI's lossy JSON/string conversion."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import msgpack
from google.protobuf.message import DecodeError

from .grpcweb import ProtocolError
from .proto import querypie_pb2 as pb


@dataclass(frozen=True)
class ColumnInfo:
    name: str
    type_name: str


@dataclass
class QueryResult:
    columns: list[ColumnInfo] = field(default_factory=list)
    rows: list[tuple[Any, ...]] = field(default_factory=list)
    affected_rows: int = -1
    truncated: bool = False


def execution_result(frames: list[bytes], handle: str) -> QueryResult:
    result = QueryResult()
    for frame in frames:
        try:
            group = pb.ExecutionPayloadGroup.FromString(frame)
            if not group.payloads:
                wrapper = pb.KeepAliveExecutionPayloadGroup.FromString(frame)
                if not wrapper.HasField("data"):
                    continue
                group = wrapper.data
        except DecodeError as error:
            raise ProtocolError("Malformed QueryPie execution response") from error
        for payload in group.payloads:
            if payload.sql_id and payload.sql_id != handle:
                raise ProtocolError("QueryPie execution returned an unexpected SQL handle")
            if payload.HasField("executed"):
                columns = [ColumnInfo(col.name, col.type) for col in payload.executed.columns]
                if columns:
                    result.columns = columns
            if payload.HasField("complete"):
                result.affected_rows = payload.complete.affected_rows
    return result


def data_table_result(table: pb.DataTable, result: QueryResult, limit: int) -> QueryResult:
    columns = [ColumnInfo(column.name, column.type) for column in table.columns]
    if columns:
        result.columns = columns
    rows: list[tuple[Any, ...]] = []
    for block in table.rows:
        try:
            decoded = msgpack.unpackb(block, raw=False, strict_map_key=False)
        except (ValueError, TypeError, msgpack.UnpackException) as error:
            raise ProtocolError("Malformed QueryPie MessagePack result") from error
        if not isinstance(decoded, list):
            raise ProtocolError("QueryPie result block is not a row array")
        for row in decoded:
            if not isinstance(row, dict) or not isinstance(row.get("v"), list):
                raise ProtocolError("QueryPie result row has no cell array")
            cells = row["v"]
            if len(cells) != len(result.columns):
                raise ProtocolError("QueryPie result row does not match its columns")
            values = []
            for cell in cells:
                if not isinstance(cell, dict):
                    values.append(cell)
                elif "n" in cell and not isinstance(cell["n"], bool):
                    raise ProtocolError("QueryPie result cell has an invalid null flag")
                elif cell.get("n") is True:
                    values.append(None)
                elif "v" in cell:
                    values.append(cell["v"])
                else:
                    raise ProtocolError("QueryPie result cell has no value")
            rows.append(tuple(values))
    result.truncated = len(rows) > limit
    result.rows = rows[:limit]
    return result
