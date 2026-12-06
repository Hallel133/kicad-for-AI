# This program source code file is part of KiCad, a free EDA CAD application.
#
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU General Public License as published by the
# Free Software Foundation, either version 3 of the License, or (at your
# option) any later version.

"""Full-text index of symbol and footprint libraries, so agents can find parts quickly.

The index is a SQLite FTS5 database rebuilt incrementally when library files change.
"""

from __future__ import annotations

import os
import pathlib
import re
import sqlite3
import threading
from dataclasses import dataclass

from kicad_mcp import sexpr

SYMBOL_DIR_VARS = ( "KICAD11_SYMBOL_DIR", "KICAD10_SYMBOL_DIR", "KICAD9_SYMBOL_DIR", "KICAD_SYMBOL_DIR" )
FOOTPRINT_DIR_VARS = ( "KICAD11_FOOTPRINT_DIR", "KICAD10_FOOTPRINT_DIR", "KICAD9_FOOTPRINT_DIR",
                       "KICAD_FOOTPRINT_DIR" )

DEFAULT_SYMBOL_DIRS = (
    "/opt/kicad-libs/symbols",
    "/usr/share/kicad/symbols",
    "/opt/kicad-ai/share/kicad/symbols",
    "/Applications/KiCad/KiCad.app/Contents/SharedSupport/symbols",
)
DEFAULT_FOOTPRINT_DIRS = (
    "/opt/kicad-libs/footprints",
    "/usr/share/kicad/footprints",
    "/opt/kicad-ai/share/kicad/footprints",
    "/Applications/KiCad/KiCad.app/Contents/SharedSupport/footprints",
)


def _first_dir( env_vars, defaults ) -> pathlib.Path | None:
    for var in env_vars:
        if os.environ.get( var ) and pathlib.Path( os.environ[var] ).is_dir():
            return pathlib.Path( os.environ[var] )

    for d in defaults:
        if pathlib.Path( d ).is_dir():
            return pathlib.Path( d )

    return None


def symbol_dir() -> pathlib.Path | None:
    return _first_dir( SYMBOL_DIR_VARS, DEFAULT_SYMBOL_DIRS )


def footprint_dir() -> pathlib.Path | None:
    return _first_dir( FOOTPRINT_DIR_VARS, DEFAULT_FOOTPRINT_DIRS )


_SYMBOL_START = re.compile( r'^([ \t]*)\(symbol "((?:[^"\\]|\\.)*)"', re.M )


def _iter_top_symbols( text: str ):
    """Yield (name, block_text) for every top-level symbol of a .kicad_sym file."""
    matches = list( _SYMBOL_START.finditer( text ) )

    if not matches:
        return

    top_indent = min( len( m.group( 1 ) ) for m in matches )

    for m in matches:
        if len( m.group( 1 ) ) != top_indent:
            continue

        start = m.start() + len( m.group( 1 ) )
        yield m.group( 2 ), sexpr.extract_block( text, start )


def _iter_lib_symbols( files ):
    """Yield (name, block_text, file) for every top-level symbol in *files*."""
    for f in files:
        text = f.read_text( encoding="utf-8", errors="replace" )

        for name, block in _iter_top_symbols( text ):
            yield name, block, f


def _count_pins( node ) -> int:
    numbers = set()

    for unit in sexpr.children( node, "symbol" ):
        for pin in sexpr.children( unit, "pin" ):
            num = sexpr.child( pin, "number" )

            if num and len( num ) > 1:
                numbers.add( str( num[1] ) )

    return len( numbers )


@dataclass
class SymbolPin:
    number: str
    name: str
    type: str
    unit: int


