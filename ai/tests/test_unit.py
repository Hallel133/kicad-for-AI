# This program source code file is part of KiCad, a free EDA CAD application.
#
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU General Public License as published by the
# Free Software Foundation, either version 3 of the License, or (at your
# option) any later version.

"""Tests that need neither a KiCad build nor the libraries."""

import asyncio
import pathlib

import pytest

from kicad_mcp import design, sexpr
from kicad_mcp.safety import EditFailed, Guard, check_sexpr_file
from kicad_mcp.session import ProjectFiles


# ---------------------------------------------------------------------- s-expressions

def test_sexpr_parse_nested_and_strings():
    node = sexpr.parse( '(symbol "Device:R" (property "Value" "10k \\"x\\"") (pin passive line (number "1")))' )
    assert sexpr.head( node ) == "symbol"
    assert node[1] == "Device:R"
    assert sexpr.properties( node ) == { "Value": '10k "x"' }
    assert sexpr.child( sexpr.child( node, "pin" ), "number" )[1] == "1"


def test_sexpr_unbalanced():
    with pytest.raises( ValueError ):
        sexpr.parse( "(a (b)" )


def test_extract_block_skips_parens_in_strings():
    text = 'xx (a "b)c" (d)) tail'
    assert sexpr.extract_block( text, 3 ) == '(a "b)c" (d))'


def test_check_sexpr_file( tmp_path: pathlib.Path ):
    good = tmp_path / "a.kicad_sch"
    good.write_text( '(kicad_sch (version 1) (x "(" ))' )
    assert check_sexpr_file( good ) is None

    truncated = tmp_path / "b.kicad_sch"
    truncated.write_text( "(kicad_sch (version 1) (x" )
    assert "truncated" in check_sexpr_file( truncated )

    wrong = tmp_path / "c.kicad_pcb"
    wrong.write_text( "(kicad_sch)" )
    assert "does not start" in check_sexpr_file( wrong )


# ---------------------------------------------------------------------- transactional edits

class FakeSession:
    def __init__( self, project: ProjectFiles ):
        self.project = project
        self.saved = 0
        self.reloaded = 0

    def ensure( self ):
        return None

    def save_all( self ):
        self.saved += 1

    def reload( self ):
        self.reloaded += 1


def make_project( tmp_path: pathlib.Path ) -> ProjectFiles:
    files = ProjectFiles( tmp_path, "demo" )
    files.pro.write_text( "{}" )
    files.sch.write_text( "(kicad_sch (version 1))" )
    files.pcb.write_text( "(kicad_pcb (version 1))" )
    return files


def test_edit_rolls_back_on_error( tmp_path ):
    files = make_project( tmp_path )
    guard = Guard( FakeSession( files ) )

    with pytest.raises( EditFailed, match="rolled back" ):
        with guard.edit( "break it", None, commit=False ):
            files.sch.write_text( "(kicad_sch (version 1) (damaged" )
            raise RuntimeError( "boom" )

    assert files.sch.read_text() == "(kicad_sch (version 1))"
    assert guard.session.reloaded == 1


def test_edit_rolls_back_corrupted_save( tmp_path ):
    files = make_project( tmp_path )
    guard = Guard( FakeSession( files ) )

    with pytest.raises( EditFailed, match="validation" ):
        with guard.edit( "corrupt", None, commit=False ):
            files.pcb.write_text( "(kicad_pcb (version 1)" )

    assert check_sexpr_file( files.pcb ) is None


def test_checkpoint_restore_removes_new_files( tmp_path ):
    files = ProjectFiles( tmp_path, "demo" )
    files.pro.write_text( "{}" )
    files.sch.write_text( "(kicad_sch)" )
    guard = Guard( FakeSession( files ) )

    with guard.edit( "create board", None, commit=False ):
        files.pcb.write_text( "(kicad_pcb)" )

    cps = guard.checkpoints()
    assert [ c["label"] for c in cps ] == [ "create board" ]
    guard.restore( cps[0]["id"] )
    assert not files.pcb.exists()


