# This program source code file is part of KiCad, a free EDA CAD application.
#
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU General Public License as published by the
# Free Software Foundation, either version 3 of the License, or (at your
# option) any later version.

"""Task-level design operations on one KiCad project.

This is the engine behind the MCP tools: plain Python methods with millimetre units and
JSON-friendly return values.  Every mutation goes through :class:`kicad_mcp.safety.Guard`.
"""

from __future__ import annotations

import csv
import io
import json
import pathlib
import re
import shutil
import tempfile
import time
import zipfile

from google.protobuf.message import Message

from kicad_mcp import runners
from kicad_mcp.client import ApiError
from kicad_mcp.libindex import LibraryIndex
from kicad_mcp.safety import Guard
from kicad_mcp.session import STATE_DIR, KiCadSession, ProjectFiles

from kicad_mcp._proto.board import board_ai_commands_pb2 as bai
from kicad_mcp._proto.board import board_commands_pb2 as bcmd
from kicad_mcp._proto.board import board_jobs_pb2 as bjobs
from kicad_mcp._proto.board import board_pb2
from kicad_mcp._proto.board import board_rules_pb2 as brules
from kicad_mcp._proto.board import board_tasks_pb2 as btasks
from kicad_mcp._proto.board import board_types_pb2 as btypes
from kicad_mcp._proto.common.commands import annotation_commands_pb2 as anno
from kicad_mcp._proto.common.commands import editor_commands_pb2 as ecmd
from kicad_mcp._proto.common.commands import library_commands_pb2 as lcmd
from kicad_mcp._proto.common.commands import project_commands_pb2 as pcmd
from kicad_mcp._proto.common.types import base_types_pb2 as types
from kicad_mcp._proto.common.types import enums_pb2 as enums
from kicad_mcp._proto.common.types import jobs_pb2 as jobs
from kicad_mcp._proto.common.types import project_settings_pb2 as psettings
from kicad_mcp._proto.schematic import schematic_ai_commands_pb2 as sai
from kicad_mcp._proto.schematic import schematic_commands_pb2 as scmd
from kicad_mcp._proto.schematic import schematic_tasks_pb2 as stasks
from kicad_mcp._proto.schematic import schematic_types_pb2 as stypes

NM_PER_MM = 1_000_000
SCH_GRID_MM = 1.27

# Image size drives its token cost (about width x height / 750, capped near 1.15 megapixels). An A4 page at
# 100 dpi is just under the cap and still readable; high_res renders pay the full price.
SCH_RENDER_DPI = 100
RENDER_3D_SIZE = ( 1000, 750 )

# Minimal project file; KiCad fills in every default it needs when it loads the project
PROJECT_TEMPLATE = {
    "board": { "design_settings": { "defaults": {}, "rules": {} } },
    "meta": { "filename": "", "version": 3 },
    "net_settings": {
        "classes": [ { "name": "Default", "clearance": 0.2, "track_width": 0.25, "via_diameter": 0.6,
                       "via_drill": 0.3, "priority": 2147483647, "schematic_color": "rgba(0, 0, 0, 0.000)",
                       "pcb_color": "rgba(0, 0, 0, 0.000)", "wire_width": 6, "bus_width": 12,
                       "line_style": 0, "microvia_diameter": 0.3, "microvia_drill": 0.1,
                       "diff_pair_gap": 0.25, "diff_pair_width": 0.2, "diff_pair_via_gap": 0.25 } ],
        "meta": { "version": 4 },
    },
}

# Layers exported for a standard two-or-more layer board
OUTER_FAB_LAYERS = [ "F.Cu", "B.Cu", "F.Paste", "B.Paste", "F.Silkscreen", "B.Silkscreen", "F.Mask", "B.Mask",
                     "Edge.Cuts" ]


def mm( value_nm: int ) -> float:
    return round( value_nm / NM_PER_MM, 4 )


def nm( value_mm: float ) -> int:
    return int( round( value_mm * NM_PER_MM ) )


def snap( value_mm: float, grid: float = SCH_GRID_MM ) -> float:
    return round( round( value_mm / grid ) * grid, 4 )


def vec( x_mm: float, y_mm: float ) -> types.Vector2:
    return types.Vector2( x_nm=nm( x_mm ), y_nm=nm( y_mm ) )


def pt( v: types.Vector2 ) -> list[float]:
    return [ mm( v.x_nm ), mm( v.y_nm ) ]


def sexpr_str( text: str ) -> str:
    return '"' + text.replace( "\\", "\\\\" ).replace( '"', '\\"' ) + '"'


def parse_pin_ref( ref: str ) -> tuple[str, str]:
    """'U1.3' or 'U1:VIN' -> ('U1', '3')."""
    m = re.match( r"^([^.:\s]+)[.:](.+)$", ref.strip() )

    if not m:
        raise ValueError( f"pin reference '{ref}' must look like U1.3 or U1.VIN" )

    return m.group( 1 ), m.group( 2 )


LAYER_NAMES = {
    "F.Cu": btypes.BL_F_Cu, "B.Cu": btypes.BL_B_Cu,
    **{ f"In{i}.Cu": getattr( btypes, f"BL_In{i}_Cu" ) for i in range( 1, 31 ) },
}


class DesignError( RuntimeError ):
    pass


