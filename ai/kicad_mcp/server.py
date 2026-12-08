# This program source code file is part of KiCad, a free EDA CAD application.
#
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU General Public License as published by the
# Free Software Foundation, either version 3 of the License, or (at your
# option) any later version.

"""The kicad-mcp server: task-level KiCad tools for AI agents over MCP (stdio or HTTP)."""

from __future__ import annotations

import argparse
import functools
import json
import logging
import os
import pathlib
import threading
from typing import Annotated, Literal

from pydantic import Field

from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from kicad_mcp import __version__
from kicad_mcp.client import ApiError, TransportError
from kicad_mcp.design import Design, DesignError
from kicad_mcp.libindex import LibraryIndex
from kicad_mcp.safety import EditFailed
from kicad_mcp.session import ProjectFiles

log = logging.getLogger( "kicad_mcp" )

GUIDE_PATH = pathlib.Path( __file__ ).with_name( "agent_guide.md" )

INSTRUCTIONS = """\
Design printed circuit boards with KiCad, from an empty folder to a manufacturing package.
All coordinates and sizes are in millimetres. Schematic positions snap to a 1.27 mm grid; Y grows downwards.
Every edit is transactional: it is checkpointed, validated, saved, and rolled back automatically if anything
fails, so a failed tool call never leaves the project damaged. Use `undo` to step back.
Typical flow: create_project -> search_symbols -> add_symbol -> connect_pins -> annotate -> run_erc ->
update_pcb_from_schematic -> set_board_outline -> place_footprint/auto_place -> route_connection/route_nets ->
add_zone -> run_drc -> export_fab_package. Read the resource kicad://docs/agent-guide before a first design.
Results stay in context: prefer batch tools, filters (references=, nets=, type=) and renders only at milestones.
"""

READ_ONLY = ToolAnnotations( read_only_hint=True, destructive_hint=False )
EDIT = ToolAnnotations( read_only_hint=False, destructive_hint=False )
DESTRUCTIVE = ToolAnnotations( read_only_hint=False, destructive_hint=True )


class State:
    """Process-wide state: the open design and the library index."""

    def __init__( self ):
        self.lock = threading.RLock()
        self.design: Design | None = None
        self._lib: LibraryIndex | None = None
        cache = pathlib.Path( os.environ.get( "KICAD_MCP_CACHE", pathlib.Path.home() / ".cache" / "kicad-mcp" ) )
        cache.mkdir( parents=True, exist_ok=True )
        self.cache = cache

    @property
    def lib( self ) -> LibraryIndex:
        if self._lib is None:
            self._lib = LibraryIndex( self.cache / "libraries.sqlite" )
            self._lib.refresh()

        return self._lib

    def require( self ) -> Design:
        if self.design is None:
            raise ToolError( "no project is open: call create_project or open_project first" )

        return self.design

    def open( self, files: ProjectFiles ) -> dict:
        if self.design is not None:
            self.design.close()
            self.design = None

        design = Design( files, self.lib )
        status = design.open()
        self.design = design
        return status


STATE = State()
mcp = MCPServer( name="kicad", title="KiCad for AI agents", instructions=INSTRUCTIONS, version=__version__ )


def _compact( value ):
    """Round floats to 1 um and drop empty values, so results cost fewer tokens."""
    if isinstance( value, float ):
        value = round( value, 3 )
        return int( value ) if value.is_integer() else value

    if isinstance( value, dict ):
        return { k: _compact( v ) for k, v in value.items() if v is not None and v != [] and v != {} }

    if isinstance( value, ( list, tuple ) ):
        return [ _compact( v ) for v in value ]

    return value


def to_text( result ) -> str:
    """Serialize a tool result as compact JSON (the SDK default is indented: about 40% more tokens)."""
    return json.dumps( _compact( result ), separators=( ",", ":" ), ensure_ascii=False, default=str )


