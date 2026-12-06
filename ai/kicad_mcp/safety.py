# This program source code file is part of KiCad, a free EDA CAD application.
#
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU General Public License as published by the
# Free Software Foundation, either version 3 of the License, or (at your
# option) any later version.

"""Checkpoints and transactional edits so an agent can never leave a project corrupted.

Every mutating tool runs inside :func:`Guard.edit`, which

1. snapshots the project files into ``<project>/.kicad-mcp-backups/history/NNNN``,
2. opens an API commit, runs the edit, and ends the commit (dropping it on error),
3. saves the documents and checks that the saved files are well-formed,
4. restores the snapshot and reloads the documents if anything went wrong.
"""

from __future__ import annotations

import contextlib
import datetime as _dt
import json
import pathlib
import shutil
from typing import Iterator

from kicad_mcp.client import ApiError, TransportError
from kicad_mcp.session import STATE_DIR, KiCadSession
from kicad_mcp._proto.common.commands import editor_commands_pb2
from kicad_mcp._proto.common.types import base_types_pb2

PROJECT_SUFFIXES = ( ".kicad_pro", ".kicad_sch", ".kicad_pcb", ".kicad_prl", ".kicad_dru" )
PROJECT_FILES = ( "sym-lib-table", "fp-lib-table" )


class EditFailed( RuntimeError ):
    """An edit was rolled back; the project is unchanged."""


def check_sexpr_file( path: pathlib.Path ) -> str | None:
    """Cheap structural validation of a KiCad s-expression file.  Returns an error or None."""
    try:
        text = path.read_text( encoding="utf-8" )
    except OSError as e:
        return f"cannot read {path.name}: {e}"
    except UnicodeDecodeError:
        return f"{path.name} is not valid UTF-8"

    stripped = text.lstrip()
    expected = { ".kicad_sch": "(kicad_sch", ".kicad_pcb": "(kicad_pcb" }.get( path.suffix )

    if expected and not stripped.startswith( expected ):
        return f"{path.name} does not start with {expected}"

    depth = 0
    in_string = False
    escape = False

    for ch in text:
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1

            if depth < 0:
                return f"{path.name} has unbalanced parentheses"

    if depth != 0 or in_string:
        return f"{path.name} is truncated or has unbalanced parentheses"

    return None


class Guard:
    """Owns the checkpoint history of one project."""

    def __init__( self, session: KiCadSession, keep: int = 50 ):
        self.session = session
        self.keep = keep
        self.history = session.project.directory / STATE_DIR / "history"
        self.history.mkdir( parents=True, exist_ok=True )

    # ------------------------------------------------------------------ checkpoints

    def _project_files( self ) -> list[pathlib.Path]:
        d = self.session.project.directory
        files = [ p for p in d.iterdir() if p.is_file()
                  and ( p.suffix in PROJECT_SUFFIXES or p.name in PROJECT_FILES ) ]
        return sorted( files )

    def checkpoints( self ) -> list[dict]:
        out = []

        for d in sorted( self.history.iterdir() ):
            meta = d / "meta.json"

            if d.is_dir() and meta.exists():
                info = json.loads( meta.read_text() )
                info["id"] = d.name
                out.append( info )

        return out

    def snapshot( self, label: str ) -> str:
        existing = [ int( d.name ) for d in self.history.iterdir() if d.name.isdigit() ]
        cid = f"{( max( existing ) + 1 ) if existing else 1:04d}"
        target = self.history / cid
        target.mkdir()

        for f in self._project_files():
            shutil.copy2( f, target / f.name )

        ( target / "meta.json" ).write_text( json.dumps( {
            "label": label,
            "time": _dt.datetime.now().isoformat( timespec="seconds" ),
            "files": [ f.name for f in self._project_files() ],
        } ) )

        self._prune()
        return cid

    def _prune( self ) -> None:
        dirs = sorted( d for d in self.history.iterdir() if d.name.isdigit() )

        for d in dirs[: max( 0, len( dirs ) - self.keep )]:
            shutil.rmtree( d, ignore_errors=True )

    def restore( self, cid: str ) -> None:
        source = self.history / cid

        if not source.is_dir():
            raise ValueError( f"no checkpoint {cid}" )

        meta = json.loads( ( source / "meta.json" ).read_text() )
        directory = self.session.project.directory

        # Files created after the checkpoint (e.g. a board that did not exist yet) are removed
        for f in self._project_files():
            if f.name not in meta["files"]:
                f.unlink()

        for name in meta["files"]:
            shutil.copy2( source / name, directory / name )

        self.session.reload()

    # ------------------------------------------------------------------ validation

    def validate( self ) -> list[str]:
        errors = []

        for path in ( self.session.project.sch, self.session.project.pcb ):
            if path.exists():
                err = check_sexpr_file( path )

                if err:
                    errors.append( err )

        return errors

    # ------------------------------------------------------------------ transactions

    @contextlib.contextmanager
    def edit( self, label: str, doc: base_types_pb2.DocumentSpecifier | None = None,
              commit: bool = True ) -> Iterator[KiCadSession]:
        """Run an edit transactionally.  *doc* selects the document that gets an API commit."""
        session = self.session
        client = session.ensure()
        cid = self.snapshot( label )
        commit_id = None

        try:
            if commit and doc is not None:
                begin = editor_commands_pb2.BeginCommit()
                begin.header.document.CopyFrom( doc )
                commit_id = client.call( begin, editor_commands_pb2.BeginCommitResponse ).id

            yield session

            if commit_id is not None:
                end = editor_commands_pb2.EndCommit( action=editor_commands_pb2.CMA_COMMIT, message=label )
                end.id.CopyFrom( commit_id )
                end.header.document.CopyFrom( doc )
                client.call( end, editor_commands_pb2.EndCommitResponse )
                commit_id = None

            session.save_all()
            errors = self.validate()

            if errors:
                raise EditFailed( "saved files failed validation: " + "; ".join( errors ) )

        except BaseException as e:
            if commit_id is not None:
                try:
                    end = editor_commands_pb2.EndCommit( action=editor_commands_pb2.CMA_DROP )
                    end.id.CopyFrom( commit_id )
                    end.header.document.CopyFrom( doc )
                    client.call( end, editor_commands_pb2.EndCommitResponse )
                except ( ApiError, TransportError ):
                    pass

            try:
                self.restore( cid )
            except Exception as restore_error:  # noqa: BLE001 - report both failures
                raise EditFailed( f"{label} failed ({e}); restoring checkpoint {cid} also failed: "
                                  f"{restore_error}" ) from e

            if isinstance( e, EditFailed ):
                raise

            raise EditFailed( f"{label} failed and was rolled back: {e}" ) from e