class Design:
    """All operations on one open project."""

    def __init__( self, project: ProjectFiles, libindex: LibraryIndex, cli: str | None = None ):
        self.project = project
        self.session = KiCadSession( project ) if cli is None else KiCadSession( project, cli=cli )
        self.guard = Guard( self.session )
        self.lib = libindex
        self.kicli = runners.KiCadCli( self.session.cli )
        self.work = project.directory / STATE_DIR

    # ================================================================== project

    @staticmethod
    def create_project_files( directory: pathlib.Path, name: str ) -> ProjectFiles:
        directory.mkdir( parents=True, exist_ok=True )
        files = ProjectFiles( directory.resolve(), name )

        if files.pro.exists():
            raise DesignError( f"{files.pro} already exists" )

        template = json.loads( json.dumps( PROJECT_TEMPLATE ) )
        template["meta"]["filename"] = files.pro.name
        files.pro.write_text( json.dumps( template, indent=2 ) )
        return files

    def open( self ) -> dict:
        self.session.start()
        return self.status()

    def close( self ) -> None:
        self.session.stop()

    @property
    def client( self ):
        return self.session.ensure()

    @property
    def sch( self ) -> types.DocumentSpecifier:
        self.session.ensure()
        return self.session.sch_doc

    @property
    def pcb( self ) -> types.DocumentSpecifier:
        self.session.ensure()
        return self.session.pcb_doc

    def call( self, msg: Message, resp_type=None, timeout_ms: int | None = None ):
        return self.client.call( msg, resp_type, timeout_ms=timeout_ms )

    def status( self ) -> dict:
        symbols = self.list_symbols()
        footprints = self.list_footprints( include_pads=False ) if self.project.pcb.exists() else []

        return {
            "project": str( self.project.pro ),
            "schematic": str( self.project.sch ),
            "board": str( self.project.pcb ),
            "symbol_count": len( symbols ),
            "unannotated": [ s["reference"] for s in symbols if s["reference"].endswith( "?" ) ],
            "footprint_count": len( footprints ),
            "checkpoints": len( self.guard.checkpoints() ),
        }

    # ================================================================== generic items

    def _get_items( self, doc, kinds: list[int] ) -> list:
        req = ecmd.GetItems( types=kinds )
        req.header.document.CopyFrom( doc )
        return list( self.call( req, ecmd.GetItemsResponse ).items )

    def _get_by_id( self, doc, ids: list[str] ) -> list:
        req = ecmd.GetItemsById( items=[ types.KIID( value=i ) for i in ids ] )
        req.header.document.CopyFrom( doc )
        return list( self.call( req, ecmd.GetItemsResponse ).items )

    def _create( self, doc, messages: list[Message] ) -> list[str]:
        req = ecmd.CreateItems()
        req.header.document.CopyFrom( doc )

        for m in messages:
            req.items.add().Pack( m )

        resp = self.call( req, ecmd.CreateItemsResponse )
        ids = []

        for r in resp.created_items:
            if r.status.code != ecmd.ISC_OK:
                raise DesignError( f"item creation failed: {ecmd.ItemStatusCode.Name( r.status.code )} "
                                   f"{r.status.error_message}" )

            ids.append( _any_id( r.item ) )

        return ids

    def _update( self, doc, messages: list[Message] ) -> None:
        req = ecmd.UpdateItems()
        req.header.document.CopyFrom( doc )

        for m in messages:
            req.items.add().Pack( m )

        resp = self.call( req, ecmd.UpdateItemsResponse )

        for r in resp.updated_items:
            if r.status.code != ecmd.ISC_OK:
                raise DesignError( f"item update failed: {ecmd.ItemStatusCode.Name( r.status.code )} "
                                   f"{r.status.error_message}" )

    def _delete( self, doc, ids: list[str] ) -> int:
        if not ids:
            return 0

        req = ecmd.DeleteItems( item_ids=[ types.KIID( value=i ) for i in ids ] )
        req.header.document.CopyFrom( doc )
        resp = self.call( req, ecmd.DeleteItemsResponse )
        return sum( 1 for d in resp.deleted_items if d.status == ecmd.IDS_OK )

    def delete_items( self, ids: list[str], document: str = "schematic" ) -> dict:
        doc = self.sch if document == "schematic" else self.pcb

        with self.guard.edit( f"delete {len( ids )} item(s)", doc ):
            count = self._delete( doc, ids )

        return { "deleted": count }

    # ================================================================== libraries

    def search_symbols( self, query: str, limit: int = 15, library: str | None = None ) -> list[dict]:
        return self.lib.search_symbols( query, limit, library )

    def search_footprints( self, query: str, limit: int = 15, pads: int | None = None,
                           smd: bool | None = None, library: str | None = None ) -> list[dict]:
        return self.lib.search_footprints( query, limit, pads, smd, library )

    # ================================================================== schematic

    def symbol_pins( self, references: list[str] | None = None, ids: list[str] | None = None ) -> list[dict]:
        req = sai.GetSymbolPins( references=references or [], symbols=[ types.KIID( value=i ) for i in ids or [] ] )
        req.schematic.CopyFrom( self.sch )
        resp = self.call( req, sai.GetSymbolPinsResponse )
        out = []

        for s in resp.symbols:
            out.append( {
                "id": s.symbol.value,
                "reference": s.reference,
                "value": s.value,
                "footprint": s.footprint,
                "lib_id": f"{s.lib_id.library_nickname}:{s.lib_id.entry_name}",
                "unit": s.unit,
                "bbox_mm": { "x": mm( s.body_bbox.position.x_nm ), "y": mm( s.body_bbox.position.y_nm ),
                             "w": mm( s.body_bbox.size.x_nm ), "h": mm( s.body_bbox.size.y_nm ) },
                # Names equal to the number (or '~') and hidden=false carry no information: leave them out
                "pins": [ { "number": p.number,
                            "name": p.name if p.name not in ( "~", "", p.number ) else None,
                            "at": pt( p.position ),
                            "exit": sai.PinExitDirection.Name( p.exit_direction )[4:].lower(),
                            "type": types.ElectricalPinType.Name( p.electrical_type )[4:].lower(),
                            "net": p.net or None, "hidden": True if p.hidden else None } for p in s.pins ],
            } )

        return out

    def list_symbols( self ) -> list[dict]:
        return [ { k: s[k] for k in ( "reference", "value", "footprint", "lib_id", "unit", "id" ) }
                 | { "unconnected_pins": [ p["number"] for p in s["pins"] if not p["net"] ] }
                 for s in self.symbol_pins() if not s["reference"].startswith( "#" ) ]

    def add_symbol( self, lib_id: str, x: float, y: float, rotation: int = 0, reference: str | None = None,
                    value: str | None = None, footprint: str | None = None, unit: int = 1,
                    fields: dict[str, str] | None = None, mirror: str | None = None ) -> dict:
        if ":" not in lib_id:
            raise DesignError( "lib_id must be 'Library:Symbol', e.g. Device:R" )

        lib, name = lib_id.split( ":", 1 )

        # Use the library's default footprint when none is given
        if footprint is None:
            try:
                footprint = self.lib.symbol_info( lib_id ).get( "default_footprint" ) or None
            except KeyError:
                footprint = None

        orient = { 0: stypes.SSO_0, 90: stypes.SSO_90, 180: stypes.SSO_180, 270: stypes.SSO_270 }.get(
                int( rotation ) % 360 )

        if orient is None:
            raise DesignError( "rotation must be 0, 90, 180 or 270" )

        req = scmd.PlaceSymbolFromLibrary(
                lib_id=types.LibraryIdentifier( library_nickname=lib, entry_name=name ),
                position=vec( snap( x ), snap( y ) ), orientation=orient )
        req.header.document.CopyFrom( self.sch )

        if unit != 1:
            req.unit.unit = unit

        if reference:
            req.reference = reference

        # Reading the new symbol back needs it on the schematic, so no API commit is held open
        with self.guard.edit( f"add symbol {lib_id}", self.sch, commit=False ):
            resp = self.call( req, lcmd.PlaceFromLibraryResponse )
            sid = _any_id( resp.item )

            if value or footprint or fields or mirror:
                self._set_symbol_fields( sid, value=value, footprint=footprint, fields=fields, mirror=mirror )

        pins = self.symbol_pins( ids=[ sid ] )
        return pins[0] if pins else { "id": sid }

    def _symbol_by_ref( self, reference: str ) -> stypes.SchematicSymbolInstance:
        for s in self.symbol_pins( references=[ reference ] ):
            items = self._get_by_id( self.sch, [ s["id"] ] )

            if items:
                inst = stypes.SchematicSymbolInstance()
                items[0].Unpack( inst )
                return inst

        raise DesignError( f"no symbol with reference {reference}" )

    def _set_symbol_fields( self, symbol_id: str, value=None, footprint=None, fields=None, mirror=None,
                            position=None, rotation=None, reference=None ) -> None:
        items = self._get_by_id( self.sch, [ symbol_id ] )

        if not items:
            raise DesignError( f"symbol {symbol_id} not found" )

        inst = stypes.SchematicSymbolInstance()
        items[0].Unpack( inst )

        if value is not None:
            inst.value_field.text.text = value

        if footprint is not None:
            inst.footprint_field.text.text = footprint

        if reference is not None:
            inst.reference_field.text.text = reference

        for key, text in ( fields or {} ).items():
            for f in inst.user_fields:
                if f.name == key:
                    f.text.text = text
                    break
            else:
                nf = inst.user_fields.add( name=key, visible=False )
                nf.text.text = text
                nf.text.position.CopyFrom( inst.position )

        if mirror is not None:
            inst.transform.mirror_x = mirror == "x"
            inst.transform.mirror_y = mirror == "y"

        if rotation is not None:
            inst.transform.orientation = { 0: stypes.SSO_0, 90: stypes.SSO_90, 180: stypes.SSO_180,
                                           270: stypes.SSO_270 }[int( rotation ) % 360]

        if position is not None:
            inst.position.CopyFrom( vec( snap( position[0] ), snap( position[1] ) ) )

        self._update( self.sch, [ inst ] )

    def edit_symbol( self, reference: str, value: str | None = None, footprint: str | None = None,
                     fields: dict[str, str] | None = None, x: float | None = None, y: float | None = None,
                     rotation: int | None = None, new_reference: str | None = None ) -> dict:
        inst = self._symbol_by_ref( reference )
        position = ( x, y ) if x is not None and y is not None else None

        with self.guard.edit( f"edit symbol {reference}", self.sch ):
            self._set_symbol_fields( inst.id.value, value=value, footprint=footprint, fields=fields,
                                     position=position, rotation=rotation, reference=new_reference )

        return self.symbol_pins( ids=[ inst.id.value ] )[0]

    def connect( self, net: str, pins: list[str], style: str = "label", stub_mm: float = 2.54 ) -> dict:
        styles = { "label": sai.PCS_LOCAL_LABEL, "global": sai.PCS_GLOBAL_LABEL, "power": sai.PCS_POWER_SYMBOL,
                   "no_connect": sai.PCS_NO_CONNECT }

        if style not in styles:
            raise DesignError( f"style must be one of {sorted( styles )}" )

        req = sai.ConnectPinsToNet( net=net, style=styles[style] )
        req.header.document.CopyFrom( self.sch )
        req.stub_length.value_nm = nm( stub_mm )

        for p in pins:
            ref, pin = parse_pin_ref( p )
            req.pins.add( reference=ref, pin=pin )

        with self.guard.edit( f"connect {net}", self.sch ):
            resp = self.call( req, sai.ConnectPinsToNetResponse )
            failures = [ f"{r.pin.reference}.{r.pin.pin}: {r.error}" for r in resp.results if not r.ok ]

            if failures:
                raise DesignError( "; ".join( failures ) )

        return { "net": net, "connected": [ f"{r.pin.reference}.{r.pin.pin}" for r in resp.results ] }

    def no_connect( self, pins: list[str] ) -> dict:
        return self.connect( "", pins, style="no_connect" )

    def add_wire( self, points: list[list[float]] ) -> dict:
        if len( points ) < 2:
            raise DesignError( "a wire needs at least two points" )

        lines = []

        for a, b in zip( points, points[1:] ):
            line = stypes.SchematicLine( type=stypes.SLT_WIRE )
            line.start.CopyFrom( vec( snap( a[0] ), snap( a[1] ) ) )
            line.end.CopyFrom( vec( snap( b[0] ), snap( b[1] ) ) )
            lines.append( line )

        with self.guard.edit( "add wire", self.sch ):
            ids = self._create( self.sch, lines )

        return { "ids": ids }

    def add_label( self, net: str, x: float, y: float, kind: str = "local", direction: str = "right" ) -> dict:
        spin = { "left": stypes.SLSS_LEFT, "right": stypes.SLSS_RIGHT, "up": stypes.SLSS_UP,
                 "down": stypes.SLSS_BOTTOM }[direction]

        if kind == "global":
            label = stypes.GlobalLabel( spin_style=spin, shape=stypes.SLSH_BIDI )
        else:
            label = stypes.LocalLabel( spin_style=spin )

        label.position.CopyFrom( vec( snap( x ), snap( y ) ) )
        label.text.text = net
        label.text.position.CopyFrom( label.position )

        with self.guard.edit( f"add label {net}", self.sch ):
            ids = self._create( self.sch, [ label ] )

        return { "id": ids[0] }

    def annotate( self, reset: bool = False ) -> dict:
        req = sai.AnnotateSchematic( reset_existing=reset, order=sai.AO_BY_X )
        req.schematic.CopyFrom( self.sch )

        with self.guard.edit( "annotate", self.sch ):
            resp = self.call( req, sai.AnnotateSchematicResponse )

        return { "changes": [ { "id": c.id.value, "old": c.old_reference, "new": c.new_reference }
                              for c in resp.changes ],
                 "errors": resp.error_count, "report": resp.report }

    def cleanup_wiring( self ) -> dict:
        req = sai.CleanupSchematicWiring()
        req.schematic.CopyFrom( self.sch )

        with self.guard.edit( "cleanup wiring", self.sch ):
            resp = self.call( req, sai.CleanupSchematicWiringResponse )

        return { "junctions_added": resp.junctions_added, "wires_split": resp.wires_split }

    def netlist( self, only: list[str] | None = None ) -> dict:
        nets: dict[str, list[str]] = {}
        unconnected = []

        for s in self.symbol_pins():
            if s["reference"].startswith( "#" ):
                continue

            for p in s["pins"]:
                key = f"{s['reference']}.{p['number']}"

                if p["net"]:
                    nets.setdefault( p["net"], [] ).append( key )
                else:
                    unconnected.append( key )

        if only:
            return { "nets": { n: nets.get( n, [] ) for n in only } }

        return { "nets": dict( sorted( nets.items() ) ), "unconnected_pins": unconnected }

    # ================================================================== verification

    def run_erc( self, detail: str = "full", type: str | None = None ) -> dict:
        start = stasks.StartErcTask()
        start.document.CopyFrom( self.sch )
        token = self.call( start, self._task_start_type() ).token
        status = self.client.wait_task( token )

        if status.error_message:
            raise DesignError( f"ERC failed: {status.error_message}" )

        result = self.call( stasks.GetErcTaskResult( token=token ), stasks.ErcTaskResult )
        names = self._id_names()
        violations = []

        for v in result.violations:
            if v.excluded:
                continue

            violations.append( { "severity": types.RuleSeverity.Name( v.severity )[3:].lower(),
                                 "type": _enum_name( v, "error_type" ), "message": v.description,
                                 "at_mm": pt( v.position ),
                                 "items": [ names.get( i.value, i.value ) for i in v.items ] } )

        return _summarize( violations, detail, type )

    def _task_start_type( self ):
        from kicad_mcp._proto.common import tasks_pb2
        return tasks_pb2.StartTaskResponse

    def _id_names( self ) -> dict[str, str]:
        """Map symbol and pin ids to readable names for violation reports."""
        names = {}

        try:
            for s in self.symbol_pins():
                names[s["id"]] = s["reference"]
        except ApiError:
            pass

        return names

    def run_drc( self, schematic_parity: bool = True, refill_zones: bool = True, detail: str = "full",
                 type: str | None = None ) -> dict:
        if refill_zones:
            self.refill_zones()

        start = btasks.StartDrcTask( test_schematic_parity=schematic_parity, require_zones_filled=False )
        start.board.CopyFrom( self.pcb )
        token = self.call( start, self._task_start_type() ).token
        status = self.client.wait_task( token )

        if status.error_message:
            raise DesignError( f"DRC failed: {status.error_message}" )

        result = self.call( btasks.GetDrcTaskResult( token=token ), btasks.DrcTaskResult )
        refs = self._footprint_names()
        violations = []

        for v in result.violations:
            if v.excluded:
                continue

            violations.append( { "severity": types.RuleSeverity.Name( v.severity )[3:].lower(),
                                 "type": _enum_name( v, "error_type" ), "message": v.description,
                                 "rule": v.violating_rule or None, "at_mm": pt( v.position ),
                                 "items": [ refs.get( i.value, i.value ) for i in v.items ] } )

        out = _summarize( violations, detail, type )
        out["unrouted"] = self.ratsnest( limit=0 )["total_unrouted"]
        return out

    def _footprint_names( self ) -> dict[str, str]:
        names = {}

        for any_item in self._get_items( self.pcb, [ enums.KOT_PCB_FOOTPRINT ] ):
            fp = btypes.FootprintInstance()
            any_item.Unpack( fp )
            ref = fp.reference_field.text.text.text
            names[fp.id.value] = ref

            for item in fp.definition.items:
                if item.Is( btypes.Pad.DESCRIPTOR ):
                    pad = btypes.Pad()
                    item.Unpack( pad )
                    names[pad.id.value] = f"{ref}.{pad.number}"

        return names

    # ================================================================== schematic -> board

    def update_pcb( self, delete_extra: bool = True, dry_run: bool = False ) -> dict:
        settings = anno.ForwardAnnotationSettings( match_mode=anno.AMM_UUID, dry_run=dry_run,
                                                   delete_extra_footprints=delete_extra, update_footprints=True,
                                                   update_fields=True, transfer_groups=False )
        req = anno.UpdateBoardFromSchematic( settings=settings )
        req.board.CopyFrom( self.pcb )
        req.schematic.CopyFrom( self.sch )

        with self.guard.edit( "update PCB from schematic", None, commit=False ):
            resp = self.call( req, anno.ForwardAnnotationResponse, timeout_ms=600_000 )

        # The full report lists every footprint and field it touched; only problems need the agent's attention
        problems = [ line for line in resp.report.splitlines()
                     if re.search( r"error|warning|not found|missing|cannot|failed", line, re.IGNORECASE ) ]

        return { "errors": resp.error_count, "warnings": resp.warning_count,
                 "new_footprints": resp.new_footprint_count, "changes": len( resp.report.splitlines() ),
                 "report": "\n".join( problems )[-3000:] }

    # ================================================================== board setup

    def set_board_outline( self, width: float | None = None, height: float | None = None, x: float = 0,
                           y: float = 0, corner_radius: float = 0,
                           polygon: list[list[float]] | None = None ) -> dict:
        # Remove the old outline first
        old = []

        for any_item in self._get_items( self.pcb, [ enums.KOT_PCB_SHAPE ] ):
            shape = btypes.BoardGraphicShape()
            any_item.Unpack( shape )

            if shape.layer == btypes.BL_Edge_Cuts:
                old.append( shape.id.value )

        width_line = 0.1

        if polygon:
            pts = " ".join( f"(xy {p[0]} {p[1]})" for p in polygon )
            items = f'(gr_poly (pts {pts}) (stroke (width {width_line}) (type solid)) (fill no) (layer "Edge.Cuts"))'
        elif width and height:
            items = ( f'(gr_rect (start {x} {y}) (end {x + width} {y + height}) (stroke (width {width_line}) '
                      f'(type solid)) (fill no) (layer "Edge.Cuts")'
                      + ( f" (radius {corner_radius})" if corner_radius else "" ) + ")" )
        else:
            raise DesignError( "give width and height, or a polygon" )

        with self.guard.edit( "set board outline", self.pcb ):
            self._delete( self.pcb, old )
            self._paste( items )

        return { "outline": polygon or [ [ x, y ], [ x + width, y + height ] ], "replaced": len( old ) }

    def _paste( self, items_sexpr: str ) -> list[str]:
        text = f'(kicad_pcb (version 20250513) (generator "kicad_mcp") {items_sexpr})'
        req = ecmd.ParseAndCreateItemsFromString( contents=text )
        req.document.CopyFrom( self.pcb )
        resp = self.call( req, ecmd.CreateItemsResponse )
        return [ _any_id( r.item ) for r in resp.created_items ]

    def set_stackup( self, copper_layers: int = 2, thickness_mm: float = 1.6 ) -> dict:
        req = bai.SetBoardStackupBasic( copper_layer_count=copper_layers )
        req.board.CopyFrom( self.pcb )
        req.board_thickness.value_nm = nm( thickness_mm )

        with self.guard.edit( "set stackup", None, commit=False ):
            resp = self.call( req, bai.SetBoardStackupBasicResponse )

        return { "copper_layers": resp.copper_layer_count, "thickness_mm": mm( resp.board_thickness.value_nm ) }

    def set_design_rules( self, min_clearance: float | None = None, min_track_width: float | None = None,
                          min_via_diameter: float | None = None, min_via_drill: float | None = None,
                          min_annular_ring: float | None = None, copper_edge_clearance: float | None = None,
                          min_hole_clearance: float | None = None, min_thermal_spokes: int | None = None ) -> dict:
        get = bcmd.GetBoardDesignRules()
        get.board.CopyFrom( self.pcb )
        rules = self.call( get, bcmd.BoardDesignRulesResponse ).rules
        c = rules.constraints

        for field, value in ( ( "min_clearance", min_clearance ), ( "min_track_width", min_track_width ),
                              ( "min_via_size", min_via_diameter ), ( "min_through_drill", min_via_drill ),
                              ( "min_via_annular_width", min_annular_ring ),
                              ( "copper_edge_clearance", copper_edge_clearance ),
                              ( "hole_clearance", min_hole_clearance ) ):
            if value is not None:
                getattr( c, field ).value_nm = nm( value )

        if min_thermal_spokes is not None:
            c.min_resolved_spokes = min_thermal_spokes

        req = bcmd.SetBoardDesignRules( rules=rules )
        req.board.CopyFrom( self.pcb )

        with self.guard.edit( "set design rules", None, commit=False ):
            out = self.call( req, bcmd.BoardDesignRulesResponse ).rules.constraints

        result = { f.name: mm( getattr( out, f.name ).value_nm ) for f in out.DESCRIPTOR.fields
                   if f.message_type is not None and f.message_type.name == "Distance" }
        result["min_thermal_spokes"] = out.min_resolved_spokes
        return result

    # Constraints whose value is a count or ratio rather than a distance in mm
    UNITLESS_CONSTRAINTS = { "min_resolved_spokes", "via_count", "microvia_stack_depth", "hole_aspect_ratio",
                             "track_angle" }

    def list_custom_rules( self ) -> dict:
        get = bcmd.GetCustomDesignRules()
        get.board.CopyFrom( self.pcb )
        resp = self.call( get, bcmd.CustomRulesResponse )
        return { "status": _enum_name( resp, "status" ), "error": resp.error_text,
                 "rules": [ self._rule_dict( r ) for r in resp.rules ] }

    def _rule_dict( self, rule ) -> dict:
        out = { "name": rule.name, "condition": rule.condition, "severity": _enum_name( rule, "severity" ),
                "constraints": [] }

        if rule.HasField( "single_layer" ):
            out["layer"] = _enum_name( rule, "single_layer" )
        elif rule.HasField( "layer_mode" ):
            out["layer"] = _enum_name( rule, "layer_mode" )

        for c in rule.constraints:
            kind = _enum_name( c, "type" )
            entry = { "type": kind }

            if c.HasField( "numeric" ):
                scale = ( lambda v: v ) if kind in self.UNITLESS_CONSTRAINTS else mm

                for bound in ( "min", "opt", "max" ):
                    if c.numeric.HasField( bound ):
                        entry[bound] = scale( getattr( c.numeric, bound ) )

            out["constraints"].append( entry )

        return out

    def set_custom_rule( self, name: str, condition: str, constraint: str, min: float | None = None,
                         opt: float | None = None, max: float | None = None, layer: str | None = None,
                         severity: str | None = None ) -> dict:
        """Add or replace (by name) one custom DRC rule with a single numeric constraint."""
        kind = constraint.strip().lower()
        type_value = brules.CustomRuleConstraintType.DESCRIPTOR.values_by_name.get( "CRCT_" + kind.upper() )

        if type_value is None or kind in ( "unknown", "disallow", "zone_connection", "assertion",
                                           "net_chain_return_path" ):
            raise DesignError( f"unsupported constraint {constraint}; use a numeric one such as clearance, "
                               "hole_clearance, track_width, via_diameter, hole_size, edge_clearance, "
                               "min_resolved_spokes" )

        if min is None and opt is None and max is None:
            raise DesignError( "give at least one of min, opt or max" )

        rule = brules.CustomRule( name=name, condition=condition )
        c = rule.constraints.add( type=type_value.number )
        scale = ( lambda v: int( round( v ) ) ) if kind in self.UNITLESS_CONSTRAINTS else nm

        for bound, value in ( ( "min", min ), ( "opt", opt ), ( "max", max ) ):
            if value is not None:
                setattr( c.numeric, bound, scale( value ) )

        if layer:
            if layer.lower() in ( "outer", "inner" ):
                rule.layer_mode = brules.CRLM_OUTER if layer.lower() == "outer" else brules.CRLM_INNER
            else:
                rule.single_layer = _layer( layer )

        if severity:
            sev = types.RuleSeverity.DESCRIPTOR.values_by_name.get( "RS_" + severity.upper() )

            if sev is None:
                raise DesignError( "severity must be error, warning, info or ignore" )

            rule.severity = sev.number
        else:
            rule.severity = types.RS_ERROR

        get = bcmd.GetCustomDesignRules()
        get.board.CopyFrom( self.pcb )
        current = self.call( get, bcmd.CustomRulesResponse )

        if current.status == bcmd.CRS_INVALID:
            raise DesignError( f"the board's custom rules file does not parse: {current.error_text}" )

        req = bcmd.SetCustomDesignRules()
        req.board.CopyFrom( self.pcb )
        req.rules.extend( [ r for r in current.rules if r.name != name ] )
        req.rules.append( rule )

        with self.guard.edit( f"custom rule {name}", None, commit=False ):
            resp = self.call( req, bcmd.CustomRulesResponse )

            if resp.status == bcmd.CRS_INVALID:
                raise DesignError( f"rule rejected: {resp.error_text}" )

        return { "rules": [ self._rule_dict( r ) for r in resp.rules ] }

    def remove_custom_rule( self, name: str ) -> dict:
        get = bcmd.GetCustomDesignRules()
        get.board.CopyFrom( self.pcb )
        current = self.call( get, bcmd.CustomRulesResponse )
        keep = [ r for r in current.rules if r.name != name ]

        if len( keep ) == len( current.rules ):
            raise DesignError( f"no custom rule named {name}" )

        req = bcmd.SetCustomDesignRules()
        req.board.CopyFrom( self.pcb )
        req.rules.extend( keep )

        with self.guard.edit( f"remove custom rule {name}", None, commit=False ):
            resp = self.call( req, bcmd.CustomRulesResponse )

        return { "rules": [ self._rule_dict( r ) for r in resp.rules ] }

    def set_netclass( self, name: str, nets: list[str] | None = None, clearance: float | None = None,
                      track_width: float | None = None, via_diameter: float | None = None,
                      via_drill: float | None = None ) -> dict:
        nc = psettings.NetClass( name=name, type=psettings.NCT_EXPLICIT )

        if clearance is not None:
            nc.board.clearance.value_nm = nm( clearance )

        if track_width is not None:
            nc.board.track_width.value_nm = nm( track_width )

        if via_diameter is not None and via_drill is not None:
            stack = nc.board.via_stack
            stack.type = btypes.PST_NORMAL
            layer = stack.copper_layers.add( layer=btypes.BL_F_Cu, shape=btypes.PSS_CIRCLE )
            layer.size.x_nm = layer.size.y_nm = nm( via_diameter )
            stack.drill.diameter.x_nm = stack.drill.diameter.y_nm = nm( via_drill )
            stack.drill.shape = btypes.DS_CIRCLE

        project = self.pcb.project
        req = pcmd.SetNetClasses( net_classes=[ nc ], merge_mode=types.MMM_MERGE )
        req.project.CopyFrom( project )

        with self.guard.edit( f"netclass {name}", None, commit=False ):
            self.call( req )

            if nets:
                assign = pcmd.SetNetClassAssignments( merge_mode=types.MMM_MERGE )
                assign.project.CopyFrom( project )

                for n in nets:
                    assign.assignments.add( net=n, netclasses=[ name ] )

                self.call( assign )

        return { "netclass": name, "nets": nets or [] }

    # ================================================================== placement

    def list_footprints( self, references: list[str] | None = None, include_pads: bool = True ) -> list[dict]:
        out = []
        wanted = set( references or [] )

        for any_item in self._get_items( self.pcb, [ enums.KOT_PCB_FOOTPRINT ] ):
            fp = btypes.FootprintInstance()
            any_item.Unpack( fp )

            if wanted and fp.reference_field.text.text.text not in wanted:
                continue

            pads = []

            for item in fp.definition.items if include_pads else []:
                if item.Is( btypes.Pad.DESCRIPTOR ):
                    pad = btypes.Pad()
                    item.Unpack( pad )
                    pads.append( { "number": pad.number, "net": pad.net.name or None, "at": pt( pad.position ) } )

            out.append( {
                "id": fp.id.value,
                "reference": fp.reference_field.text.text.text,
                "value": fp.value_field.text.text.text,
                "footprint": f"{fp.definition.id.library_nickname}:{fp.definition.id.entry_name}",
                "at": pt( fp.position ),
                "rotation": round( fp.orientation.value_degrees, 2 ),
                "side": "bottom" if fp.layer == btypes.BL_B_Cu else "top",
                "locked": fp.locked == types.LS_LOCKED,
                "pads": pads,
            } )

        self._add_bboxes( self.pcb, out )
        return sorted( out, key=lambda f: _natural( f["reference"] ) )

    def _add_bboxes( self, doc, items: list[dict] ) -> None:
        """Add each item's bounding box (without its texts) as bbox_mm: {min, max, size}."""
        if not items:
            return

        req = ecmd.GetBoundingBox( items=[ types.KIID( value=i["id"] ) for i in items ], mode=ecmd.BBM_ITEM_ONLY )
        req.header.document.CopyFrom( doc )

        try:
            resp = self.call( req, ecmd.GetBoundingBoxResponse )
        except ApiError:
            return

        boxes = { kid.value: box for kid, box in zip( resp.items, resp.boxes ) }

        for item in items:
            box = boxes.get( item["id"] )

            if box is not None:
                x, y = mm( box.position.x_nm ), mm( box.position.y_nm )
                w, h = mm( box.size.x_nm ), mm( box.size.y_nm )
                item["bbox_mm"] = { "min": [ x, y ], "max": [ round( x + w, 4 ), round( y + h, 4 ) ],
                                    "size": [ w, h ] }

    def _footprint( self, reference: str ) -> btypes.FootprintInstance:
        for any_item in self._get_items( self.pcb, [ enums.KOT_PCB_FOOTPRINT ] ):
            fp = btypes.FootprintInstance()
            any_item.Unpack( fp )

            if fp.reference_field.text.text.text == reference:
                return fp

        raise DesignError( f"no footprint {reference} on the board (run update_pcb_from_schematic first?)" )

    def place_footprint( self, reference: str, x: float, y: float, rotation: float | None = None,
                         side: str | None = None, locked: bool | None = None ) -> dict:
        if side not in ( None, "top", "bottom" ):
            raise DesignError( "side must be 'top' or 'bottom'" )

        # PlaceFootprints moves the footprint like the editor does; updating the item itself would leave its pads
        # at their old absolute positions
        placement = bai.FootprintPlacement( reference=reference, position=vec( x, y ) )

        if rotation is not None:
            placement.orientation.value_degrees = rotation

        if side is not None:
            placement.layer = btypes.BL_B_Cu if side == "bottom" else btypes.BL_F_Cu

        if locked is not None:
            placement.locked = types.LS_LOCKED if locked else types.LS_UNLOCKED

        req = bai.PlaceFootprints( placements=[ placement ] )
        req.board.CopyFrom( self.pcb )

        with self.guard.edit( f"place {reference}", self.pcb ):
            resp = self.call( req, bai.PlaceFootprintsResponse )

        result = resp.results[0]

        if not result.ok:
            raise DesignError( result.error )

        box = result.bounding_box
        return { "reference": reference, "at": pt( result.position ),
                 "rotation": result.orientation.value_degrees,
                 "side": "bottom" if result.layer == btypes.BL_B_Cu else "top",
                 "bbox_mm": { "min": pt( box.position ),
                              "size": [ mm( box.size.x_nm ), mm( box.size.y_nm ) ] } }

    def auto_place( self, references: list[str] | None = None, mode: str = "spread",
                    origin: list[float] | None = None, gap_mm: float = 1.0 ) -> dict:
        req = bai.AutoplaceFootprints( references=references or [],
                                       mode=bai.APM_AUTOPLACE if mode == "optimize" else bai.APM_SPREAD )
        req.board.CopyFrom( self.pcb )
        req.gap.value_nm = nm( gap_mm )

        if origin:
            req.origin.CopyFrom( vec( *origin ) )

        with self.guard.edit( f"auto place ({mode})", self.pcb ):
            resp = self.call( req, bai.AutoplaceFootprintsResponse, timeout_ms=600_000 )

        return { "placed": resp.placed, "completed": resp.completed, "message": resp.message }

    def ratsnest( self, nets: list[str] | None = None, limit: int = 200 ) -> dict:
        req = bai.GetRatsnest( nets=nets or [] )
        req.board.CopyFrom( self.pcb )
        resp = self.call( req, bai.RatsnestResponse )

        def ep( e ):
            return f"{e.reference}.{e.pad}" if e.reference else f"({mm( e.position.x_nm )}, {mm( e.position.y_nm )})"

        return {
            "total_unrouted": resp.total_unrouted,
            "per_net": { n.net: n.unrouted for n in resp.nets },
            "connections": [ { "net": c.net, "from": ep( getattr( c, "from" ) ), "to": ep( c.to ),
                               "from_at": pt( getattr( c, "from" ).position ), "to_at": pt( c.to.position ),
                               "length_mm": mm( c.length.value_nm ) }
                             for c in list( resp.connections )[:limit] ],
        }

    # ================================================================== routing

    def _endpoint( self, spec, msg, near: list[float] | None = None ) -> None:
        """Fill a RouteEndpoint from 'REF.PAD' or [x, y].  *near* picks among pads that share a number."""
        if isinstance( spec, str ):
            ref, pad = parse_pin_ref( spec )
            msg.pad.reference = ref
            msg.pad.pad = pad

            if near is not None:
                msg.pad.position.CopyFrom( vec( float( near[0] ), float( near[1] ) ) )
        else:
            msg.position.CopyFrom( vec( float( spec[0] ), float( spec[1] ) ) )

    def _route_once( self, start, end, layer: str | None = None, waypoints: list | None = None,
                     width: float | None = None, via_diameter: float | None = None, via_drill: float | None = None,
                     shove: bool = False, allow_partial: bool = False, end_with_via: bool = False,
                     start_near: list[float] | None = None, end_near: list[float] | None = None ) -> dict:
        req = bai.RouteConnection( avoid_mode=bai.RAM_SHOVE if shove else bai.RAM_WALKAROUND,
                                   allow_partial=allow_partial, end_with_via=end_with_via )
        req.board.CopyFrom( self.pcb )
        self._endpoint( start, req.start, start_near )
        if end_with_via:
            if isinstance( end, str ):
                raise DesignError( "end_with_via needs the end as an [x, y] point" )

            req.end.position.CopyFrom( vec( float( end[0] ), float( end[1] ) ) )
        else:
            self._endpoint( end, req.end, end_near )

        if layer:
            req.layer = _layer( layer )

        for wp in waypoints or []:
            w = req.waypoints.add()
            w.position.CopyFrom( vec( float( wp[0] ), float( wp[1] ) ) )

            if len( wp ) > 2 and wp[2]:
                w.layer = _layer( str( wp[2] ) )

        if width is not None:
            req.track_width.value_nm = nm( width )

        if via_diameter is not None:
            req.via_diameter.value_nm = nm( via_diameter )

        if via_drill is not None:
            req.via_drill.value_nm = nm( via_drill )

        resp = self.call( req, bai.RouteConnectionResponse, timeout_ms=300_000 )
        return { "completed": resp.completed, "reached": pt( resp.reached ), "length_mm": mm( resp.length.value_nm ),
                 "vias": resp.via_count, "message": resp.message, "blocked_by": list( resp.blocked_by ),
                 "ids": [ i.value for i in resp.created_items ] }

    def route_connection( self, start, end, layer: str | None = None, waypoints: list | None = None,
                          width: float | None = None, via_diameter: float | None = None,
                          via_drill: float | None = None, shove: bool = False, allow_partial: bool = False,
                          end_with_via: bool = False ) -> dict:
        # Each route is pushed to the board at once (no client commit), so later routes see it
        with self.guard.edit( f"route {start} -> {end}", None, commit=False ):
            result = self._route_once( start, end, layer, waypoints, width, via_diameter, via_drill, shove,
                                       allow_partial, end_with_via )

        return result

    def route_nets( self, nets: list[str] | None = None, skip_nets: list[str] | None = None,
                    width: float | None = None, allow_vias: bool = True, shove: bool = True,
                    rip_up: bool = True, max_connections: int = 300, detail: str = "full" ) -> dict:
        """Route unrouted connections one at a time, shortest first, trying progressively harder strategies."""
        skip = set( skip_nets or [] )
        routed: list[dict] = []
        failed: dict[str, dict] = {}

        with self.guard.edit( "route nets", None, commit=False ):
            zone_nets = self._zone_nets()
            refills = 0

            for _ in range( max_connections ):
                snapshot = self.ratsnest( nets, limit=10_000 )
                pending = [ c for c in snapshot["connections"]
                            if c["net"] not in skip and f"{c['from']}>{c['to']}" not in failed ]

                # New copper changes the pours: refill and look again before calling it done
                if not pending and zone_nets and refills < 3:
                    refills += 1
                    self._refill()
                    continue

                if not pending:
                    break

                conn = min( pending, key=lambda c: c["length_mm"] )
                fix, result, blockers = self._route_one( conn, width, allow_vias, shove, conn["net"] in zone_nets )

                # Rip up a net in the way, route this connection, then route the ripped net again
                if not fix and rip_up:
                    fix = self._rip_up_and_retry( conn, blockers, skip | zone_nets, width, allow_vias,
                                                  conn["net"] in zone_nets )

                if fix:
                    routed.append( { "net": conn["net"], "from": conn["from"], "to": conn["to"],
                                     **{ k: v for k, v in fix.items() if k != "ids" } } )
                    continue

                failed[f"{conn['from']}>{conn['to']}"] = {
                        "net": conn["net"], "from": conn["from"], "to": conn["to"], "from_at": conn["from_at"],
                        "to_at": conn["to_at"], "message": result["message"] if result else "",
                        "blocked_by": result.get( "blocked_by", [] ) if result else [] }

        remaining = self.ratsnest( nets, limit=0 )
        out = { "routed": len( routed ), "failed": list( failed.values() ),
                "unrouted_remaining": remaining["total_unrouted"],
                "per_net": { n: c for n, c in remaining["per_net"].items() if c } }

        # The per-route list is long and rarely needed: the agent acts on the failures
        if detail == "full":
            out["routes"] = routed[:100]

        return out

    def _route_one( self, conn: dict, width: float | None, allow_vias: bool, shove: bool,
                    has_pour: bool ) -> tuple[dict | None, dict | None, set[str]]:
        """Try every strategy on one ratsnest connection.

        Returns the fix (with the ids it created) or None, the last router result, and the nets whose tracks or
        vias blocked the attempts.
        """
        unrouted = self.ratsnest( None )["total_unrouted"]
        start = conn["from"] if not conn["from"].startswith( "(" ) else conn["from_at"]
        end = conn["to"] if not conn["to"].startswith( "(" ) else conn["to_at"]
        result = None
        blockers: set[str] = set()

        for attempt in self._route_strategies( conn, allow_vias, shove ):
            try:
                result = self._route_once( start, end, width=width, start_near=conn["from_at"],
                                           end_near=conn["to_at"], **attempt )
            except ApiError as e:
                result = { "completed": False, "message": str( e ), "blocked_by": [] }

            for name in result.get( "blocked_by", [] ):
                m = re.match( r"(?:track|via) on net (.+)$", name )

                if m:
                    blockers.add( m.group( 1 ) )

            if not result["completed"]:
                continue

            # A route only counts if the ratsnest shrank; otherwise take its tracks back out
            if self.ratsnest( None )["total_unrouted"] < unrouted:
                return ( { "length_mm": result["length_mm"], "vias": result["vias"], "ids": result["ids"] },
                         result, blockers )

            self._safe_delete( result.get( "ids", [] ) )
            result = { "completed": False, "blocked_by": [],
                       "message": "the route was drawn but did not connect the two items" }

        fix = self._stitch( conn, unrouted ) or ( allow_vias and has_pour and self._fanout( conn, unrouted, width ) )
        return ( fix or None, result, blockers )

    def _safe_delete( self, ids: list[str] ) -> None:
        try:
            self._delete( self.pcb, ids )
        except ApiError:
            pass  # already gone

    def _net_copper( self, net: str ) -> list[Message]:
        """Tracks, arcs and vias of one net."""
        out = []

        for any_item in self._get_items( self.pcb, [ enums.KOT_PCB_TRACE, enums.KOT_PCB_ARC, enums.KOT_PCB_VIA ] ):
            for cls in ( btypes.Track, btypes.Arc, btypes.Via ):
                if any_item.Is( cls.DESCRIPTOR ):
                    item = cls()
                    any_item.Unpack( item )

                    if item.net.name == net:
                        out.append( item )

        return out

    def _reroute_net( self, net: str, width: float | None, allow_vias: bool, has_pour: bool ) -> tuple[bool, list]:
        """Route every open connection of one net without rip-up or shove; returns success and created ids."""
        created: list[str] = []

        for _ in range( 100 ):
            pending = self.ratsnest( [ net ], limit=10_000 )["connections"]

            if not pending:
                return True, created

            conn = min( pending, key=lambda c: c["length_mm"] )
            fix, _, _ = self._route_one( conn, width, allow_vias, False, has_pour )

            if not fix:
                return False, created

            created += fix.get( "ids", [] )

        return False, created

    def _rip_up_and_retry( self, conn: dict, blockers: set[str], protected: set[str], width: float | None,
                           allow_vias: bool, has_pour: bool ) -> dict | None:
        """Remove one blocking net, route *conn*, then route the removed net again.

        Walkaround only, so other nets are never moved and a failed attempt can be put back exactly.
        """
        for net in sorted( blockers - protected - { conn["net"] } ):
            before = self.ratsnest( None )["total_unrouted"]
            saved = self._net_copper( net )
            self._safe_delete( [ item.id.value for item in saved ] )

            fix, _, _ = self._route_one( conn, width, allow_vias, False, has_pour )
            created = list( fix.get( "ids", [] ) ) if fix else []

            if fix:
                ok, ids = self._reroute_net( net, width, allow_vias, net in protected )
                created += ids

                if ok and self.ratsnest( None )["total_unrouted"] < before:
                    return { **fix, "ids": created, "how": f"ripped up {net} and routed it again" }

            # Put the board back as it was
            self._safe_delete( created + [ item.id.value for item in self._net_copper( net ) ] )

            for item in saved:
                item.ClearField( "id" )

            if saved:
                self._create( self.pcb, saved )

        return None

    def _stitch( self, conn: dict, unrouted: int ) -> dict | None:
        """Connect a copper pour island with a via at its ratsnest end.

        The router cannot start in a zone fill, but a through via inside the island joins it to the pour on the other
        layer once the zones are refilled.  The via is kept only if the ratsnest shrinks.
        """
        points = [ conn[f"{side}_at"] for side in ( "from", "to" ) if conn[side].startswith( "(" ) ]

        for x, y in points:
            placed = self._place_via( conn["net"], x, y, search_radius=1.0 )

            if not placed["placed"]:
                continue

            ids = [ placed["id"] ]
            self._refill()

            if self.ratsnest( None )["total_unrouted"] < unrouted:
                return { "length_mm": 0.0, "vias": 1, "ids": ids, "how": "stitching via in a pour island" }

            self._safe_delete( ids )

        return None

    def _zone_nets( self ) -> set[str]:
        nets = set()

        for any_item in self._get_items( self.pcb, [ enums.KOT_PCB_ZONE ] ):
            zone = btypes.Zone()
            any_item.Unpack( zone )

            if zone.copper_settings.HasField( "net" ):
                nets.add( zone.copper_settings.net.name )

        return nets

    def _fanout( self, conn: dict, unrouted: int, width: float | None ) -> dict | None:
        """Join a pad to its net's pour with a short track ending in a via, the way a designer fans out to a plane.

        Tried in eight directions at growing distances; kept only if the ratsnest shrinks after a refill.
        """
        for side in ( "from", "to" ):
            if conn[side].startswith( "(" ):
                continue

            x, y = conn[f"{side}_at"]

            for distance in ( 1.0, 1.6, 2.5 ):
                for dx, dy in ( ( 1, 0 ), ( -1, 0 ), ( 0, 1 ), ( 0, -1 ), ( 1, 1 ), ( -1, 1 ), ( 1, -1 ), ( -1, -1 ) ):
                    scale = distance / ( dx * dx + dy * dy ) ** 0.5
                    point = [ round( x + dx * scale, 3 ), round( y + dy * scale, 3 ) ]

                    try:
                        result = self._route_once( conn[side], point, width=width, end_with_via=True,
                                                   start_near=[ x, y ] )
                    except ApiError:
                        continue

                    if not result["completed"]:
                        continue

                    self._refill()

                    if self.ratsnest( None )["total_unrouted"] < unrouted:
                        return { "length_mm": result["length_mm"], "vias": result["vias"], "ids": result["ids"],
                                 "how": f"fanout from {conn[side]} to a via into the pour" }

                    self._safe_delete( result["ids"] )

        return None

    def _route_strategies( self, conn: dict, allow_vias: bool, shove: bool ):
        """Attempts for one connection, from simplest to most invasive."""
        yield {}
        yield { "layer": "B.Cu" }

        if shove:
            yield { "shove": True }

        ( x1, y1 ), ( x2, y2 ) = conn["from_at"], conn["to_at"]
        dx, dy = x2 - x1, y2 - y1
        length = max( ( dx * dx + dy * dy ) ** 0.5, 1e-6 )
        ux, uy = dx / length, dy / length

        # Doglegs: step out sideways, run parallel and come back in, which gets around a row of pads between the ends
        for d in ( 1.5, -1.5, 3.0, -3.0 ):
            px, py = -uy * d, ux * d
            yield { "shove": shove, "waypoints": [ [ round( x1 + px, 3 ), round( y1 + py, 3 ) ],
                                                   [ round( x2 + px, 3 ), round( y2 + py, 3 ) ] ] }

        if not allow_vias:
            return

        offset = min( 1.6, length / 3 )

        # Drop to the bottom layer next to each end, sliding the vias sideways if there is no room
        for side in ( 0.0, 1.0, -1.0, 2.0, -2.0 ):
            px, py = -uy * side, ux * side
            a = [ round( x1 + ux * offset + px, 3 ), round( y1 + uy * offset + py, 3 ) ]
            b = [ round( x2 - ux * offset + px, 3 ), round( y2 - uy * offset + py, 3 ) ]
            yield { "layer": "F.Cu", "waypoints": [ [ *a, "B.Cu" ], [ *b, "F.Cu" ] ] }


    def add_track( self, net: str, points: list[list[float]], width: float = 0.25, layer: str = "F.Cu" ) -> dict:
        if len( points ) < 2:
            raise DesignError( "a track needs at least two points" )

        segs = " ".join( f"(segment (start {a[0]} {a[1]}) (end {b[0]} {b[1]}) (width {width}) "
                         f"(layer {sexpr_str( layer )}) (net {sexpr_str( net )}))"
                         for a, b in zip( points, points[1:] ) )

        with self.guard.edit( f"track {net}", self.pcb ):
            ids = self._paste( segs )

        return { "ids": ids }

    def _place_via( self, net: str, x: float, y: float, search_radius: float, diameter: float | None = None,
                    drill: float | None = None ) -> dict:
        """Place a via where the router finds no collision, at most *search_radius* from (x, y)."""
        req = bai.PlaceStitchingVia( net=net, position=vec( x, y ) )
        req.board.CopyFrom( self.pcb )
        req.search_radius.value_nm = nm( search_radius )

        if diameter is not None:
            req.via_diameter.value_nm = nm( diameter )

        if drill is not None:
            req.via_drill.value_nm = nm( drill )

        resp = self.call( req, bai.PlaceStitchingViaResponse )
        return { "placed": resp.placed, "at": pt( resp.position ) if resp.placed else None,
                 "id": resp.via.value or None, "message": resp.message }

    def add_via( self, net: str, x: float, y: float, diameter: float | None = None, drill: float | None = None,
                 search_radius: float = 0.0 ) -> dict:
        with self.guard.edit( f"via {net}", None, commit=False ):
            result = self._place_via( net, x, y, search_radius, diameter, drill )

        if not result["placed"]:
            raise DesignError( f"via not placed: {result['message']}; allow a search_radius to let it move" )

        return result

    def add_zone( self, net: str, layer: str = "B.Cu", polygon: list[list[float]] | None = None,
                  clearance: float = 0.3, min_width: float = 0.25, thermal_gap: float = 0.5,
                  thermal_spoke: float = 0.5, priority: int = 0, pad_connection: str = "thermal_tht" ) -> dict:
        # Thermal reliefs on through-hole pads only keeps hand soldering easy and avoids starved thermals on small
        # SMD pads, which get a solid connection
        modes = { "thermal": "", "thermal_tht": "thru_hole_only ", "solid": "yes ", "none": "no " }

        if pad_connection not in modes:
            raise DesignError( f"pad_connection must be one of {sorted( modes )}" )

        if not polygon:
            polygon = self._outline_polygon()

        pts = " ".join( f"(xy {p[0]} {p[1]})" for p in polygon )
        zone = ( f'(zone (net {sexpr_str( net )}) (layer {sexpr_str( layer )}) (hatch edge 0.5) '
                 f'(priority {priority}) (connect_pads {modes[pad_connection]}(clearance {clearance})) '
                 f'(min_thickness {min_width}) '
                 f'(filled_areas_thickness no) (fill (thermal_gap {thermal_gap}) '
                 f'(thermal_bridge_width {thermal_spoke})) (polygon (pts {pts})))' )

        with self.guard.edit( f"zone {net} on {layer}", self.pcb ):
            ids = self._paste( zone )

        return { "id": ids[0] if ids else None, "polygon": polygon }

    def _outline_polygon( self ) -> list[list[float]]:
        xs, ys = [], []

        for any_item in self._get_items( self.pcb, [ enums.KOT_PCB_SHAPE ] ):
            shape = btypes.BoardGraphicShape()
            any_item.Unpack( shape )

            if shape.layer != btypes.BL_Edge_Cuts:
                continue

            g = shape.shape

            for f in ( "segment", "rectangle", "arc" ):
                if g.HasField( f ):
                    sub = getattr( g, f )

                    for field in sub.DESCRIPTOR.fields:
                        if field.message_type is not None and field.message_type.name == "Vector2":
                            v = getattr( sub, field.name )
                            xs.append( mm( v.x_nm ) )
                            ys.append( mm( v.y_nm ) )

            if g.HasField( "polygon" ):
                for poly in g.polygon.polygons:
                    for node in poly.outline.nodes:
                        if node.HasField( "point" ):
                            xs.append( mm( node.point.x_nm ) )
                            ys.append( mm( node.point.y_nm ) )

        if not xs:
            raise DesignError( "the board has no outline; call set_board_outline first or give a polygon" )

        return [ [ min( xs ), min( ys ) ], [ max( xs ), min( ys ) ], [ max( xs ), max( ys ) ], [ min( xs ), max( ys ) ] ]

    def _refill( self ) -> None:
        req = bcmd.RefillZones()
        req.board.CopyFrom( self.pcb )
        self.call( req, timeout_ms=600_000 )

    def refill_zones( self ) -> dict:
        self._refill()
        self.session.save_all()
        return { "refilled": True }

    def delete_tracks( self, nets: list[str] | None = None, include_vias: bool = True ) -> dict:
        kinds = [ enums.KOT_PCB_TRACE, enums.KOT_PCB_ARC ] + ( [ enums.KOT_PCB_VIA ] if include_vias else [] )
        ids = []

        for any_item in self._get_items( self.pcb, kinds ):
            for cls in ( btypes.Track, btypes.Arc, btypes.Via ):
                if any_item.Is( cls.DESCRIPTOR ):
                    item = cls()
                    any_item.Unpack( item )

                    if not nets or item.net.name in nets:
                        ids.append( item.id.value )

        with self.guard.edit( "delete tracks", self.pcb ):
            count = self._delete( self.pcb, ids )

        return { "deleted": count }

    def autoroute( self, max_passes: int = 100, timeout_s: int = 900, clear_existing: bool = False ) -> dict:
        if clear_existing:
            self.delete_tracks()

        self.session.save_all()
        tmp = pathlib.Path( tempfile.mkdtemp( prefix="route-", dir=self.work ) )
        dsn = tmp / f"{self.project.name}.dsn"
        ses = tmp / f"{self.project.name}.ses"

        job = bjobs.RunBoardJobExportSpecctraDsn()
        job.job_settings.document.CopyFrom( self.pcb )
        job.job_settings.output_path = str( dsn )
        result = self.call( job, jobs.RunJobResponse, timeout_ms=300_000 )

        if result.status == jobs.JS_ERROR or not dsn.exists():
            raise DesignError( f"DSN export failed: {result.message}" )

        before = self.ratsnest()["total_unrouted"]
        routed = runners.run_freerouting( dsn, ses, max_passes=max_passes, timeout=timeout_s )

        if not routed.ok:
            raise DesignError( f"autorouter failed: {routed.output[-3000:]}" )

        req = bcmd.ImportSpecctraSession( session_path=str( ses ) )
        req.board.CopyFrom( self.pcb )

        with self.guard.edit( "import autorouted session", self.pcb ):
            imported = self.call( req, bcmd.ImportSpecctraSessionResponse, timeout_ms=300_000 )

        after = self.ratsnest()
        shutil.rmtree( tmp, ignore_errors=True )
        return { "unrouted_before": before, "unrouted_after": after["total_unrouted"],
                 "unrouted_nets": after["per_net"], "skipped": imported.skipped_count,
                 "report": imported.report[-2000:] }

    # ================================================================== visual feedback

    def render_schematic( self, high_res: bool = False ) -> list[pathlib.Path]:
        self.session.save_all()
        return self.kicli.sch_png( self.project.sch, self.work / "render" / "sch",
                                   dpi=300 if high_res else SCH_RENDER_DPI )

    def render_board( self, view: str = "top", high_res: bool = False ) -> pathlib.Path:
        self.session.save_all()
        out = self.work / "render" / f"pcb-{view}.png"

        if view in ( "3d_top", "3d_bottom" ):
            return self.kicli.pcb_render_3d( self.project.pcb, out, side=view[3:],
                                             size=( 1600, 1200 ) if high_res else RENDER_3D_SIZE )

        layers = { "top": [ "F.Cu", "F.Silkscreen", "F.Mask", "Edge.Cuts", "F.Courtyard" ],
                   "bottom": [ "B.Cu", "B.Silkscreen", "B.Mask", "Edge.Cuts", "B.Courtyard" ],
                   "copper": [ "F.Cu", "B.Cu", "In1.Cu", "In2.Cu", "Edge.Cuts" ] }.get( view )

        if layers is None:
            raise DesignError( "view must be top, bottom, copper, 3d_top or 3d_bottom" )

        return self.kicli.pcb_png( self.project.pcb, out, layers, side="bottom" if view == "bottom" else "top" )

    # ================================================================== manufacturing

    def export_fab_package( self, fab: str = "jlcpcb", force: bool = False, downgrade_to: str | None = "10.0",
                            include_step: bool = True ) -> dict:
        erc = self.run_erc( "summary" )
        drc = self.run_drc( schematic_parity=True, refill_zones=True, detail="summary" )
        blocking = erc["errors"] + drc["errors"] + drc["unrouted"]

        if blocking and not force:
            return { "ok": False, "reason": "fix ERC/DRC errors and unrouted connections first, or pass force=true",
                     "erc": erc, "drc": drc }

        self.session.save_all()
        stamp = time.strftime( "%Y%m%d-%H%M%S" )
        out = self.project.directory / "fab" / stamp
        gerber_dir = out / "gerbers"
        cu = self._copper_layer_names()
        layers = sorted( set( OUTER_FAB_LAYERS + cu ), key=lambda n: ( n not in cu, n ) )
        notes = []

        for step_name, result in (
                ( "gerbers", self.kicli.gerbers( self.project.pcb, gerber_dir, layers ) ),
                ( "drill", self.kicli.drill( self.project.pcb, gerber_dir ) ),
                ( "positions", self.kicli.positions( self.project.pcb, out / "positions-raw.csv" ) ),
                ( "bom", self.kicli.bom( self.project.sch, out / "bom.csv" ) ),
                ( "schematic_pdf", self.kicli.sch_pdf( self.project.sch, out / f"{self.project.name}-schematic.pdf" ) ) ):
            if not result.ok:
                raise DesignError( f"{step_name} export failed: {result.output[-2000:]}" )

        _write_cpl( out / "positions-raw.csv", out / f"cpl-{fab}.csv", fab )

        if include_step:
            r = self.kicli.step( self.project.pcb, out / f"{self.project.name}.step" )

            if not r.ok:
                notes.append( "STEP export failed: " + r.output[-500:] )

        zip_path = out / f"{self.project.name}-{fab}-gerbers.zip"

        with zipfile.ZipFile( zip_path, "w", zipfile.ZIP_DEFLATED ) as z:
            for f in sorted( gerber_dir.iterdir() ):
                z.write( f, f.name )

        downgrade = None

        if downgrade_to:
            # kicad-cli refuses a destination inside the project, so write it elsewhere and move it in
            dest = out / f"kicad-{downgrade_to}"

            with tempfile.TemporaryDirectory( prefix="kicad-mcp-downgrade-" ) as tmp:
                staging = pathlib.Path( tmp ) / dest.name
                r = self.kicli.downgrade_project( self.project.pro, staging, downgrade_to )

                if r.ok:
                    shutil.move( str( staging ), str( dest ) )

            downgrade = { "ok": r.ok, "path": str( dest ) if r.ok else None, "report": r.output[-2000:] }

        return {
            "ok": True,
            "directory": str( out ),
            "gerber_zip": str( zip_path ),
            "bom": str( out / "bom.csv" ),
            "cpl": str( out / f"cpl-{fab}.csv" ),
            "files": sorted( str( p.relative_to( out ) ) for p in out.rglob( "*" ) if p.is_file() )[:200],
            "erc": { k: erc[k] for k in ( "errors", "warnings" ) },
            "drc": { k: drc[k] for k in ( "errors", "warnings", "unrouted" ) },
            "downgraded_copy": downgrade,
            "notes": notes,
        }

    def _copper_layer_names( self ) -> list[str]:
        req = bcmd.GetBoardEnabledLayers()
        req.board.CopyFrom( self.pcb )
        count = self.call( req, bcmd.BoardEnabledLayersResponse ).copper_layer_count
        return [ "F.Cu" ] + [ f"In{i}.Cu" for i in range( 1, count - 1 ) ] + [ "B.Cu" ]

    # ================================================================== history

    def checkpoints( self ) -> list[dict]:
        return self.guard.checkpoints()

    def undo( self, checkpoint: str | None = None ) -> dict:
        cps = self.guard.checkpoints()

        if not cps:
            raise DesignError( "no checkpoints" )

        target = checkpoint or cps[-1]["id"]
        self.guard.restore( target )
        return { "restored": target, "label": next( ( c["label"] for c in cps if c["id"] == target ), "" ) }