class LibraryIndex:
    def __init__( self, db_path: pathlib.Path, sym_dir: pathlib.Path | None = None,
                  fp_dir: pathlib.Path | None = None ):
        self.sym_dir = sym_dir or symbol_dir()
        self.fp_dir = fp_dir or footprint_dir()
        db_path.parent.mkdir( parents=True, exist_ok=True )
        self.db = sqlite3.connect( str( db_path ), check_same_thread=False )
        self.lock = threading.Lock()
        self._init_schema()

    def _init_schema( self ):
        with self.lock:
            self.db.executescript( """
                CREATE TABLE IF NOT EXISTS files( path TEXT PRIMARY KEY, mtime REAL );
                CREATE VIRTUAL TABLE IF NOT EXISTS symbols USING fts5(
                    lib_id, name, description, keywords, fp_filters, footprint, value, ref_prefix,
                    pins UNINDEXED, extends UNINDEXED, file UNINDEXED, tokenize='unicode61' );
                CREATE VIRTUAL TABLE IF NOT EXISTS footprints USING fts5(
                    lib_id, name, description, tags, pads UNINDEXED, smd UNINDEXED, file UNINDEXED,
                    tokenize='unicode61' );
            """ )

    # ------------------------------------------------------------------ indexing

    def refresh( self ) -> dict:
        """Index new or changed library files.  Returns counts."""
        counts = { "symbol_files": 0, "footprint_files": 0 }

        if self.sym_dir:
            # Classic single-file libraries and KiCad 10+ directory libraries (one file per symbol)
            for f in sorted( self.sym_dir.glob( "*.kicad_sym" ) ) + sorted( self.sym_dir.glob( "*.kicad_symdir" ) ):
                if self._changed( f ):
                    self._index_symbol_lib( f )
                    counts["symbol_files"] += 1

        if self.fp_dir:
            for lib in sorted( self.fp_dir.glob( "*.pretty" ) ):
                if self._changed( lib ):
                    self._index_footprint_lib( lib )
                    counts["footprint_files"] += 1

        with self.lock:
            self.db.commit()

        return counts

    def _changed( self, path: pathlib.Path ) -> bool:
        mtime = path.stat().st_mtime

        with self.lock:
            row = self.db.execute( "SELECT mtime FROM files WHERE path=?", ( str( path ), ) ).fetchone()

        return row is None or row[0] != mtime

    def _mark( self, path: pathlib.Path ):
        self.db.execute( "INSERT OR REPLACE INTO files VALUES(?, ?)", ( str( path ), path.stat().st_mtime ) )

    def _index_symbol_lib( self, path: pathlib.Path ):
        lib = path.stem
        files = sorted( path.glob( "*.kicad_sym" ) ) if path.is_dir() else [ path ]
        rows = []

        for name, block, src in _iter_lib_symbols( files ):
            try:
                node = sexpr.parse( block )
            except ValueError:
                continue

            props = sexpr.properties( node )
            ext = sexpr.child( node, "extends" )
            rows.append( ( f"{lib}:{name}", name, props.get( "Description", "" ),
                           props.get( "ki_keywords", "" ), props.get( "ki_fp_filters", "" ),
                           props.get( "Footprint", "" ), props.get( "Value", name ),
                           props.get( "Reference", "" ), _count_pins( node ),
                           str( ext[1] ) if ext else "", str( src ) ) )

        # Derived symbols have no pins of their own; report the pins of their base symbol
        pin_counts = { r[1]: r[8] for r in rows }
        rows = [ r[:8] + ( r[8] or pin_counts.get( r[9], 0 ), ) + r[9:] for r in rows ]

        with self.lock:
            self.db.execute( "DELETE FROM symbols WHERE file=? OR file LIKE ?",
                             ( str( path ), str( path ) + os.sep + "%" ) )
            self.db.executemany( "INSERT INTO symbols VALUES(?,?,?,?,?,?,?,?,?,?,?)", rows )
            self._mark( path )

    def _index_footprint_lib( self, lib: pathlib.Path ):
        rows = []

        for f in sorted( lib.glob( "*.kicad_mod" ) ):
            text = f.read_text( encoding="utf-8", errors="replace" )
            descr = re.search( r'\(descr "((?:[^"\\]|\\.)*)"', text )
            tags = re.search( r'\(tags "((?:[^"\\]|\\.)*)"', text )
            pads = set( re.findall( r'\(pad "([^"]*)"', text ) ) - { "" }
            smd = "(attr smd" in text
            rows.append( ( f"{lib.stem}:{f.stem}", f.stem, descr.group( 1 ) if descr else "",
                           tags.group( 1 ) if tags else "", len( pads ), int( smd ), str( f ) ) )

        with self.lock:
            self.db.execute( "DELETE FROM footprints WHERE file LIKE ?", ( str( lib ) + os.sep + "%", ) )
            self.db.executemany( "INSERT INTO footprints VALUES(?,?,?,?,?,?,?)", rows )
            self._mark( lib )

    # ------------------------------------------------------------------ queries

    @staticmethod
    def _fts_query( text: str ) -> str:
        words = re.findall( r"[\w.+\-/]+", text )
        return " ".join( '"' + w.replace( '"', '""' ) + '"*' for w in words )

    def search_symbols( self, query: str, limit: int = 20, library: str | None = None ) -> list[dict]:
        q = self._fts_query( query )

        if not q:
            return []

        sql = ( "SELECT lib_id, description, keywords, fp_filters, footprint, ref_prefix, pins, extends "
                "FROM symbols WHERE symbols MATCH ?" )
        args: list = [ q ]

        if library:
            sql += " AND lib_id LIKE ?"
            args.append( f"{library}:%" )

        sql += " ORDER BY bm25(symbols, 10.0, 8.0, 2.0, 3.0, 1.0, 1.0, 4.0, 0.5) LIMIT ?"
        args.append( limit )

        with self.lock:
            rows = self.db.execute( sql, args ).fetchall()

        return [ { "lib_id": r[0], "description": r[1], "keywords": r[2], "footprint_filters": r[3],
                   "default_footprint": r[4], "reference_prefix": r[5], "pin_count": r[6],
                   "extends": r[7] or None } for r in rows ]

    def search_footprints( self, query: str, limit: int = 20, pads: int | None = None,
                           smd: bool | None = None, library: str | None = None ) -> list[dict]:
        q = self._fts_query( query )

        if not q:
            return []

        sql = "SELECT lib_id, description, tags, pads, smd FROM footprints WHERE footprints MATCH ?"
        args: list = [ q ]

        if pads is not None:
            sql += " AND pads = ?"
            args.append( pads )

        if smd is not None:
            sql += " AND smd = ?"
            args.append( int( smd ) )

        if library:
            sql += " AND lib_id LIKE ?"
            args.append( f"{library}:%" )

        sql += " ORDER BY bm25(footprints, 10.0, 8.0, 2.0, 3.0) LIMIT ?"
        args.append( limit )

        with self.lock:
            rows = self.db.execute( sql, args ).fetchall()

        return [ { "lib_id": r[0], "description": r[1], "tags": r[2], "pad_count": r[3], "smd": bool( r[4] ) }
                 for r in rows ]

    def _file_of( self, table: str, lib_id: str ) -> str | None:
        with self.lock:
            row = self.db.execute( f"SELECT file FROM {table} WHERE lib_id = ?", ( lib_id, ) ).fetchone()

        return row[0] if row else None

    def symbol_info( self, lib_id: str ) -> dict:
        """Pins, units and fields of one library symbol (following 'extends')."""
        path = self._file_of( "symbols", lib_id )

        if not path:
            raise KeyError( f"symbol {lib_id} not found in the library index" )

        src = pathlib.Path( path )

        # A symbol may extend another one from the same library, which lives in a sibling
        # file for directory libraries
        files = sorted( src.parent.glob( "*.kicad_sym" ) ) if src.parent.suffix == ".kicad_symdir" else [ src ]
        blocks = { name: block for name, block, _ in _iter_lib_symbols( files ) }
        name = lib_id.split( ":", 1 )[1]
        node = sexpr.parse( blocks[name] )
        props = sexpr.properties( node )

        base = node
        ext = sexpr.child( node, "extends" )

        while ext:
            base = sexpr.parse( blocks[str( ext[1] )] )
            ext = sexpr.child( base, "extends" )

        pins: list[dict] = []
        units = set()

        for unit_node in sexpr.children( base, "symbol" ):
            m = re.search( r"_(\d+)_(\d+)$", str( unit_node[1] ) )
            unit = int( m.group( 1 ) ) if m else 0

            if unit:
                units.add( unit )

            for pin in sexpr.children( unit_node, "pin" ):
                num = sexpr.child( pin, "number" )
                pname = sexpr.child( pin, "name" )
                hidden = any( isinstance( a, sexpr.Sym ) and a == "hide" for a in pin ) or \
                    ( sexpr.child( pin, "hide" ) is not None and str( sexpr.child( pin, "hide" )[1] ) == "yes" )
                pins.append( { "number": str( num[1] ) if num else "", "name": str( pname[1] ) if pname else "",
                               "type": str( pin[1] ), "unit": unit, "hidden": hidden } )

        power = sexpr.child( base, "power" ) is not None

        return {
            "lib_id": lib_id,
            "reference_prefix": props.get( "Reference", "" ),
            "value": props.get( "Value", name ),
            "description": props.get( "Description", "" ),
            "keywords": props.get( "ki_keywords", "" ),
            "default_footprint": props.get( "Footprint", "" ),
            "footprint_filters": props.get( "ki_fp_filters", "" ).split(),
            "datasheet": props.get( "Datasheet", "" ),
            "unit_count": max( units ) if units else 1,
            "is_power": power,
            "pins": sorted( pins, key=lambda p: ( p["unit"], _natural( p["number"] ) ) ),
        }

    def footprint_info( self, lib_id: str ) -> dict:
        path = self._file_of( "footprints", lib_id )

        if not path:
            raise KeyError( f"footprint {lib_id} not found in the library index" )

        node = sexpr.parse( pathlib.Path( path ).read_text( encoding="utf-8", errors="replace" ) )
        pads = []
        xs: list[float] = []
        ys: list[float] = []

        for pad in sexpr.children( node, "pad" ):
            at = sexpr.child( pad, "at" )
            size = sexpr.child( pad, "size" )
            pads.append( { "number": str( pad[1] ), "type": str( pad[2] ), "shape": str( pad[3] ),
                           "at": [ float( at[1] ), float( at[2] ) ] if at else None,
                           "size": [ float( size[1] ), float( size[2] ) ] if size else None } )

        for gr in sexpr.children( node, "fp_line" ) + sexpr.children( node, "fp_rect" ) + \
                sexpr.children( node, "fp_poly" ):
            layer = sexpr.child( gr, "layer" )

            if not layer or "CrtYd" not in str( layer[1] ):
                continue

            for key in ( "start", "end" ):
                pt = sexpr.child( gr, key )

                if pt:
                    xs.append( float( pt[1] ) )
                    ys.append( float( pt[2] ) )

            pts = sexpr.child( gr, "pts" )

            if pts:
                for xy in sexpr.children( pts, "xy" ):
                    xs.append( float( xy[1] ) )
                    ys.append( float( xy[2] ) )

        descr = sexpr.child( node, "descr" )
        attr = sexpr.child( node, "attr" )

        return {
            "lib_id": lib_id,
            "description": str( descr[1] ) if descr else "",
            "attributes": [ str( a ) for a in attr[1:] ] if attr else [],
            "courtyard_mm": { "min": [ min( xs ), min( ys ) ], "max": [ max( xs ), max( ys ) ],
                              "size": [ round( max( xs ) - min( xs ), 3 ), round( max( ys ) - min( ys ), 3 ) ] }
                            if xs else None,
            "pads": sorted( pads, key=lambda p: _natural( p["number"] ) ),
        }


def _natural( s: str ):
    return [ int( t ) if t.isdigit() else t for t in re.split( r"(\d+)", s ) ]
