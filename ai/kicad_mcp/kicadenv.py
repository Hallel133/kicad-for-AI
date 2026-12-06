# This program source code file is part of KiCad, a free EDA CAD application.
#
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU General Public License as published by the
# Free Software Foundation, either version 3 of the License, or (at your
# option) any later version.

"""Environment for the kicad-cli processes this server starts.

kicad-cli loads the global symbol and footprint library tables from its configuration directory but never
creates them.  The server therefore gives KiCad a private configuration home (so the user's own KiCad
settings are never touched) holding generated library tables for the installed libraries.
"""

from __future__ import annotations

import functools
import os
import pathlib
import re
import subprocess

from kicad_mcp import libindex

# Configuration directory names KiCad may use; the detected version is added in front
FALLBACK_VERSIONS = ( "9.0", "10.0", "10.99", "11.0" )


def _escape( text: str ) -> str:
    return text.replace( "\\", "\\\\" ).replace( '"', '\\"' )


def _table( kind: str, rows: list[tuple[str, pathlib.Path]] ) -> str:
    lines = [ f"({kind}", "\t(version 7)" ]

    for name, path in rows:
        lines.append( f'\t(lib (name "{_escape( name )}") (type "KiCad") (uri "{_escape( str( path ) )}") '
                      f'(options "") (descr ""))' )

    lines.append( ")" )
    return "\n".join( lines ) + "\n"


def symbol_rows( directory: pathlib.Path | None ) -> list[tuple[str, pathlib.Path]]:
    if directory is None:
        return []

    libs = sorted( directory.glob( "*.kicad_symdir" ) ) + sorted( directory.glob( "*.kicad_sym" ) )
    seen = set()
    rows = []

    # A directory library and a legacy single-file library can share a name; prefer the directory
    for lib in libs:
        if lib.stem not in seen:
            seen.add( lib.stem )
            rows.append( ( lib.stem, lib ) )

    return sorted( rows )


def footprint_rows( directory: pathlib.Path | None ) -> list[tuple[str, pathlib.Path]]:
    if directory is None:
        return []

    return [ ( lib.stem, lib ) for lib in sorted( directory.glob( "*.pretty" ) ) ]


@functools.lru_cache( maxsize=8 )
def kicad_version( cli: str ) -> str | None:
    """major.minor of a kicad-cli binary, e.g. '10.99'."""
    try:
        out = subprocess.run( [ cli, "version" ], capture_output=True, text=True, timeout=60,
                              env=dict( os.environ, QT_QPA_PLATFORM="offscreen" ) )
    except ( OSError, subprocess.TimeoutExpired ):
        return None

    m = re.search( r"(\d+)\.(\d+)", out.stdout + out.stderr )
    return f"{m.group( 1 )}.{m.group( 2 )}" if m else None


def config_home() -> pathlib.Path:
    base = pathlib.Path( os.environ.get( "KICAD_MCP_CACHE", pathlib.Path.home() / ".cache" / "kicad-mcp" ) )
    return base / "kicad-config"


def prepare( cli: str ) -> dict[str, str]:
    """Write the private configuration and return the environment for a kicad-cli process."""
    env = dict( os.environ )
    env.setdefault( "QT_QPA_PLATFORM", "offscreen" )

    # Respect a configuration home chosen by the user
    if "KICAD_CONFIG_HOME" in os.environ:
        return env

    home = config_home()
    sym_dir = libindex.symbol_dir()
    fp_dir = libindex.footprint_dir()
    sym_table = _table( "sym_lib_table", symbol_rows( sym_dir ) )
    fp_table = _table( "fp_lib_table", footprint_rows( fp_dir ) )
    version = kicad_version( cli )
    versions = ( ( version, ) if version else () ) + FALLBACK_VERSIONS

    for ver in dict.fromkeys( versions ):
        target = home / ver
        target.mkdir( parents=True, exist_ok=True )

        for name, text in ( ( "sym-lib-table", sym_table ), ( "fp-lib-table", fp_table ) ):
            path = target / name

            if not path.exists() or path.read_text() != text:
                path.write_text( text )

    env["KICAD_CONFIG_HOME"] = str( home )

    # Library tables inside projects and 3D model paths use the versioned variables
    for major in ( "9", "10", "11" ):
        if sym_dir:
            env.setdefault( f"KICAD{major}_SYMBOL_DIR", str( sym_dir ) )

        if fp_dir:
            env.setdefault( f"KICAD{major}_FOOTPRINT_DIR", str( fp_dir ) )

        models = os.environ.get( "KICAD10_3DMODEL_DIR" ) or ( str( fp_dir.parent / "3dmodels" ) if fp_dir else None )

        if models:
            env.setdefault( f"KICAD{major}_3DMODEL_DIR", models )

    return env