def _slim_schema( node ):
    """Shrink a tool's input schema: no titles, and `X | None` written as plain X (omitted means None)."""
    if isinstance( node, list ):
        return [ _slim_schema( n ) for n in node ]

    if not isinstance( node, dict ):
        return node

    node = { k: _slim_schema( v ) for k, v in node.items() if not ( k == "title" and isinstance( v, str ) ) }
    options = node.get( "anyOf" )

    if options and { "type": "null" } in options:
        rest = [ o for o in options if o != { "type": "null" } ]
        del node["anyOf"]

        if len( rest ) == 1:
            node = rest[0] | node
        else:
            node["anyOf"] = rest

        if "default" in node and node["default"] is None:
            del node["default"]

    # Every length is in mm, which the server instructions already say
    if node.get( "description" ) == "millimetres":
        del node["description"]

    return node


def _is_image_result( result ) -> bool:
    return isinstance( result, Image ) or ( isinstance( result, list ) and any( isinstance( r, Image )
                                                                                 for r in result ) )


def tool( annotations: ToolAnnotations = EDIT ):
    """Register a tool that runs serialized and turns domain failures into readable tool errors.

    The decorated function keeps returning Python objects for in-process callers (tests). The copy registered
    with MCP returns compact JSON text, without a duplicate structured copy, and has a slimmed input schema:
    tool definitions are sent with every model request and results stay in the conversation, so both are
    paid for again and again.
    """

    def wrap( fn ):
        @functools.wraps( fn )
        def run( *args, **kwargs ):
            with STATE.lock:
                try:
                    return fn( *args, **kwargs )
                except ToolError:
                    raise
                except ( DesignError, EditFailed, ApiError, TransportError, ValueError, KeyError,
                         FileNotFoundError, RuntimeError ) as e:
                    raise ToolError( str( e ) ) from e

        @functools.wraps( fn )
        def serve( *args, **kwargs ):
            result = run( *args, **kwargs )
            return result if _is_image_result( result ) else to_text( result )

        mcp.tool( annotations=annotations, structured_output=False )( serve )
        registered = mcp._tool_manager.get_tool( fn.__name__ )
        registered.parameters = _slim_schema( registered.parameters )
        return run

    return wrap


Mm = Annotated[float, Field( description="millimetres" )]
Point = Annotated[list[float], Field( min_length=2, max_length=2, description="[x, y] in mm" )]


# ====================================================================== project

@tool()
def create_project( directory: str, name: str ) -> dict:
    """Create a new, empty KiCad project (schematic and board) in *directory* and open it."""
    files = Design.create_project_files( pathlib.Path( directory ).expanduser(), name )
    return STATE.open( files )


@tool()
def open_project( path: str ) -> dict:
    """Open an existing project: a .kicad_pro, .kicad_sch or .kicad_pcb file, or a folder containing one."""
    return STATE.open( ProjectFiles.from_path( pathlib.Path( path ).expanduser() ) )


@tool( READ_ONLY )
def project_status() -> dict:
    """Summary of the open project: files, symbol and footprint counts, unannotated symbols, checkpoints."""
    return STATE.require().status()


@tool()
def close_project() -> dict:
    """Save and close the open project and stop its KiCad server."""
    design = STATE.require()
    design.session.save_all()
    design.close()
    STATE.design = None
    return { "closed": str( design.project.pro ) }


# ====================================================================== libraries

@tool( READ_ONLY )
def search_symbols( query: str, limit: int = 15, library: str | None = None ) -> list[dict]:
    """Full-text search of symbol libraries, e.g. 'LDO 3.3V SOT-223'. Returns lib_ids for add_symbol."""
    return STATE.lib.search_symbols( query, limit, library )


@tool( READ_ONLY )
def get_symbol_info( lib_id: str ) -> dict:
    """Pins (number, name, electrical type, unit), default footprint and footprint filters of a library symbol."""
    return STATE.lib.symbol_info( lib_id )


@tool( READ_ONLY )
def search_footprints( query: str, limit: int = 15, pads: int | None = None, smd: bool | None = None,
                       library: str | None = None ) -> list[dict]:
    """Full-text search of the footprint libraries, optionally filtered by pad count and SMD/through-hole."""
    return STATE.lib.search_footprints( query, limit, pads, smd, library )


@tool( READ_ONLY )
def get_footprint_info( lib_id: str ) -> dict:
    """Pads (number, position, size) and courtyard size of a library footprint."""
    return STATE.lib.footprint_info( lib_id )


# ====================================================================== schematic

