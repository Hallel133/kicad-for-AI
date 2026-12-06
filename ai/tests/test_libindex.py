# This program source code file is part of KiCad, a free EDA CAD application.
#
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU General Public License as published by the
# Free Software Foundation, either version 3 of the License, or (at your
# option) any later version.

"""Library index tests; skipped when the KiCad libraries are not installed."""

import pathlib

import pytest

from kicad_mcp import libindex

pytestmark = pytest.mark.skipif( libindex.symbol_dir() is None or libindex.footprint_dir() is None,
                                 reason="KiCad libraries not installed" )


@pytest.fixture( scope="module" )
def index( tmp_path_factory ):
    cache = pathlib.Path.home() / ".cache" / "kicad-mcp"
    cache.mkdir( parents=True, exist_ok=True )
    idx = libindex.LibraryIndex( cache / "libraries.sqlite" )
    idx.refresh()
    return idx


def test_search_ldo( index ):
    hits = index.search_symbols( "AMS1117 3.3" )
    assert any( h["lib_id"] == "Regulator_Linear:AMS1117-3.3" for h in hits )


def test_symbol_info_follows_extends( index ):
    info = index.symbol_info( "Regulator_Linear:AMS1117-3.3" )
    assert { p["number"]: p["name"] for p in info["pins"] } == { "1": "GND", "2": "VO", "3": "VI" }
    assert info["default_footprint"].startswith( "Package_TO_SOT_SMD:SOT-223" )


def test_footprint_search_and_info( index ):
    hits = index.search_footprints( "0603 resistor", smd=True )
    assert any( h["lib_id"] == "Resistor_SMD:R_0603_1608Metric" for h in hits )
    info = index.footprint_info( "Resistor_SMD:R_0603_1608Metric" )
    assert [ p["number"] for p in info["pads"] ] == [ "1", "2" ]
    assert info["courtyard_mm"]["size"][0] > 2