def test_checkpoint_ring_is_pruned( tmp_path ):
    files = make_project( tmp_path )
    guard = Guard( FakeSession( files ), keep=3 )

    for i in range( 6 ):
        guard.snapshot( f"s{i}" )

    assert [ c["label"] for c in guard.checkpoints() ] == [ "s3", "s4", "s5" ]


# ---------------------------------------------------------------------- helpers

def test_units_and_snap():
    assert design.nm( 1.27 ) == 1_270_000
    assert design.mm( 2_540_000 ) == 2.54
    assert design.snap( 10.1 ) == 10.16
    assert design.snap( -3.9 ) == -3.81


def test_parse_pin_ref():
    assert design.parse_pin_ref( "U1.3" ) == ( "U1", "3" )
    assert design.parse_pin_ref( "J1:VBUS" ) == ( "J1", "VBUS" )
    assert design.parse_pin_ref( "U2.~{RESET}" ) == ( "U2", "~{RESET}" )

    with pytest.raises( ValueError ):
        design.parse_pin_ref( "U1" )


def test_cpl_conversion( tmp_path ):
    raw = tmp_path / "raw.csv"
    raw.write_text( "Ref,Val,Package,PosX,PosY,Rot,Side\n"
                    "R1,10k,R_0603,10.5,-20.25,90.0,top\n"
                    "U1,AMS1117,SOT-223,30,-15,180,bottom\n" )
    out = tmp_path / "cpl.csv"
    design._write_cpl( raw, out, "jlcpcb" )
    lines = out.read_text().splitlines()
    assert lines[0] == "Designator,Mid X,Mid Y,Layer,Rotation"
    assert lines[1] == "R1,10.5000mm,-20.2500mm,Top,90.0"
    assert lines[2].endswith( "Bottom,180" )


def test_create_project_files( tmp_path ):
    files = design.Design.create_project_files( tmp_path / "new", "board" )
    assert files.pro.exists()

    with pytest.raises( design.DesignError ):
        design.Design.create_project_files( tmp_path / "new", "board" )


# ---------------------------------------------------------------------- server surface

def test_server_registers_tools():
    from kicad_mcp.server import mcp

    names = { t.name for t in asyncio.run( mcp.list_tools() ) }

    for required in ( "create_project", "add_symbol", "connect_pins", "annotate", "run_erc",
                      "update_pcb_from_schematic", "auto_place", "autoroute", "run_drc", "export_fab_package",
                      "undo" ):
        assert required in names


def test_tool_without_project_reports_readable_error():
    from mcp.server.mcpserver.exceptions import ToolError
    from kicad_mcp import server

    with pytest.raises( ToolError, match="no project is open" ):
        server.list_symbols()


# ---------------------------------------------------------------------- routing strategies and environment

def test_route_strategies_escalate():
    conn = { "from_at": [ 0.0, 0.0 ], "to_at": [ 10.0, 0.0 ] }
    attempts = list( design.Design._route_strategies( None, conn, allow_vias=True, shove=True ) )

    assert attempts[0] == {}
    assert attempts[1] == { "layer": "B.Cu" }
    assert attempts[2] == { "shove": True }

    # Doglegs step out sideways from both ends, on the same layer
    doglegs = [ a for a in attempts if a.get( "waypoints" ) and len( a["waypoints"][0] ) == 2 ]
    assert len( doglegs ) == 4
    ( ax, ay ), ( bx, by ) = doglegs[0]["waypoints"]
    assert ( ax, bx ) == ( 0.0, 10.0 ) and ay == by != 0

    via_attempt = next( a for a in attempts if a.get( "waypoints" ) and len( a["waypoints"][0] ) == 3 )
    ( ax, ay, alayer ), ( bx, by, blayer ) = via_attempt["waypoints"]
    assert ( alayer, blayer ) == ( "B.Cu", "F.Cu" )
    assert 0 < ax < bx < 10 and ay == by == 0

    # Without vias only the single-layer attempts remain
    single = list( design.Design._route_strategies( None, conn, allow_vias=False, shove=False ) )
    assert len( single ) == 6 and not any( len( wp ) == 3 for a in single for wp in a.get( "waypoints", [] ) )