@tool()
def add_symbol( lib_id: str, x: Mm, y: Mm, rotation: Literal[0, 90, 180, 270] = 0, reference: str | None = None,
                value: str | None = None, footprint: str | None = None, unit: int = 1,
                fields: dict[str, str] | None = None ) -> dict:
    """Place a library symbol. footprint: 'Lib:Name' (default: the symbol's). fields: e.g. {"LCSC": "C6186"}.

    Returns its pins with positions. Leave reference empty and annotate later.
    """
    return STATE.require().add_symbol( lib_id, x, y, rotation, reference, value, footprint, unit, fields )


@tool()
def edit_symbol( reference: str, value: str | None = None, footprint: str | None = None,
                 fields: dict[str, str] | None = None, x: Mm | None = None, y: Mm | None = None,
                 rotation: Literal[0, 90, 180, 270] | None = None, new_reference: str | None = None ) -> dict:
    """Change a placed symbol's value, footprint, fields, position, rotation or reference."""
    return STATE.require().edit_symbol( reference, value, footprint, fields, x, y, rotation, new_reference )


@tool( READ_ONLY )
def list_symbols() -> list[dict]:
    """All symbols on the schematic with reference, value, footprint and unconnected pins."""
    return STATE.require().list_symbols()


@tool( READ_ONLY )
def get_symbol_pins( references: list[str] ) -> list[dict]:
    """Absolute pin positions, exit directions, electrical types and current nets of the given symbols."""
    return STATE.require().symbol_pins( references=references )


@tool()
def connect_pins( net: str, pins: list[str], style: Literal["label", "global", "power"] = "label",
                  stub_mm: Mm = 2.54 ) -> dict:
    """Connect pins (e.g. ["U1.3", "J1.VBUS"]) to a net with stub wires and labels: the way to wire.

    style='power' for supply rails (GND, +3V3 ...), 'global' only for multi-sheet designs.
    """
    return STATE.require().connect( net, pins, style, stub_mm )


@tool()
def mark_no_connect( pins: list[str] ) -> dict:
    """Place no-connect flags on pins that are intentionally unused (e.g. ["U1.4", "J1.SBU1"])."""
    return STATE.require().no_connect( pins )


@tool()
def add_wire( points: list[Point] ) -> dict:
    """Draw a schematic wire through the given points (orthogonal segments recommended). Prefer connect_pins."""
    return STATE.require().add_wire( points )


@tool()
def add_label( net: str, x: Mm, y: Mm, kind: Literal["local", "global"] = "local",
               direction: Literal["left", "right", "up", "down"] = "right" ) -> dict:
    """Place a net label at a point (it connects to a wire or pin end at exactly that point)."""
    return STATE.require().add_label( net, x, y, kind, direction )


@tool()
def annotate( reset: bool = False ) -> dict:
    """Assign reference designators (R1, C1, U1 ...) to every unannotated symbol; reset=True renumbers all."""
    return STATE.require().annotate( reset )


@tool()
def cleanup_wiring() -> dict:
    """Add missing junctions, split wires at junctions and merge overlapping segments."""
    return STATE.require().cleanup_wiring()


@tool( READ_ONLY )
def get_netlist( nets: list[str] | None = None ) -> dict:
    """Schematic connectivity: nets with their REF.PIN members (all, or only *nets*), plus unconnected pins."""
    return STATE.require().netlist( nets )


@tool( DESTRUCTIVE )
def delete_items( ids: list[str], document: Literal["schematic", "board"] = "schematic" ) -> dict:
    """Delete items by id (ids are returned by the tools that create items)."""
    return STATE.require().delete_items( ids, document )


# ====================================================================== verification

Detail = Literal["summary", "full"]


@tool( READ_ONLY )
def run_erc( detail: Detail = "summary", type: str | None = None ) -> dict:
    """Electrical rules check: counts per violation type and a few examples of each.

    type='pin_not_connected' (a by_type key) or detail='full' lists more.
    """
    return STATE.require().run_erc( detail, type )


@tool()
def run_drc( schematic_parity: bool = True, refill_zones: bool = True, detail: Detail = "summary",
             type: str | None = None ) -> dict:
    """Design rules check (refills zones first), with the unrouted count; summary as in run_erc."""
    return STATE.require().run_drc( schematic_parity, refill_zones, detail, type )


# ====================================================================== schematic -> board

