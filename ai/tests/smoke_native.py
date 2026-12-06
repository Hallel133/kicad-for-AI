# This program source code file is part of KiCad, a free EDA CAD application.
#
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU General Public License as published by the
# Free Software Foundation, either version 3 of the License, or (at your
# option) any later version.

"""Check that a packaged kicad-cli serves the API: start it on a new project and open both editors.

Usage: KICAD_CLI=/path/to/kicad-cli python3 smoke_native.py
It loads the schematic and board kifaces, which is what breaks when a bundle's libraries are wrong.
"""

import pathlib
import sys
import tempfile

from kicad_mcp.design import Design
from kicad_mcp.session import KiCadSession


def main() -> int:
    with tempfile.TemporaryDirectory( prefix="kicad-mcp-smoke-" ) as tmp:
        files = Design.create_project_files( pathlib.Path( tmp ) / "smoke", "smoke" )
        session = KiCadSession( files )

        try:
            client = session.ensure()
            print( "kicad-cli:", session.cli )
            print( "ping status:", client.ping() )
            print( "schematic:", session.sch_doc is not None, "board:", session.pcb_doc is not None )
            ok = session.sch_doc is not None and session.pcb_doc is not None
        finally:
            session.stop()

            if session.log_path and session.log_path.exists():
                print( session.log_path.read_text( errors="replace" )[-3000:] )

    print( "OK" if ok else "FAILED" )
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit( main() )
