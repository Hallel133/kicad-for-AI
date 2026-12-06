# This program source code file is part of KiCad, a free EDA CAD application.
#
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU General Public License as published by the
# Free Software Foundation, either version 3 of the License, or (at your
# option) any later version.

"""Start an MCP server command over stdio, run initialize + tools/list, and check the tool set.

Usage: python3 mcp_handshake.py <command> [args...]
"""

import json
import subprocess
import sys

REQUIRED = { "create_project", "connect_pins", "run_erc", "autoroute", "export_fab_package" }


def main() -> int:
    proc = subprocess.Popen( sys.argv[1:], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True )

    def send( msg ):
        proc.stdin.write( json.dumps( msg ) + "\n" )
        proc.stdin.flush()

    def receive( want_id ):
        while True:
            line = proc.stdout.readline()

            if not line:
                raise SystemExit( "server closed stdout" )

            msg = json.loads( line )

            if msg.get( "id" ) == want_id:
                return msg

    send( { "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": { "protocolVersion": "2025-06-18", "capabilities": {},
                        "clientInfo": { "name": "handshake-test", "version": "1" } } } )
    init = receive( 1 )
    send( { "jsonrpc": "2.0", "method": "notifications/initialized" } )
    send( { "jsonrpc": "2.0", "id": 2, "method": "tools/list" } )
    tools = { t["name"] for t in receive( 2 )["result"]["tools"] }
    proc.stdin.close()
    proc.terminate()

    missing = REQUIRED - tools
    print( f"server {init['result']['serverInfo']}, {len( tools )} tools" )

    if missing:
        print( f"missing tools: {sorted( missing )}" )
        return 1

    return 0


if __name__ == "__main__":
    sys.exit( main() )
