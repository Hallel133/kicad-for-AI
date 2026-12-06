# This program source code file is part of KiCad, a free EDA CAD application.
#
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU General Public License as published by the
# Free Software Foundation, either version 3 of the License, or (at your
# option) any later version.

"""A small reader for KiCad s-expression text (read-only; files are written by KiCad itself)."""

from __future__ import annotations

import re

_TOKEN = re.compile( r'\s*(?:(\()|(\))|"((?:[^"\\]|\\.)*)"|([^\s()"]+))', re.S )


class Sym( str ):
    """An unquoted atom (keyword or number), as opposed to a quoted string."""


def parse( text: str ):
    """Parse one s-expression into nested lists of :class:`Sym` and ``str``."""
    stack: list[list] = [ [] ]
    pos = 0
    n = len( text )

    while pos < n:
        m = _TOKEN.match( text, pos )

        if not m:
            if text[pos:].strip() == "":
                break

            raise ValueError( f"unexpected text at offset {pos}" )

        pos = m.end()
        open_, close, string, atom = m.groups()

        if open_:
            stack.append( [] )
        elif close:
            if len( stack ) < 2:
                raise ValueError( "unbalanced ')'" )

            done = stack.pop()
            stack[-1].append( done )
        elif string is not None:
            stack[-1].append( bytes( string, "utf-8" ).decode( "unicode_escape" )
                              if "\\" in string else string )
        elif atom is not None:
            stack[-1].append( Sym( atom ) )

    if len( stack ) != 1:
        raise ValueError( "unbalanced '('" )

    return stack[0][0] if len( stack[0] ) == 1 else stack[0]


def head( node ) -> str | None:
    return node[0] if isinstance( node, list ) and node and isinstance( node[0], Sym ) else None


def children( node, name: str ) -> list:
    return [ c for c in node if isinstance( c, list ) and head( c ) == name ]


def child( node, name: str ):
    found = children( node, name )
    return found[0] if found else None


def properties( node ) -> dict[str, str]:
    return { str( p[1] ): str( p[2] ) for p in children( node, "property" ) if len( p ) >= 3 }


def extract_block( text: str, start: int ) -> str:
    """Return the balanced s-expression that begins with the '(' at *start*."""
    depth = 0
    in_string = False
    escape = False

    for i in range( start, len( text ) ):
        ch = text[i]

        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1

            if depth == 0:
                return text[start:i + 1]

    raise ValueError( "unterminated s-expression" )
