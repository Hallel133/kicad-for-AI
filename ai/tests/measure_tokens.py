# This program source code file is part of KiCad, a free EDA CAD application.
#
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU General Public License as published by the
# Free Software Foundation, either version 3 of the License, or (at your
# option) any later version.

"""Measure what the MCP server costs an agent in tokens.

Prints the size of the tool definitions (sent with every model request) and, with --golden, the size of every
tool result during the golden end-to-end test, as the server sends it (compact) and as the SDK's default
indented JSON would have been.  Tokens are estimated as characters / 4.

    python tests/measure_tokens.py [--golden]
"""

from __future__ import annotations

import asyncio
import collections
import functools
import json
import pathlib
import sys

sys.path.insert( 0, str( pathlib.Path( __file__ ).resolve().parents[1] ) )

from kicad_mcp import server  # noqa: E402


def definitions() -> int:
    tools = asyncio.run( server.mcp.list_tools() )
    text = json.dumps( [ t.model_dump( exclude_none=True, by_alias=True, mode="json" ) for t in tools ],
                       separators=( ",", ":" ) )
    print( f"tool definitions: {len( tools )} tools, {len( text )} chars, ~{len( text ) // 4} tokens" )
    return len( text )


def golden() -> None:
    import pytest

    sizes: dict[str, list[tuple[int, int]]] = collections.defaultdict( list )

    class Recorder:
        def pytest_collection_finish( self, session ):
            for name, tool in server.mcp._tool_manager._tools.items():
                fn = getattr( server, name, None )

                if fn is None or name.startswith( "render_" ):
                    continue

                @functools.wraps( fn )
                def recorded( *args, _fn=fn, _name=name, **kwargs ):
                    result = _fn( *args, **kwargs )
                    pretty = json.dumps( result, indent=2, default=str )
                    sizes[_name].append( ( len( server.to_text( result ) ), len( pretty ) ) )
                    return result

                setattr( server, name, recorded )

    here = pathlib.Path( __file__ ).parent
    code = pytest.main( [ "-q", "-x", str( here / "test_golden_e2e.py" ) ], plugins=[ Recorder() ] )

    total_c = total_p = 0
    print( f"\n{'tool':28} {'calls':>5} {'compact':>9} {'indented':>9}" )

    for name, calls in sorted( sizes.items(), key=lambda kv: -sum( c for c, _ in kv[1] ) ):
        c = sum( x for x, _ in calls )
        p = sum( y for _, y in calls )
        total_c += c
        total_p += p
        print( f"{name:28} {len( calls ):5} {c:9} {p:9}" )

    print( f"{'total chars':28} {'':5} {total_c:9} {total_p:9}" )
    print( f"{'~tokens':28} {'':5} {total_c // 4:9} {total_p // 4:9}" )
    sys.exit( code )


if __name__ == "__main__":
    definitions()

    if "--golden" in sys.argv:
        golden()
