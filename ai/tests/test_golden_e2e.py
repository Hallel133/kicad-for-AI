# This program source code file is part of KiCad, a free EDA CAD application.
#
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU General Public License as published by the
# Free Software Foundation, either version 3 of the License, or (at your
# option) any later version.

"""End-to-end: build a USB-C powered 3.3 V regulator board from an empty folder to a fab package.

Uses only the MCP tool functions. Needs a kicad-cli from this fork (with `api-server`) and the KiCad libraries;
Freerouting (Java) is used only as a fallback.
"""

import os
import shutil
import subprocess
import pathlib
import zipfile

import pytest

from kicad_mcp import runners, server
from kicad_mcp.session import find_kicad_cli


def _have_api_server() -> bool:
    try:
        cli = find_kicad_cli()
        out = subprocess.run( [ cli, "api-server", "--help" ], capture_output=True, text=True, timeout=60 )
        return out.returncode == 0
    except Exception:  # noqa: BLE001 - any failure means not available
        return False


pytestmark = [ pytest.mark.e2e,
               pytest.mark.skipif( not _have_api_server(), reason="kicad-cli with api-server not available" ) ]

# Freerouting is only a fallback for connections the interactive router leaves
HAVE_ROUTER = runners.find_freerouting() is not None and shutil.which( "java" ) is not None \
              and not os.environ.get( "KICAD_MCP_SKIP_AUTOROUTE" )

SMD_R = "Resistor_SMD:R_0603_1608Metric"
SMD_C = "Capacitor_SMD:C_0805_2012Metric"


@pytest.fixture( scope="module" )
def project( tmp_path_factory ):
    directory = tmp_path_factory.mktemp( "golden" )
    yield server.create_project( str( directory ), "usb_ldo" )
    server.close_project()


def ref_of( placed: dict ) -> str:
    return placed["reference"]


