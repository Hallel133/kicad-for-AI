# This program source code file is part of KiCad, a free EDA CAD application.
#
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU General Public License as published by the
# Free Software Foundation, either version 3 of the License, or (at your
# option) any later version.

"""Generate Python protobuf stubs from the KiCad API .proto files.

Run as ``python -m kicad_mcp.proto_gen [PROTO_DIR]``.  The stubs are written to
``kicad_mcp/_proto`` and are importable as ``kicad_mcp._proto.<path>_pb2``.
"""

import pathlib
import sys


def generate( proto_dir: pathlib.Path, out_dir: pathlib.Path ) -> None:
    from grpc_tools import protoc
    import grpc_tools

    out_dir.mkdir( parents=True, exist_ok=True )
    protos = sorted( str( p.relative_to( proto_dir ) ) for p in proto_dir.rglob( "*.proto" ) )
    std_include = pathlib.Path( grpc_tools.__file__ ).parent / "_proto"
    args = [ "protoc", f"-I{proto_dir}", f"-I{std_include}", f"--python_out={out_dir}",
             f"--pyi_out={out_dir}" ] + protos
    if protoc.main( args ) != 0:
        raise RuntimeError( "protoc failed" )

    # protoc emits absolute imports such as "from common import envelope_pb2"; make every
    # generated package importable by turning the output tree into packages and rewriting
    # the imports to be relative to kicad_mcp._proto.
    for d in [ out_dir ] + [ p for p in out_dir.rglob( "*" ) if p.is_dir() ]:
        ( d / "__init__.py" ).touch()

    top = { p.name for p in out_dir.iterdir() if p.is_dir() }
    for py in out_dir.rglob( "*_pb2.py" ):
        text = py.read_text()
        for pkg in top:
            text = text.replace( f"from {pkg}.", f"from kicad_mcp._proto.{pkg}." )
            text = text.replace( f"from {pkg} import", f"from kicad_mcp._proto.{pkg} import" )
        py.write_text( text )


def main() -> None:
    here = pathlib.Path( __file__ ).resolve().parent
    default = here.parent.parent / "api" / "proto"
    proto_dir = pathlib.Path( sys.argv[1] ) if len( sys.argv ) > 1 else default
    generate( proto_dir.resolve(), here / "_proto" )
    print( f"generated stubs from {proto_dir}" )


if __name__ == "__main__":
    main()
