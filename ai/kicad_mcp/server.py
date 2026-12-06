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


def tool( annotations: ToolAnnotations = EDIT ):
    """Register a tool that runs serialized and turns domain failures into readable tool errors."""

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

        return mcp.tool( annotations=annotations )( run )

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
    """Full-text search of the schematic symbol libraries (name, description, keywords).

    Example queries: 'LDO 3.3V SOT-223', 'USB C receptacle', 'LED', 'resistor'.
    Returns lib_id values to pass to add_symbol.
    """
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
    """Place a library symbol on the schematic.

    *footprint* is 'Library:Footprint'; the symbol's default footprint is used when omitted. *fields* sets extra
    fields such as {"LCSC": "C6186", "MPN": "AMS1117-3.3"}. Returns the placed symbol with every pin's absolute
    position, exit direction and net, ready for connect_pins. Leave *reference* empty and call annotate later.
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
    """Connect pins to a named net. This is the reliable way to wire a schematic.

    *pins* are 'REF.PIN' strings using pin numbers or names, e.g. ["U1.3", "C1.1", "J1.VBUS"]. Each pin gets a
    short wire stub and a net label pointing away from the symbol, so nothing has to be routed by hand.
    style='power' places a power symbol (GND, +3V3, +5V, VCC ...) instead of a label; use it for supply rails.
    style='global' places global labels (needed only for multi-sheet designs).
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
def get_netlist() -> dict:
    """Current schematic connectivity: every net with its REF.PIN members, plus unconnected pins."""
    return STATE.require().netlist()


@tool( DESTRUCTIVE )
def delete_items( ids: list[str], document: Literal["schematic", "board"] = "schematic" ) -> dict:
    """Delete items by id (ids are returned by the tools that create items)."""
    return STATE.require().delete_items( ids, document )


# ====================================================================== verification

@tool( READ_ONLY )
def run_erc() -> dict:
    """Electrical rules check of the schematic. Returns error/warning counts and each violation with location."""
    return STATE.require().run_erc()


@tool()
def run_drc( schematic_parity: bool = True, refill_zones: bool = True ) -> dict:
    """Design rules check of the board (refills zones first). Also reports the number of unrouted connections."""
    return STATE.require().run_drc( schematic_parity, refill_zones )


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
    """Set board-wide minimum design rules, e.g. a fab's capabilities (JLCPCB: 0.127 clearance/track, 0.3 drill).

    min_thermal_spokes is the fewest thermal relief spokes a pad may have to a pour (KiCad default 2).
    """
    return STATE.require().set_design_rules( min_clearance, min_track_width, min_via_diameter, min_via_drill,
                                             min_annular_ring, copper_edge_clearance, min_hole_clearance,
                                             min_thermal_spokes )