@tool()
def update_pcb_from_schematic( delete_extra_footprints: bool = True, dry_run: bool = False ) -> dict:
    """Push the schematic to the board: add/replace footprints, update fields and nets (like F8 in KiCad)."""
    return STATE.require().update_pcb( delete_extra_footprints, dry_run )


# ====================================================================== board setup

@tool()
def set_board_outline( width: Mm | None = None, height: Mm | None = None, x: Mm = 0, y: Mm = 0,
                       corner_radius: Mm = 0, polygon: list[Point] | None = None ) -> dict:
    """Replace the board outline (Edge.Cuts) with a rectangle, optionally rounded, or with a polygon."""
    return STATE.require().set_board_outline( width, height, x, y, corner_radius, polygon )


@tool()
def set_stackup( copper_layers: Literal[2, 4, 6, 8] = 2, thickness_mm: Mm = 1.6 ) -> dict:
    """Set the copper layer count and board thickness (builds a standard FR4 stackup)."""
    return STATE.require().set_stackup( copper_layers, thickness_mm )


@tool()
def set_design_rules( min_clearance: Mm | None = None, min_track_width: Mm | None = None,
                      min_via_diameter: Mm | None = None, min_via_drill: Mm | None = None,
                      min_annular_ring: Mm | None = None, copper_edge_clearance: Mm | None = None,
                      min_hole_clearance: Mm | None = None, min_thermal_spokes: int | None = None ) -> dict:
    """Set board-wide minimum design rules (a fab's capabilities). min_thermal_spokes: KiCad default 2."""
    return STATE.require().set_design_rules( min_clearance, min_track_width, min_via_diameter, min_via_drill,
                                             min_annular_ring, copper_edge_clearance, min_hole_clearance,
                                             min_thermal_spokes )


@tool()
def set_custom_rule( name: str, condition: str, constraint: str, min: float | None = None,
                     opt: float | None = None, max: float | None = None, layer: str | None = None,
                     severity: str | None = None ) -> dict:
    """Add or replace (by name) a scoped custom DRC rule, e.g. condition "A.Parent == 'J1' || B.Parent == 'J1'",
    constraint 'hole_clearance', min=0.15. Syntax and constraint names: kicad://docs/agent-guide.
    """
    return STATE.require().set_custom_rule( name, condition, constraint, min, opt, max, layer, severity )


@tool( READ_ONLY )
def list_custom_rules() -> dict:
    """The board's custom DRC rules, with their conditions and constraints (mm)."""
    return STATE.require().list_custom_rules()


@tool()
def remove_custom_rule( name: str ) -> dict:
    """Remove a custom DRC rule by name."""
    return STATE.require().remove_custom_rule( name )


@tool()
def set_netclass( name: str, nets: list[str] | None = None, clearance: Mm | None = None,
                  track_width: Mm | None = None, via_diameter: Mm | None = None,
                  via_drill: Mm | None = None ) -> dict:
    """Create or update a net class (e.g. 'Power' with 0.5 mm tracks) and assign nets to it."""
    return STATE.require().set_netclass( name, nets, clearance, track_width, via_diameter, via_drill )


# ====================================================================== placement

@tool( READ_ONLY )
def list_footprints( references: list[str] | None = None, include_pads: bool = False ) -> list[dict]:
    """Footprints (all, or *references*) with position, rotation, side, lock state and bbox; pads on request."""
    return STATE.require().list_footprints( references, include_pads )


@tool()
def place_footprint( reference: str, x: Mm, y: Mm, rotation: float | None = None,
                     side: Literal["top", "bottom"] | None = None, locked: bool | None = None ) -> dict:
    """Move a footprint to (x, y) (its anchor), optionally rotate it (degrees), flip it to a side or lock it."""
    return STATE.require().place_footprint( reference, x, y, rotation, side, locked )


@tool()
def auto_place( references: list[str] | None = None, mode: Literal["spread", "optimize"] = "optimize",
                gap_mm: Mm = 1.0 ) -> dict:
    """Place unlocked footprints: 'optimize' inside the outline (short ratsnest), 'spread' beside the board.

    Lock hand-placed parts first with place_footprint(locked=True).
    """
    return STATE.require().auto_place( references, mode, None, gap_mm )