def test_private_config_has_library_tables( tmp_path, monkeypatch ):
    from kicad_mcp import kicadenv, libindex

    symbols = tmp_path / "symbols"
    footprints = tmp_path / "footprints"
    ( symbols / "Device.kicad_symdir" ).mkdir( parents=True )
    ( symbols / "Device.kicad_sym" ).write_text( "(kicad_symbol_lib)" )
    ( symbols / "power.kicad_sym" ).write_text( "(kicad_symbol_lib)" )
    ( footprints / "Resistor_SMD.pretty" ).mkdir( parents=True )

    monkeypatch.setenv( "KICAD_MCP_CACHE", str( tmp_path / "cache" ) )
    for var in ( "KICAD_CONFIG_HOME", "KICAD10_SYMBOL_DIR", "KICAD10_FOOTPRINT_DIR", "KICAD9_SYMBOL_DIR",
                 "KICAD9_FOOTPRINT_DIR" ):
        monkeypatch.delenv( var, raising=False )

    monkeypatch.setattr( libindex, "symbol_dir", lambda: symbols )
    monkeypatch.setattr( libindex, "footprint_dir", lambda: footprints )

    env = kicadenv.prepare( "/nonexistent/kicad-cli" )
    home = tmp_path / "cache" / "kicad-config"
    assert env["KICAD_CONFIG_HOME"] == str( home )
    assert env["KICAD10_SYMBOL_DIR"] == str( symbols )

    table = ( home / "10.99" / "sym-lib-table" ).read_text()
    assert table.count( "(lib " ) == 2
    assert "Device.kicad_symdir" in table and "Device.kicad_sym\"" not in table
    assert "Resistor_SMD.pretty" in ( home / "9.0" / "fp-lib-table" ).read_text()


# ---------------------------------------------------------------------- token economy

def test_results_are_compact_json():
    from kicad_mcp.server import to_text

    text = to_text( { "at": [ 12.700000000000001, 100.0 ], "net": None, "pads": [], "ok": False } )
    assert text == '{"at":[12.7,100],"ok":false}'


def test_tool_schemas_are_slim():
    import json
    from kicad_mcp.server import mcp

    tools = { t.name: t for t in asyncio.run( mcp.list_tools() ) }
    schema = tools["route_connection"].input_schema
    text = json.dumps( schema )

    assert '"title"' not in text and '"null"' not in text
    assert schema["properties"]["layer"] == { "type": "string" }
    assert tools["run_drc"].output_schema is None


def test_mcp_call_returns_compact_text( monkeypatch ):
    from kicad_mcp import server

    class Fake:
        def status( self ):
            return { "symbol_count": 2, "board": None, "unannotated": [] }

    monkeypatch.setattr( server.STATE, "design", Fake() )
    result = asyncio.run( server.mcp.call_tool( "project_status", {} ) )

    assert result.content[0].text == '{"symbol_count":2}'
    assert result.structured_content is None


def test_violation_summary_keeps_examples_per_type():
    violations = [ { "severity": "warning", "type": "silk_overlap" } ] * 40 \
                 + [ { "severity": "error", "type": "clearance" } ] * 5

    summary = design._summarize( violations, "summary" )
    assert summary["errors"] == 5 and summary["warnings"] == 40
    assert summary["by_type"] == { "silk_overlap": 40, "clearance": 5 }
    assert [ v["type"] for v in summary["violations"] ] == [ "clearance" ] * 3 + [ "silk_overlap" ] * 3
    assert summary["truncated"]

    one = design._summarize( violations, "summary", type="clearance" )
    assert len( one["violations"] ) == 5 and not one["truncated"]

    full = design._summarize( violations, "full" )
    assert len( full["violations"] ) == 45 and not full["truncated"]
