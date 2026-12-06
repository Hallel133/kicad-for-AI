# This program source code file is part of KiCad, a free EDA CAD application.
#
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU General Public License as published by the
# Free Software Foundation, either version 3 of the License, or (at your
# option) any later version.

"""Lifecycle of one headless ``kicad-cli api-server`` process bound to one project."""

from __future__ import annotations

import atexit
import os
import pathlib
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field

from kicad_mcp import kicadenv
from kicad_mcp.client import KiCadClient, TransportError
from kicad_mcp._proto.common import envelope_pb2
from kicad_mcp._proto.common.commands import editor_commands_pb2, project_commands_pb2
from kicad_mcp._proto.common.types import base_types_pb2

DOC_SCH = base_types_pb2.DOCTYPE_SCHEMATIC
DOC_PCB = base_types_pb2.DOCTYPE_PCB
DOC_PROJECT = base_types_pb2.DOCTYPE_PROJECT



# Per-project state: checkpoints, logs, renders and routing scratch. KiCad skips folders named
# "*-backups" when it copies a project (downgrade export), so the checkpoints never reach a copy.
STATE_DIR = ".kicad-mcp-backups"

def find_kicad_cli() -> str:
    """Locate the kicad-cli binary of the AI-enabled KiCad build."""
    env = os.environ.get( "KICAD_CLI" )

    if env:
        return env

    candidates = [
        "/opt/kicad-ai/bin/kicad-cli",
        "/Applications/KiCad-AI/KiCad.app/Contents/MacOS/kicad-cli",
        "/Applications/KiCad/KiCad.app/Contents/MacOS/kicad-cli",
    ]

    for c in candidates:
        if os.path.exists( c ):
            return c

    found = shutil.which( "kicad-cli" )

    if found:
        return found

    raise FileNotFoundError( "kicad-cli not found; set KICAD_CLI to the AI-enabled KiCad build" )


@dataclass
class ProjectFiles:
    """Paths that make up a KiCad project."""

    directory: pathlib.Path
    name: str

    @property
    def pro( self ) -> pathlib.Path:
        return self.directory / f"{self.name}.kicad_pro"

    @property
    def sch( self ) -> pathlib.Path:
        return self.directory / f"{self.name}.kicad_sch"

    @property
    def pcb( self ) -> pathlib.Path:
        return self.directory / f"{self.name}.kicad_pcb"

    @classmethod
    def from_path( cls, path: str | os.PathLike ) -> "ProjectFiles":
        p = pathlib.Path( path ).expanduser().resolve()

        if p.is_dir():
            pros = sorted( p.glob( "*.kicad_pro" ) )

            if len( pros ) != 1:
                raise ValueError( f"{p} must contain exactly one .kicad_pro (found {len( pros )})" )

            p = pros[0]

        return cls( p.parent, p.stem )


@dataclass
class KiCadSession:
    """A running api-server with the project's schematic and board open."""

    project: ProjectFiles
    cli: str = field( default_factory=find_kicad_cli )
    startup_timeout_s: float = 60.0

    proc: subprocess.Popen | None = None
    client: KiCadClient | None = None
    sch_doc: base_types_pb2.DocumentSpecifier | None = None
    pcb_doc: base_types_pb2.DocumentSpecifier | None = None
    log_path: pathlib.Path | None = None
    lock: threading.RLock = field( default_factory=threading.RLock )

    def __post_init__( self ):
        self._socket = pathlib.Path( tempfile.gettempdir() ) / f"kicad-mcp-{uuid.uuid4().hex[:12]}.sock"
        atexit.register( self.stop )

    # ------------------------------------------------------------------ process control

    def start( self ) -> None:
        with self.lock:
            if self.alive():
                return

            self.stop()
            state = self.project.directory / STATE_DIR
            state.mkdir( parents=True, exist_ok=True )
            self.log_path = state / "api-server.log"
            log = open( self.log_path, "ab" )

            # Private configuration with library tables; never talks to a display
            env = kicadenv.prepare( self.cli )

            self.proc = subprocess.Popen(
                    [ self.cli, "api-server", "--socket", str( self._socket ) ],
                    stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, env=env,
                    cwd=str( self.project.directory ), start_new_session=True )

            self.client = KiCadClient( f"ipc://{self._socket}" )
            deadline = time.monotonic() + self.startup_timeout_s

            while True:
                if self.proc.poll() is not None:
                    raise TransportError( f"kicad-cli api-server exited with {self.proc.returncode}; "
                                          f"see {self.log_path}" )

                if self._socket.exists():
                    try:
                        if self.client.ping() == envelope_pb2.AS_OK:
                            break
                    except TransportError:
                        pass

                if time.monotonic() > deadline:
                    self.stop()
                    raise TransportError( "kicad-cli api-server did not become ready" )

                time.sleep( 0.2 )

            self._open_documents()

    def alive( self ) -> bool:
        return self.proc is not None and self.proc.poll() is None and self.client is not None

    def stop( self ) -> None:
        with self.lock:
            if self.client is not None:
                self.client.close()
                self.client = None

            if self.proc is not None and self.proc.poll() is None:
                self.proc.terminate()

                try:
                    self.proc.wait( timeout=5 )
                except subprocess.TimeoutExpired:
                    self.proc.kill()

            self.proc = None
            self.sch_doc = None
            self.pcb_doc = None

            if self._socket.exists():
                self._socket.unlink( missing_ok=True )

    def restart( self ) -> None:
        self.stop()
        self.start()

    def ensure( self ) -> KiCadClient:
        """Return a connected client, restarting the server if it died."""
        with self.lock:
            if not self.alive():
                self.start()

            assert self.client is not None
            return self.client

    # ------------------------------------------------------------------ documents

    def _open_documents( self ) -> None:
        assert self.client is not None
        proj = self.project

        req = project_commands_pb2.OpenDocument( type=DOC_PROJECT, path=str( proj.pro ) )
        self.client.call( req, project_commands_pb2.OpenDocumentResponse )

        self.sch_doc = self._open_or_create( DOC_SCH, proj.sch )
        self.pcb_doc = self._open_or_create( DOC_PCB, proj.pcb )

    def _open_or_create( self, doctype, path: pathlib.Path ):
        assert self.client is not None

        if path.exists():
            req = project_commands_pb2.OpenDocument( type=doctype, path=str( path ) )
        else:
            req = project_commands_pb2.CreateDocument( type=doctype, path=str( path ) )

        resp = self.client.call( req, project_commands_pb2.OpenDocumentResponse )

        if not path.exists():
            self.client.call( project_commands_pb2.SaveDocument( document=resp.document ) )

        return resp.document

    def reload( self ) -> None:
        """Re-read the documents from disk (after restoring a checkpoint)."""
        with self.lock:
            client = self.ensure()
            client.call( project_commands_pb2.CloseAllDocuments( force=True ) )
            self._open_documents()

    def save_all( self ) -> None:
        client = self.ensure()

        for doc in ( self.sch_doc, self.pcb_doc ):
            if doc is not None:
                client.call( project_commands_pb2.SaveDocument( document=doc ) )

    def is_modified( self, doc ) -> bool:
        client = self.ensure()
        resp = client.call( editor_commands_pb2.GetDocumentModifiedState( document=doc ),
                            editor_commands_pb2.GetDocumentModifiedStateResponse )
        return resp.state == editor_commands_pb2.DMS_MODIFIED