@tool( READ_ONLY )
def get_ratsnest( nets: list[str] | None = None, limit: int = 30 ) -> dict:
    """Unrouted count per net and the first *limit* connections (pad to pad, positions, length)."""
    return STATE.require().ratsnest( nets, limit )


# ====================================================================== routing

@tool()
def route_connection( start: str | Point, end: str | Point, layer: str | None = None,
                      waypoints: list[list[float | str]] | None = None, width: Mm | None = None,
                      via_diameter: Mm | None = None, via_drill: Mm | None = None, shove: bool = False,
                      allow_partial: bool = False, end_with_via: bool = False ) -> dict:
    """Route one connection with KiCad's interactive router (clearance-aware, walks around obstacles).

    start/end: pads ('U1.3') or [x, y] on same-net copper. waypoints: [x, y] or [x, y, 'B.Cu'] (via there).
    If blocked, nothing changes and the result says where and why. end_with_via: fan out to a pour via.
    """
    return STATE.require().route_connection( start, end, layer, waypoints, width, via_diameter, via_drill, shove,
                                             allow_partial, end_with_via )


@tool()
def route_nets( nets: list[str] | None = None, skip_nets: list[str] | None = None, width: Mm | None = None,
                allow_vias: bool = True, shove: bool = True, detail: Detail = "summary" ) -> dict:
    """Route all unrouted connections (or those of nets) shortest-first, escalating strategies.

    Skip pour nets on the first pass (skip_nets=['GND']). Returns counts and each failure with what blocks it;
    detail='full' also lists every route made.
    """
    return STATE.require().route_nets( nets, skip_nets, width, allow_vias, shove, detail=detail )


@tool()
def add_track( net: str, points: list[Point], width: Mm = 0.25, layer: str = "F.Cu" ) -> dict:
    """Draw a copper track along the points on a copper layer (F.Cu, B.Cu, In1.Cu ...)."""
    return STATE.require().add_track( net, points, width, layer )


@tool()
def add_via( net: str, x: Mm, y: Mm, diameter: Mm | None = None, drill: Mm | None = None,
             search_radius: Mm = 0.0 ) -> dict:
    """Place a clearance-checked through via; search_radius > 0 moves it to the nearest free spot."""
    return STATE.require().add_via( net, x, y, diameter, drill, search_radius )


@tool()
def add_zone( net: str, layer: str = "B.Cu", polygon: list[Point] | None = None, clearance: Mm = 0.3,
              min_width: Mm = 0.25, priority: int = 0, pad_connection: str = "thermal_tht" ) -> dict:
    """Add a copper pour (default: whole outline). pad_connection: thermal_tht, thermal, solid or none."""
    return STATE.require().add_zone( net, layer, polygon, clearance, min_width, priority=priority,
                                     pad_connection=pad_connection )


@tool()
def refill_zones() -> dict:
    """Refill all copper zones."""
    return STATE.require().refill_zones()


@tool()
def autoroute( max_passes: int = 100, timeout_s: int = 900, clear_existing: bool = False ) -> dict:
    """Last resort: route the whole board with Freerouting (keeps existing tracks unless clear_existing)."""
    return STATE.require().autoroute( max_passes, timeout_s, clear_existing )


@tool( DESTRUCTIVE )
def delete_tracks( nets: list[str] | None = None, include_vias: bool = True ) -> dict:
    """Delete tracks (and vias) of the given nets, or all of them when no nets are given."""
    return STATE.require().delete_tracks( nets, include_vias )


# ====================================================================== visual feedback

@tool( READ_ONLY )
def render_schematic( page: int = 1, high_res: bool = False ) -> list[Image | str]:
    """Render one schematic page as a PNG (images are costly: render at milestones, not after every edit)."""
    pages = STATE.require().render_schematic( high_res )

    if not 1 <= page <= len( pages ):
        raise ToolError( f"page must be 1 to {len( pages )}" )

    out: list[Image | str] = [ Image( path=pages[page - 1] ) ]

    if len( pages ) > 1:
        out.append( f"page {page} of {len( pages )}" )

    return out


@tool( READ_ONLY )
def render_board( view: Literal["top", "bottom", "copper", "3d_top", "3d_bottom"] = "top",
                  high_res: bool = False ) -> Image:
    """Render the board as a PNG: a 2D layer view or a 3D view."""
    return Image( path=STATE.require().render_board( view, high_res ) )


