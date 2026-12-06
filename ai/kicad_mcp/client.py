# This program source code file is part of KiCad, a free EDA CAD application.
#
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU General Public License as published by the
# Free Software Foundation, either version 3 of the License, or (at your
# option) any later version.

"""Low-level client for the KiCad IPC API (protobuf envelopes over an NNG REQ socket)."""

from __future__ import annotations

import os
import threading
import time
from typing import TypeVar

import pynng
from google.protobuf.message import Message

from kicad_mcp._proto.common import envelope_pb2
from kicad_mcp._proto.common import tasks_pb2
from kicad_mcp._proto.common.commands import base_commands_pb2

T = TypeVar( "T", bound=Message )

STATUS_NAMES = { v: k for k, v in envelope_pb2.ApiStatusCode.items() }


class ApiError( RuntimeError ):
    """An API call returned a non-OK status."""

    def __init__( self, status: int, message: str, request: str ):
        self.status = status
        self.status_name = STATUS_NAMES.get( status, str( status ) )
        super().__init__( f"{request}: {self.status_name}: {message}" )


class TransportError( RuntimeError ):
    """The server could not be reached (crashed, timed out, or never started)."""


class KiCadClient:
    """Synchronous request/reply client.  Thread-safe: calls are serialised."""

    def __init__( self, socket_url: str, timeout_ms: int = 120_000, client_name: str | None = None ):
        self.socket_url = socket_url
        self.timeout_ms = timeout_ms
        self.client_name = client_name or f"kicad-mcp-{os.getpid()}"
        self._token = ""
        self._lock = threading.Lock()
        self._sock: pynng.Req0 | None = None

    def connect( self ) -> None:
        self.close()
        self._sock = pynng.Req0( recv_timeout=self.timeout_ms, send_timeout=self.timeout_ms )
        self._sock.dial( self.socket_url, block=True )

    def close( self ) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            finally:
                self._sock = None

    def raw_call( self, request: Message, timeout_ms: int | None = None ) -> envelope_pb2.ApiResponse:
        envelope = envelope_pb2.ApiRequest()
        envelope.header.client_name = self.client_name
        envelope.header.kicad_token = self._token
        envelope.message.Pack( request )

        with self._lock:
            if self._sock is None:
                self.connect()

            assert self._sock is not None

            if timeout_ms is not None:
                self._sock.recv_timeout = timeout_ms

            try:
                self._sock.send( envelope.SerializeToString() )
                data = self._sock.recv()
            except pynng.exceptions.NNGException as e:
                # A REQ socket is unusable after a failed exchange; reconnect next time.
                self.close()
                raise TransportError( f"{type( request ).__name__}: {e}" ) from e
            finally:
                if timeout_ms is not None and self._sock is not None:
                    self._sock.recv_timeout = self.timeout_ms

        response = envelope_pb2.ApiResponse()
        response.ParseFromString( data )

        if response.header.kicad_token:
            self._token = response.header.kicad_token

        return response

    def call( self, request: Message, response_type: type[T] | None = None,
              timeout_ms: int | None = None ) -> T | None:
        """Send *request* and unpack the reply as *response_type* (if given)."""
        response = self.raw_call( request, timeout_ms )

        if response.status.status != envelope_pb2.AS_OK:
            raise ApiError( response.status.status, response.status.error_message,
                            type( request ).__name__ )

        if response_type is None:
            return None

        out = response_type()

        if not response.message.Unpack( out ):
            raise ApiError( envelope_pb2.AS_INTERNAL_ERROR,
                            f"could not unpack {response.message.TypeName()} as "
                            f"{response_type.DESCRIPTOR.full_name}", type( request ).__name__ )

        return out

    def ping( self ) -> int:
        return self.raw_call( base_commands_pb2.Ping(), timeout_ms=2000 ).status.status

    def wait_task( self, token, poll_s: float = 0.25, timeout_s: float = 900 ) -> tasks_pb2.TaskStatusResponse:
        """Poll an async task until it finishes and return the final status."""
        deadline = time.monotonic() + timeout_s
        req = tasks_pb2.GetTaskStatus()
        req.token.CopyFrom( token )

        while True:
            status = self.call( req, tasks_pb2.TaskStatusResponse )

            if status.state in ( tasks_pb2.TS_COMPLETED, tasks_pb2.TS_FAILED, tasks_pb2.TS_CANCELLED ):
                return status

            if time.monotonic() > deadline:
                raise TransportError( "task timed out" )

            time.sleep( poll_s )