# ---------------------------------------------------------------------- helpers

def _any_id( any_msg ) -> str:
    """Extract the KIID of an item packed in an Any (every item message has 'id' as a KIID)."""
    from google.protobuf import symbol_database

    db = symbol_database.Default()
    type_name = any_msg.TypeName()

    try:
        cls = db.GetSymbol( type_name )
    except KeyError:
        return ""

    item = cls()
    any_msg.Unpack( item )
    field = item.DESCRIPTOR.fields_by_name.get( "id" )

    if field is not None and field.message_type is not None and field.message_type.name == "KIID":
        return item.id.value

    return ""


def _layer( name: str ) -> int:
    if name not in LAYER_NAMES:
        raise DesignError( f"unknown copper layer {name}; use F.Cu, B.Cu or In1.Cu ... In30.Cu" )

    return LAYER_NAMES[name]


def _enum_name( msg, field: str ) -> str:
    """Readable lower-case name of an enum field, without its prefix (DRCE_CLEARANCE -> clearance)."""
    enum = msg.DESCRIPTOR.fields_by_name[field].enum_type
    value = enum.values_by_number.get( getattr( msg, field ) )
    return value.name.split( "_", 1 )[-1].lower() if value else str( getattr( msg, field ) )


def _summarize( violations: list[dict], detail: str = "full", type: str | None = None,
                per_type: int = 3, limit: int = 150 ) -> dict:
    """Count violations and pick the ones to report.

    detail='summary' keeps *per_type* examples of each violation type, errors first, so a board with hundreds of
    violations does not flood the agent's context; *type* reports only that type, up to *limit*.
    """
    errors = sum( v["severity"] == "error" for v in violations )
    warnings = sum( v["severity"] == "warning" for v in violations )
    by_type: dict[str, int] = {}

    for v in violations:
        by_type[v["type"]] = by_type.get( v["type"], 0 ) + 1

    ranked = sorted( violations, key=lambda v: v["severity"] != "error" )

    if type:
        chosen = [ v for v in ranked if v["type"] == type ][:limit]
    elif detail == "summary":
        seen: dict[str, int] = {}
        chosen = []

        for v in ranked:
            if seen.get( v["type"], 0 ) < per_type:
                seen[v["type"]] = seen.get( v["type"], 0 ) + 1
                chosen.append( v )
    else:
        chosen = ranked[:limit]

    return { "errors": errors, "warnings": warnings, "by_type": by_type, "violations": chosen,
             "truncated": len( chosen ) < ( by_type.get( type, 0 ) if type else len( violations ) ) }