# ====================================================================== manufacturing

@tool()
def export_fab_package( fab: Literal["jlcpcb", "pcbway", "generic"] = "jlcpcb", force: bool = False,
                        downgrade_to: Literal["10.0", "9.0"] | None = "10.0", include_step: bool = True ) -> dict:
    """After ERC/DRC pass, write Gerbers, drill, BOM, CPL, PDF, STEP and a downgraded copy to <project>/fab/."""
    return STATE.require().export_fab_package( fab, force, downgrade_to, include_step )


# ====================================================================== history

@tool( READ_ONLY )
def list_checkpoints() -> list[dict]:
    """Checkpoints taken before every edit (id, label, time)."""
    return STATE.require().checkpoints()


@tool( DESTRUCTIVE )
def undo( checkpoint: str | None = None ) -> dict:
    """Restore the project to the state before the last edit, or before the edit of a given checkpoint id."""
    return STATE.require().undo( checkpoint )


# ====================================================================== prompts and resources

@mcp.prompt( title="Design a PCB end to end" )
def design_pcb( requirements: str ) -> str:
    """Step-by-step instructions for designing a board from requirements to a fab package."""
    return f"""Design a printed circuit board for these requirements:

{requirements}

Work through these steps with the kicad tools, checking results at each step:
1. create_project in a new folder.
2. Pick parts: search_symbols / get_symbol_info for each function block; prefer parts with a default footprint.
   Check the footprint with search_footprints / get_footprint_info when it matters.
3. Place symbols with add_symbol, grouped by function, about 25 mm apart, on the 1.27 mm grid.
4. Wire with connect_pins: power rails with style='power' (GND, +3V3, +5V ...), signals with labels.
   Mark every intentionally unused pin with mark_no_connect.
5. annotate, then run_erc and fix every error (missing power flags: connect a PWR_FLAG symbol to the rail).
   render_schematic to check it looks sensible.
6. update_pcb_from_schematic, set_stackup, set_design_rules for the fab, set_netclass for power nets,
   set_board_outline sized to fit the parts (sum of courtyards x 2 is a good start).
7. Place connectors and mounting parts with place_footprint(locked=True) at the board edge, then
   auto_place(mode='optimize') for the rest; put decoupling capacitors next to their IC pins by hand.
   render_board to check.
8. Route critical nets yourself with route_connection (power with wider tracks, short direct high-speed paths),
   then route_nets(skip_nets=['GND']), add_zone GND on B.Cu and F.Cu, refill_zones, route_nets() for leftovers.
   Fix failures from their blocked_by reports (waypoints, layer change, shove). get_ratsnest must be empty.
   run_drc and fix every error.
9. export_fab_package and report the produced files.
"""


@mcp.resource( "kicad://docs/agent-guide", mime_type="text/markdown" )
def agent_guide() -> str:
    """Practical rules for driving KiCad through these tools."""
    return GUIDE_PATH.read_text( encoding="utf-8" )


@mcp.resource( "kicad://project/status", mime_type="application/json" )
def status_resource() -> str:
    """Status of the open project."""
    with STATE.lock:
        if STATE.design is None:
            return json.dumps( { "open": False } )

        return json.dumps( { "open": True } | STATE.design.status() )


# ====================================================================== entry point

def main( argv: list[str] | None = None ) -> None:
    parser = argparse.ArgumentParser( prog="kicad-mcp", description=__doc__ )
    parser.add_argument( "--http", type=int, metavar="PORT", help="serve streamable HTTP instead of stdio" )
    parser.add_argument( "--host", default="127.0.0.1", help="HTTP bind address" )
    parser.add_argument( "--project", help="open this project on start-up" )
    parser.add_argument( "--log-level", default="WARNING" )
    args = parser.parse_args( argv )

    logging.basicConfig( level=args.log_level.upper(), format="%(asctime)s %(name)s %(levelname)s %(message)s" )

    if args.project:
        STATE.open( ProjectFiles.from_path( pathlib.Path( args.project ).expanduser() ) )

    if args.http:
        mcp.run( "streamable-http", host=args.host, port=args.http )
    else:
        mcp.run( "stdio" )


if __name__ == "__main__":
    main()