@tool()
def set_custom_rule( name: str, condition: str, constraint: str, min: float | None = None,
                     opt: float | None = None, max: float | None = None, layer: str | None = None,
                     severity: str | None = None ) -> dict:
    """Add or replace (by name) a scoped custom DRC rule, written to the project's .kicad_dru file.

    Use it to relax or tighten one constraint for some items only, instead of changing the board-wide
    minimum. condition is a KiCad rule expression over items A and B, e.g.
    "A.Parent == 'J1' || B.Parent == 'J1'", "A.NetClass == 'Power'", "A.Type == 'Via'".
    constraint is a numeric constraint name: clearance, hole_clearance, hole_to_hole, edge_clearance,
    track_width, via_diameter, hole_size, annular_width, courtyard_clearance, silk_clearance,
    thermal_relief_gap, thermal_spoke_width, min_resolved_spokes, length, skew, diff_pair_gap ...
    Values are in mm, except counts (min_resolved_spokes, via_count). layer is optional: "outer", "inner"
    or a layer name. severity: error (default), warning, info or ignore.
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
def list_footprints() -> list[dict]:
    """Footprints on the board with position, rotation, side, lock state and pads with their nets."""
    return STATE.require().list_footprints()


@tool()
def place_footprint( reference: str, x: Mm, y: Mm, rotation: float | None = None,
                     side: Literal["top", "bottom"] | None = None, locked: bool | None = None ) -> dict:
    """Move a footprint to (x, y) (its anchor), optionally rotate it (degrees), flip it to a side or lock it."""
    return STATE.require().place_footprint( reference, x, y, rotation, side, locked )


@tool()
def auto_place( references: list[str] | None = None, mode: Literal["spread", "optimize"] = "optimize",
                gap_mm: Mm = 1.0 ) -> dict:
    """Place unlocked footprints automatically.

    mode='optimize' runs KiCad's placement optimizer inside the board outline (minimises ratsnest length);
    mode='spread' just packs them next to the board without overlaps. Lock hand-placed parts (connectors,
    mounting holes) with place_footprint(locked=True) first.
    """
    return STATE.require().auto_place( references, mode, None, gap_mm )


@tool( READ_ONLY )
def get_ratsnest( nets: list[str] | None = None, limit: int = 200 ) -> dict:
    """Unrouted connections (pad to pad, with positions and length) and the unrouted count per net."""
    return STATE.require().ratsnest( nets, limit )


# ====================================================================== routing

@tool()
def route_connection( start: str | Point, end: str | Point, layer: str | None = None,
                      waypoints: list[list[float | str]] | None = None, width: Mm | None = None,
                      via_diameter: Mm | None = None, via_drill: Mm | None = None, shove: bool = False,
                      allow_partial: bool = False, end_with_via: bool = False ) -> dict:
    """Route one connection with KiCad's interactive router. This is the main routing tool.

    *start*/*end* are pads ('U1.3', 'C4.1') or [x, y] points on existing copper of the same net (track, via).
    The router follows clearances and net-class widths and finds its own way around obstacles; you only steer it:
    *waypoints* are points it must pass through, as [x, y] or [x, y, 'B.Cu'] - a layer different from the current
    one puts a via there and continues on that layer. shove=True pushes other tracks aside instead of walking
    around them. When the end cannot be reached nothing is changed (unless allow_partial) and the result tells
    where it got stuck and what blocks it, so you can add a waypoint or a layer change and try again.
    end_with_via=True ends at the [x, y] *end* point with a through via instead of on copper there: use it to fan a
    pad out to a ground or power pour on the other layer.
    """
    return STATE.require().route_connection( start, end, layer, waypoints, width, via_diameter, via_drill, shove,
                                             allow_partial, end_with_via )


@tool()
def route_nets( nets: list[str] | None = None, skip_nets: list[str] | None = None, width: Mm | None = None,
                allow_vias: bool = True, shove: bool = True ) -> dict:
    """Route every unrouted connection (or those of *nets*) shortest-first with the interactive router.

    Each connection is tried directly, then on B.Cu, then shoving, then with sideways doglegs, then dropping to B.Cu
    through vias near both ends. A route only counts when the ratsnest shrinks. For a net with a pour, an island
    gets a stitching via and a pad that cannot reach the pour gets a fanout track to a via. Skip nets that a
    copper pour will connect (e.g. skip_nets=['GND'] with a GND zone) on the first pass. Returns what was
    routed and, for each failure, where it got stuck and what blocks it - route those with route_connection.
    Route critical nets (power, high-speed, sensitive analog) yourself first.
    """
    return STATE.require().route_nets( nets, skip_nets, width, allow_vias, shove )


@tool()
def add_track( net: str, points: list[Point], width: Mm = 0.25, layer: str = "F.Cu" ) -> dict:
    """Draw a copper track along the points on a copper layer (F.Cu, B.Cu, In1.Cu ...)."""
    return STATE.require().add_track( net, points, width, layer )


@tool()
def add_via( net: str, x: Mm, y: Mm, diameter: Mm | None = None, drill: Mm | None = None,
             search_radius: Mm = 0.0 ) -> dict:
    """Place a through via on a net, checked for clearance like the interactive router does.

    With search_radius > 0 the via moves to the nearest free spot within that distance (stitching vias). Sizes
    default to the net class.
    """
    return STATE.require().add_via( net, x, y, diameter, drill, search_radius )


@tool()
def add_zone( net: str, layer: str = "B.Cu", polygon: list[Point] | None = None, clearance: Mm = 0.3,
              min_width: Mm = 0.25, priority: int = 0, pad_connection: str = "thermal_tht" ) -> dict:
    """Add a copper pour (e.g. GND on B.Cu). Without a polygon it covers the whole board outline.

    pad_connection: 'thermal_tht' (thermal reliefs on through-hole pads, solid on SMD; default), 'thermal',
    'solid' or 'none'.
    """
    return STATE.require().add_zone( net, layer, polygon, clearance, min_width, priority=priority,
                                     pad_connection=pad_connection )


@tool()
def refill_zones() -> dict:
    """Refill all copper zones."""
    return STATE.require().refill_zones()


@tool()
def autoroute( max_passes: int = 100, timeout_s: int = 900, clear_existing: bool = False ) -> dict:
    """Route the whole board with the Freerouting autorouter (an external batch router) and import the result.

    Useful for simple boards or as a last resort; prefer route_connection / route_nets, which keep you in control.
    Existing tracks are kept (and treated as fixed) unless clear_existing=True. Run run_drc afterwards.
    """
    return STATE.require().autoroute( max_passes, timeout_s, clear_existing )


@tool( DESTRUCTIVE )
def delete_tracks( nets: list[str] | None = None, include_vias: bool = True ) -> dict:
    """Delete tracks (and vias) of the given nets, or all of them when no nets are given."""
    return STATE.require().delete_tracks( nets, include_vias )


# ====================================================================== visual feedback

@tool( READ_ONLY )
def render_schematic() -> list[Image]:
    """Render the schematic pages as PNG images to check the drawing visually."""
    return [ Image( path=p ) for p in STATE.require().render_schematic() ]


@tool( READ_ONLY )
def render_board( view: Literal["top", "bottom", "copper", "3d_top", "3d_bottom"] = "top" ) -> Image:
    """Render the board as a PNG: a 2D layer view or a 3D view."""
    return Image( path=STATE.require().render_board( view ) )


# ====================================================================== manufacturing

@tool()
def export_fab_package( fab: Literal["jlcpcb", "pcbway", "generic"] = "jlcpcb", force: bool = False,
                        downgrade_to: Literal["10.0", "9.0"] | None = "10.0", include_step: bool = True ) -> dict:
    """Produce everything a board house needs, after ERC and DRC pass.

    Writes Gerbers and drill files (zipped), BOM, pick-and-place (CPL) in the fab's format, schematic PDF,
    STEP model, and a copy of the project downgraded to an older KiCad version, into <project>/fab/<timestamp>/.
    Refuses when ERC/DRC have errors or connections are unrouted, unless force=True.
    """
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