def _natural( s: str ):
    return [ int( t ) if t.isdigit() else t for t in re.split( r"(\d+)", s ) ]


def _write_cpl( raw: pathlib.Path, out: pathlib.Path, fab: str ) -> None:
    """Convert KiCad's position CSV into the column format the fab expects."""
    rows = list( csv.DictReader( io.StringIO( raw.read_text() ) ) )

    if fab == "jlcpcb":
        header = [ "Designator", "Mid X", "Mid Y", "Layer", "Rotation" ]
        conv = lambda r: [ r["Ref"], f"{float( r['PosX'] ):.4f}mm", f"{float( r['PosY'] ):.4f}mm",
                           "Top" if r["Side"].lower().startswith( "top" ) else "Bottom", r["Rot"] ]
    elif fab == "pcbway":
        header = [ "Designator", "Footprint", "Mid X", "Mid Y", "Layer", "Rotation", "Comment" ]
        conv = lambda r: [ r["Ref"], r["Package"], r["PosX"], r["PosY"],
                           "T" if r["Side"].lower().startswith( "top" ) else "B", r["Rot"], r["Val"] ]
    else:
        shutil.copy( raw, out )
        return

    with open( out, "w", newline="" ) as f:
        w = csv.writer( f )
        w.writerow( header )

        for r in rows:
            w.writerow( conv( r ) )