def test_full_flow( project ):
    # ---------------------------------------------------------------- schematic
    j1 = server.add_symbol( "Connector:USB_C_Receptacle_USB2.0_16P", 30.48, 50.8,
                            footprint="Connector_USB:USB_C_Receptacle_GCT_USB4105-xx-A_16P_TopMnt_Horizontal" )
    assert any( p["number"] == "A4" for p in j1["pins"] )

    r_cc1 = server.add_symbol( "Device:R", 76.2, 40.64, value="5.1k", footprint=SMD_R )
    r_cc2 = server.add_symbol( "Device:R", 88.9, 40.64, value="5.1k", footprint=SMD_R )
    u1 = server.add_symbol( "Regulator_Linear:AMS1117-3.3", 127.0, 50.8 )
    c_in = server.add_symbol( "Device:C", 106.68, 63.5, value="10uF", footprint=SMD_C )
    c_out = server.add_symbol( "Device:C", 149.86, 63.5, value="22uF", footprint=SMD_C )
    r_led = server.add_symbol( "Device:R", 172.72, 50.8, value="1k", footprint=SMD_R )
    d1 = server.add_symbol( "Device:LED", 172.72, 76.2, rotation=90, value="green",
                            footprint="LED_SMD:LED_0603_1608Metric" )
    j2 = server.add_symbol( "Connector_Generic:Conn_01x02", 200.66, 50.8,
                            footprint="Connector_PinHeader_2.54mm:PinHeader_1x02_P2.54mm_Vertical" )
    flg_vbus = server.add_symbol( "power:PWR_FLAG", 63.5, 25.4 )
    flg_gnd = server.add_symbol( "power:PWR_FLAG", 76.2, 25.4 )

    result = server.annotate()
    assert result["errors"] == 0
    refs = { s["id"]: s["reference"] for s in server.list_symbols() }
    J1, RCC1, RCC2, U1, CIN, COUT, RLED, D1, J2 = ( refs[p["id"]] for p in
                                                    ( j1, r_cc1, r_cc2, u1, c_in, c_out, r_led, d1, j2 ) )
    FV, FG = flg_vbus["reference"], flg_gnd["reference"]

    server.connect_pins( "VBUS", [ f"{J1}.A4", f"{U1}.VI", f"{CIN}.1" ], style="power" )
    server.connect_pins( "VBUS", [ f"{FV}.1" ], style="power" )
    server.connect_pins( "GND", [ f"{J1}.A1", f"{J1}.SH", f"{RCC1}.2", f"{RCC2}.2", f"{U1}.GND", f"{CIN}.2",
                                  f"{COUT}.2", f"{D1}.K", f"{J2}.2", f"{FG}.1" ], style="power" )
    server.connect_pins( "+3V3", [ f"{U1}.VO", f"{COUT}.1", f"{RLED}.1", f"{J2}.1" ], style="power" )
    server.connect_pins( "CC1", [ f"{J1}.A5", f"{RCC1}.1" ] )
    server.connect_pins( "CC2", [ f"{J1}.B5", f"{RCC2}.1" ] )
    server.connect_pins( "LED_A", [ f"{RLED}.2", f"{D1}.A" ] )
    server.mark_no_connect( [ f"{J1}.A6", f"{J1}.A7", f"{J1}.B6", f"{J1}.B7", f"{J1}.A8", f"{J1}.B8" ] )
    server.cleanup_wiring()

    netlist = server.get_netlist()
    nets = netlist["nets"]
    assert set( nets.get( "VBUS", [] ) ) >= { f"{J1}.A4", f"{U1}.3", f"{CIN}.1" }, nets

    # Local labels name the net with its sheet path
    assert f"{D1}.2" in nets.get( "/LED_A", [] ), nets

    erc = server.run_erc()
    assert erc["errors"] == 0, erc["violations"]

    images = server.render_schematic()
    assert images

    # ---------------------------------------------------------------- board
    sync = server.update_pcb_from_schematic()
    assert sync["errors"] == 0, sync["report"]
    assert len( server.list_footprints() ) == 9

    server.set_stackup( 2, 1.6 )
    # One spoke is enough to tie the connector's shield tabs to ground
    server.set_design_rules( min_clearance=0.15, min_track_width=0.15, min_via_diameter=0.5, min_via_drill=0.3,
                             min_thermal_spokes=1 )
    server.set_netclass( "Power", nets=[ "VBUS", "+3V3", "GND" ], track_width=0.5 )
    server.set_board_outline( width=45, height=30, x=100, y=100, corner_radius=1 )

    server.place_footprint( J1, 104, 115, rotation=270, locked=True )
    server.place_footprint( J2, 141, 115, rotation=0, locked=True )

    # The connector footprint's signal pads sit closer to its plastic pegs than the board-wide hole
    # clearance; relax it for this part only
    rule = server.set_custom_rule( "USB-C pegs", f"A.Parent == '{J1}' || B.Parent == '{J1}'",
                                   "hole_clearance", min=0.15 )
    assert rule["rules"][0]["constraints"][0] == { "type": "hole_clearance", "min": 0.15 }

    # CC pull-downs go right beside their pins, between the VBUS pin pairs, as the agent guide says
    server.place_footprint( RCC1, 111.5, 113.9, rotation=0, locked=True )
    server.place_footprint( RCC2, 111.5, 116.6, rotation=0, locked=True )
    placed = server.auto_place( mode="optimize" )
    assert placed["placed"] >= 5, placed

    for fp in server.list_footprints():
        x, y = fp["at"]
        assert 100 <= x <= 145 and 100 <= y <= 130, fp

    assert server.get_ratsnest()["total_unrouted"] > 0
    assert server.render_board( "top" )

    # ---------------------------------------------------------------- routing and checks
    # The agent's way: interactive-router routes for the signal and power nets, pours for ground
    result = server.route_nets( skip_nets=[ "GND" ] )
    assert result["routed"] > 0, result

    server.add_zone( "GND", layer="B.Cu" )
    server.add_zone( "GND", layer="F.Cu" )
    server.refill_zones()

    # Ground pads the pours could not reach get tracks too
    if server.get_ratsnest()["total_unrouted"]:
        server.route_nets()

    if server.get_ratsnest()["total_unrouted"] and HAVE_ROUTER:
        server.autoroute( max_passes=60, timeout_s=600 )

    assert server.get_ratsnest()["total_unrouted"] == 0, server.get_ratsnest()

    drc = server.run_drc()
    assert drc["unrouted"] == 0
    assert drc["errors"] == 0, drc["violations"]

    # ---------------------------------------------------------------- manufacturing
    fab = server.export_fab_package( "jlcpcb" )
    assert fab["ok"], fab

    with zipfile.ZipFile( fab["gerber_zip"] ) as z:
        names = z.namelist()

    # Gerbers carry Protel extensions (.gtl, .gbl ...), which the fab houses expect
    for part in ( "-F_Cu.", "-B_Cu.", "-Edge_Cuts.", "-F_Mask.", "-B_Mask.", ".drl" ):
        assert any( part in n for n in names ), ( part, names )

    assert fab["downgraded_copy"]["ok"], fab["downgraded_copy"]
    copy = pathlib.Path( fab["downgraded_copy"]["path"] )
    assert ( copy / "usb_ldo.kicad_pcb" ).read_text().startswith( "(kicad_pcb" ), sorted( copy.iterdir() )


def test_undo_restores_previous_state( project ):
    before = { s["reference"] for s in server.list_symbols() }
    server.add_symbol( "Device:R", 50.8, 101.6, value="1k", footprint=SMD_R )
    assert len( server.list_symbols() ) == len( before ) + 1
    server.undo()
    assert { s["reference"] for s in server.list_symbols() } == before


def test_failed_edit_is_rolled_back( project ):
    before = server.get_netlist()

    with pytest.raises( Exception, match="no pin|not found|no symbol" ):
        server.connect_pins( "BROKEN", [ "R1.1", "NOPE99.1" ] )

    assert server.get_netlist() == before
