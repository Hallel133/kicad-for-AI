# This program source code file is part of KiCad, a free EDA CAD application.
#
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU General Public License as published by the
# Free Software Foundation, either version 3 of the License, or (at your
# option) any later version.

"""Wrappers around kicad-cli (exports, renders, downgrade) and the Freerouting autorouter."""

from __future__ import annotations

import os
import pathlib
import shutil
import subprocess
from dataclasses import dataclass

from kicad_mcp import kicadenv


@dataclass
class RunResult:
    ok: bool
    returncode: int
    output: str


def run( args: list[str], cwd: pathlib.Path | None = None, timeout: float = 600,
         env: dict[str, str] | None = None ) -> RunResult:
    env = dict( env if env is not None else os.environ )
    env.setdefault( "QT_QPA_PLATFORM", "offscreen" )

    try:
        proc = subprocess.run( args, cwd=str( cwd ) if cwd else None, capture_output=True, text=True,
                               timeout=timeout, env=env )
    except subprocess.TimeoutExpired as e:
        return RunResult( False, -1, f"timed out after {timeout}s: {e}" )

    out = ( proc.stdout or "" ) + ( proc.stderr or "" )
    return RunResult( proc.returncode == 0, proc.returncode, out.strip() )


class KiCadCli:
    def __init__( self, cli: str ):
        self.cli = cli

    def __call__( self, *args: str, cwd: pathlib.Path | None = None, timeout: float = 600 ) -> RunResult:
        return run( [ self.cli, *args ], cwd=cwd, timeout=timeout, env=kicadenv.prepare( self.cli ) )

    # ------------------------------------------------------------------ renders

    def sch_png( self, sch: pathlib.Path, out_dir: pathlib.Path, dpi: int = 300 ) -> list[pathlib.Path]:
        out_dir.mkdir( parents=True, exist_ok=True )

        for old in out_dir.glob( "*.png" ):
            old.unlink()

        r = self( "sch", "export", "png", "--output", str( out_dir ), "--dpi", str( dpi ), str( sch ) )

        if not r.ok:
            raise RuntimeError( f"schematic render failed: {r.output}" )

        return sorted( out_dir.glob( "*.png" ) )

    def pcb_png( self, pcb: pathlib.Path, out: pathlib.Path, layers: list[str], side: str = "top" ) -> pathlib.Path:
        out.parent.mkdir( parents=True, exist_ok=True )
        args = [ "pcb", "export", "png", "--output", str( out ), "--layers", ",".join( layers ) ]

        if side == "bottom":
            args.append( "--mirror" )

        r = self( *args, str( pcb ) )

        if not r.ok:
            raise RuntimeError( f"board render failed: {r.output}" )

        return out

    def pcb_render_3d( self, pcb: pathlib.Path, out: pathlib.Path, side: str = "top",
                       size: tuple[int, int] = ( 1600, 1200 ) ) -> pathlib.Path:
        out.parent.mkdir( parents=True, exist_ok=True )
        r = self( "pcb", "render", "--output", str( out ), "--side", side, "--quality", "basic",
                  "--width", str( size[0] ), "--height", str( size[1] ), str( pcb ), timeout=300 )

        if not r.ok:
            raise RuntimeError( f"3D render failed: {r.output}" )

        return out

    # ------------------------------------------------------------------ fabrication

    def gerbers( self, pcb: pathlib.Path, out_dir: pathlib.Path, layers: list[str] ) -> RunResult:
        out_dir.mkdir( parents=True, exist_ok=True )
        return self( "pcb", "export", "gerbers", "--output", str( out_dir ), "--layers", ",".join( layers ),
                     "--subtract-soldermask", "--use-drill-file-origin", str( pcb ) )

    def drill( self, pcb: pathlib.Path, out_dir: pathlib.Path ) -> RunResult:
        out_dir.mkdir( parents=True, exist_ok=True )
        return self( "pcb", "export", "drill", "--output", str( out_dir ) + os.sep, "--format", "excellon",
                     "--excellon-separate-th", "--generate-map", "--map-format", "gerberx2",
                     "--drill-origin", "plot", str( pcb ) )

    def positions( self, pcb: pathlib.Path, out: pathlib.Path ) -> RunResult:
        return self( "pcb", "export", "pos", "--output", str( out ), "--format", "csv", "--units", "mm",
                     "--side", "both", "--exclude-dnp", str( pcb ) )

    def bom( self, sch: pathlib.Path, out: pathlib.Path ) -> RunResult:
        return self( "sch", "export", "bom", "--output", str( out ),
                     "--fields", "Reference,Value,Footprint,${QUANTITY},LCSC,MPN,Manufacturer",
                     "--labels", "Designator,Comment,Footprint,Quantity,LCSC Part #,MPN,Manufacturer",
                     "--group-by", "Value,Footprint,LCSC,MPN", "--exclude-dnp", str( sch ) )

    def step( self, pcb: pathlib.Path, out: pathlib.Path ) -> RunResult:
        return self( "pcb", "export", "step", "--output", str( out ), "--subst-models", "--force",
                     str( pcb ), timeout=900 )

    def sch_pdf( self, sch: pathlib.Path, out: pathlib.Path ) -> RunResult:
        return self( "sch", "export", "pdf", "--output", str( out ), str( sch ) )

    def downgrade_project( self, pro: pathlib.Path, out_dir: pathlib.Path, target: str ) -> RunResult:
        out_dir.mkdir( parents=True, exist_ok=True )
        return self( "project", "downgrade", "--target", target, "--force", "--output", str( out_dir ),
                     str( pro ), timeout=300 )


# ---------------------------------------------------------------------- Freerouting

FREEROUTING_CANDIDATES = (
    "/opt/freerouting/freerouting.jar",
    "/usr/local/share/freerouting/freerouting.jar",
    os.path.expanduser( "~/.local/share/freerouting/freerouting.jar" ),
)


def find_freerouting() -> str | None:
    env = os.environ.get( "FREEROUTING_JAR" )

    if env and os.path.exists( env ):
        return env

    for c in FREEROUTING_CANDIDATES:
        if os.path.exists( c ):
            return c

    return None


def run_freerouting( dsn: pathlib.Path, ses: pathlib.Path, max_passes: int = 100, timeout: float = 900,
                     threads: int = 2 ) -> RunResult:
    jar = find_freerouting()
    java = shutil.which( "java" )

    if not jar or not java:
        return RunResult( False, -1, "Freerouting is not installed: install a Java runtime and set "
                                     "FREEROUTING_JAR to freerouting.jar" )

    # Freerouting 2.1 does not stop at the pass limit, so its own job timeout ends the run, early enough to
    # write the session file before the process is killed
    budget = max( 30, int( timeout ) - 60 )
    job_timeout = f"{budget // 3600:02d}:{budget % 3600 // 60:02d}:{budget % 60:02d}"

    args = [ java, "-Djava.awt.headless=true", "-jar", jar, "-de", str( dsn ), "-do", str( ses ),
             "-mp", str( max_passes ), f"--router.max_passes={max_passes}", f"--router.job_timeout={job_timeout}",
             "-mt", str( threads ), "--gui.enabled=false",
             # Keep the router offline: no usage analytics, no API server
             "--usage_and_diagnostic_data.disable_analytics=true", "--api_server.enabled=false" ]
    result = run( args, cwd=dsn.parent, timeout=timeout )

    if result.ok and not ses.exists():
        return RunResult( False, result.returncode, "Freerouting finished without writing a session file:\n"
                                                    + result.output[-4000:] )

    return result
