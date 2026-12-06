/*
 * This program source code file is part of KiCad, a free EDA CAD application.
 *
 * Copyright The KiCad Developers, see AUTHORS.txt for contributors.
 *
 * This program is free software: you can redistribute it and/or modify it
 * under the terms of the GNU General Public License as published by the
 * Free Software Foundation, either version 3 of the License, or (at your
 * option) any later version.
 *
 * This program is distributed in the hope that it will be useful, but
 * WITHOUT ANY WARRANTY; without even the implied warranty of
 * MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the GNU
 * General Public License for more details.
 *
 * You should have received a copy of the GNU General Public License
 * along with this program.  If not, see <https://www.gnu.org/licenses/>.
 */

/**
 * @file api_handler_sch_ai.cpp
 * Higher-level schematic commands for automated clients (see schematic_ai_commands.proto).
 * Every handler here works without an editor frame so it can run under kicad-cli api-server.
 */

#include <api/api_handler_sch.h>
#include <api/api_enums.h>
#include <api/api_sch_utils.h>
#include <api/api_utils.h>
#include <api/sch_context.h>

#include <advanced_config.h>
#include <connection_graph.h>
#include <connectivity/conn_facade.h>
#include <libraries/symbol_library_adapter.h>
#include <project_sch.h>
#include <reporter.h>
#include <sch_commit.h>
#include <sch_junction.h>
#include <sch_label.h>
#include <sch_line.h>
#include <sch_no_connect.h>
#include <sch_pin.h>
#include <sch_reference_list.h>
#include <sch_screen.h>
#include <sch_sheet_path.h>
#include <sch_symbol.h>
#include <schematic.h>
#include <string_utils.h>

#include <fmt.h>

#include <set>

using namespace kiapi::common;
using namespace kiapi::schematic::commands;


namespace
{

ApiResponseStatus makeError( ApiStatusCode aCode, const std::string& aMessage )
{
    ApiResponseStatus e;
    e.set_status( aCode );
    e.set_error_message( aMessage );
    return e;
}


/// The unit vector a wire takes when it leaves a pin drawn with \a aOrient.
VECTOR2I exitVector( PIN_ORIENTATION aOrient )
{
    // A pin's orientation is the direction it extends from its connection point into the body,
    // so the wire leaves in the opposite direction.  Schematic Y grows downwards.
    switch( aOrient )
    {
    case PIN_ORIENTATION::PIN_RIGHT: return VECTOR2I( -1, 0 );
    case PIN_ORIENTATION::PIN_LEFT:  return VECTOR2I( 1, 0 );
    case PIN_ORIENTATION::PIN_UP:    return VECTOR2I( 0, 1 );
    case PIN_ORIENTATION::PIN_DOWN:  return VECTOR2I( 0, -1 );
    default:                         return VECTOR2I( 1, 0 );
    }
}


PinExitDirection exitDirection( PIN_ORIENTATION aOrient )
{
    VECTOR2I v = exitVector( aOrient );

    if( v.x < 0 )
        return PED_LEFT;
    else if( v.x > 0 )
        return PED_RIGHT;
    else if( v.y < 0 )
        return PED_UP;
    else
        return PED_DOWN;
}


SPIN_STYLE spinForExit( const VECTOR2I& aExit )
{
    if( aExit.x < 0 )
        return SPIN_STYLE::LEFT;
    else if( aExit.x > 0 )
        return SPIN_STYLE::RIGHT;
    else if( aExit.y < 0 )
        return SPIN_STYLE::UP;
    else
        return SPIN_STYLE::BOTTOM;
}


/**
 * Map each connected item (keyed by item pointer and sheet path) to the name of its net.
 */
std::map<std::pair<const SCH_ITEM*, KIID_PATH>, wxString> buildNetNameMap( SCHEMATIC& aSchematic )
{
    std::map<std::pair<const SCH_ITEM*, KIID_PATH>, wxString> names;

    if( ADVANCED_CFG::GetCfg().m_ConnectivityEngine )
    {
        aSchematic.RebuildConnectivity();

        for( const auto& group : aSchematic.Connectivity().GetNetMap() )
        {
            if( group.instances.empty() || !group.instances.front().IsNet() )
                continue;

            for( const auto& view : group.instances )
            {
                KIID_PATH path = view.Instance();

                for( SCH_ITEM* item : view.Items() )
                    names[{ item, path }] = group.name;
            }
        }
    }
    else if( CONNECTION_GRAPH* graph = aSchematic.ConnectionGraph() )
    {
        for( const auto& [key, subgraphs] : graph->GetNetMap() )
        {
            for( CONNECTION_SUBGRAPH* subgraph : subgraphs )
            {
                KIID_PATH path = subgraph->GetSheet().Path();

                for( SCH_ITEM* item : subgraph->GetItems() )
                    names[{ item, path }] = key.Name;
            }
        }
    }

    return names;
}


struct FOUND_SYMBOL
{
    SCH_SYMBOL*    symbol;
    SCH_SHEET_PATH sheet;
};


/// Find every unit of the symbol with reference \a aRef (units of one package share a reference).
std::vector<FOUND_SYMBOL> findSymbolsByRef( SCHEMATIC& aSchematic, const wxString& aRef )
{
    std::vector<FOUND_SYMBOL> found;

    for( const SCH_SHEET_PATH& sheet : aSchematic.Hierarchy() )
    {
        for( SCH_ITEM* item : sheet.LastScreen()->Items().OfType( SCH_SYMBOL_T ) )
        {
            SCH_SYMBOL* symbol = static_cast<SCH_SYMBOL*>( item );

            if( symbol->GetRef( &sheet, false ) == aRef )
                found.push_back( { symbol, sheet } );
        }
    }

    return found;
}


/// Find the pin of \a aRef matching \a aPin by number first, then by name.
/// Returns nothing and sets \a aError when two symbols share the reference and the unit, since the pin
/// could then be either one.
std::optional<std::pair<SCH_PIN*, FOUND_SYMBOL>> findPin( SCHEMATIC& aSchematic, const wxString& aRef,
                                                         const wxString& aPin, wxString& aError )
{
    std::vector<FOUND_SYMBOL> symbols = findSymbolsByRef( aSchematic, aRef );
    std::set<int>             units;

    for( const FOUND_SYMBOL& found : symbols )
    {
        if( !units.insert( found.symbol->GetUnitSelection( &found.sheet ) ).second )
        {
            aError = wxString::Format( wxS( "reference %s is used by more than one symbol; annotate first" ),
                                       aRef );
            return std::nullopt;
        }
    }

    for( bool byName : { false, true } )
    {
        for( const FOUND_SYMBOL& found : symbols )
        {
            for( SCH_PIN* pin : found.symbol->GetPins( &found.sheet ) )
            {
                const wxString& key = byName ? pin->GetShownName() : pin->GetShownNumber();

                if( key == aPin )
                    return std::make_pair( pin, found );
            }
        }
    }

    return std::nullopt;
}

} // namespace


HANDLER_RESULT<AnnotateSchematicResponse>
API_HANDLER_SCH::handleAnnotateSchematic( const HANDLER_CONTEXT<AnnotateSchematic>& aCtx )
{
    if( HANDLER_RESULT<bool> validation = validateDocument( aCtx.Request.schematic() ); !validation )
        return tl::unexpected( validation.error() );

    if( std::optional<ApiResponseStatus> busy = checkForBusy() )
        return tl::unexpected( *busy );

    SCHEMATIC* sch = schematic();
    SCH_SHEET_LIST sheets = sch->Hierarchy();

    ANNOTATE_ORDER_T order = SORT_BY_X_POSITION;

    if( aCtx.Request.order() == AO_BY_Y )
        order = SORT_BY_Y_POSITION;
    else if( aCtx.Request.order() == AO_UNSORTED )
        order = UNSORTED;

    // The request gives the first number to use; the annotator numbers after the value it is given
    int startNumber = std::max( 1, aCtx.Request.start_number() ) - 1;
    bool reset = aCtx.Request.reset_existing();

    // Remember the previous references so the response can list what changed
    std::map<KIID_PATH, wxString> previous;
    SCH_REFERENCE_LIST            before;
    sheets.GetSymbols( before, SYMBOL_FILTER_NON_POWER );

    for( size_t ii = 0; ii < before.GetCount(); ++ii )
    {
        KIID_PATH path = before[ii].GetSheetPath().Path();
        path.push_back( before[ii].GetSymbol()->m_Uuid );
        previous[path] = before[ii].GetSymbol()->GetRef( &before[ii].GetSheetPath(), true );
    }

    SCH_MULTI_UNIT_REFERENCE_MAP locked;
    sheets.GetMultiUnitSymbols( locked, SYMBOL_FILTER_NON_POWER );

    sch->SetSheetNumberAndCount();

    SCH_REFERENCE_LIST references;
    sheets.GetSymbols( references, SYMBOL_FILTER_NON_POWER );

    if( FindRefSuffixCollision( references, *sch ) )
    {
        return tl::unexpected( makeError( AS_BAD_REQUEST,
                                          "two instances of a reused sheet share a reference suffix; "
                                          "give each sheet a distinct suffix before annotating" ) );
    }

    SCH_COMMIT* commit = static_cast<SCH_COMMIT*>( getCurrentCommit( aCtx.ClientName ) );

    AnnotateReferences( references, std::move( locked ), *sch, ANNOTATE_ALL, order, INCREMENTAL_BY_REF,
                        startNumber, reset,
                        [&]( SCH_REFERENCE& aRef )
                        {
                            commit->Modify( aRef.GetSymbol(), aRef.GetSheetPath().LastScreen() );
                        } );

    for( const SCH_SHEET_PATH& sheet : sheets )
        sheet.UpdateAllScreenReferences();

    sch->SetSheetNumberAndCount();

    AnnotateSchematicResponse response;

    for( size_t ii = 0; ii < references.GetCount(); ++ii )
    {
        SCH_REFERENCE& ref = references[ii];
        KIID_PATH      path = ref.GetSheetPath().Path();
        path.push_back( ref.GetSymbol()->m_Uuid );

        wxString newRef = ref.GetSymbol()->GetRef( &ref.GetSheetPath(), true );
        wxString oldRef = previous[path];

        if( newRef == oldRef )
            continue;

        AnnotatedSymbol* change = response.add_changes();
        change->mutable_id()->set_value( ref.GetSymbol()->m_Uuid.AsStdString() );
        change->set_old_reference( oldRef.ToUTF8() );
        change->set_new_reference( newRef.ToUTF8() );
    }

    // Final check, reported back rather than shown in a dialog
    SCH_REFERENCE_LIST check;
    sheets.GetSymbols( check, SYMBOL_FILTER_NON_POWER );
    wxString report;

    int errors = check.CheckAnnotation(
            [&]( ERCE_T, const wxString& aMsg, SCH_REFERENCE*, SCH_REFERENCE* )
            {
                report << aMsg << wxS( "\n" );
            } );

    response.set_error_count( errors );
    response.set_report( report.ToUTF8() );

    if( !m_activeClients.contains( aCtx.ClientName ) )
        pushCurrentCommit( aCtx.ClientName, _( "Annotated schematic via API" ) );

    return response;
}


HANDLER_RESULT<GetSymbolPinsResponse>
API_HANDLER_SCH::handleGetSymbolPins( const HANDLER_CONTEXT<GetSymbolPins>& aCtx )
{
    if( HANDLER_RESULT<bool> validation = validateDocument( aCtx.Request.schematic() ); !validation )
        return tl::unexpected( validation.error() );

    if( std::optional<ApiResponseStatus> busy = checkForBusy() )
        return tl::unexpected( *busy );

    SCHEMATIC* sch = schematic();

    std::set<KIID>     wantedIds;
    std::set<wxString> wantedRefs;

    for( const types::KIID& id : aCtx.Request.symbols() )
        wantedIds.insert( KIID( id.value() ) );

    for( const std::string& ref : aCtx.Request.references() )
        wantedRefs.insert( wxString::FromUTF8( ref ) );

    bool filtered = !wantedIds.empty() || !wantedRefs.empty();

    auto netNames = buildNetNameMap( *sch );

    GetSymbolPinsResponse response;

    for( const SCH_SHEET_PATH& sheet : sch->Hierarchy() )
    {
        KIID_PATH sheetPath = sheet.Path();

        for( SCH_ITEM* item : sheet.LastScreen()->Items().OfType( SCH_SYMBOL_T ) )
        {
            SCH_SYMBOL* symbol = static_cast<SCH_SYMBOL*>( item );
            wxString    ref = symbol->GetRef( &sheet, false );

            if( filtered && !wantedIds.contains( symbol->m_Uuid ) && !wantedRefs.contains( ref ) )
                continue;

            PlacedSymbolPins* out = response.add_symbols();
            out->mutable_symbol()->set_value( symbol->m_Uuid.AsStdString() );
            out->set_reference( ref.ToUTF8() );
            out->set_value( symbol->GetValue( &sheet, FOR_ERC_DRC ).ToUTF8() );
            out->set_footprint( symbol->GetFootprintFieldText( &sheet, FOR_ERC_DRC ).ToUTF8() );
            PackLibId( out->mutable_lib_id(), symbol->GetLibId() );
            out->set_unit( symbol->GetUnit() );
            PackSheetPath( *out->mutable_sheet(), sheet );
            PackBox2( *out->mutable_body_bbox(), symbol->GetBodyAndPinsBoundingBox(), schIUScale );

            for( SCH_PIN* pin : symbol->GetPins( &sheet ) )
            {
                PlacedPin* p = out->add_pins();
                p->set_number( pin->GetShownNumber().ToUTF8() );
                p->set_name( pin->GetShownName().ToUTF8() );
                PackVector2( *p->mutable_position(), pin->GetPosition(), schIUScale );
                p->set_exit_direction( exitDirection( pin->PinDrawOrient( symbol->GetTransform() ) ) );
                p->set_electrical_type( ToProtoEnum<ELECTRICAL_PINTYPE, types::ElectricalPinType>(
                        pin->GetType() ) );
                p->set_hidden( !pin->IsVisible() );

                if( auto it = netNames.find( { pin, sheetPath } ); it != netNames.end() )
                    p->set_net( it->second.ToUTF8() );
            }
        }
    }

    return response;
}


HANDLER_RESULT<ConnectPinsToNetResponse>
API_HANDLER_SCH::handleConnectPinsToNet( const HANDLER_CONTEXT<ConnectPinsToNet>& aCtx )
{
    if( !validateItemHeaderDocument( aCtx.Request.header() ) )
        return tl::unexpected( makeError( AS_UNHANDLED, "" ) );

    if( std::optional<ApiResponseStatus> busy = checkForBusy() )
        return tl::unexpected( *busy );

    PinConnectionStyle style = aCtx.Request.style();

    if( style == PCS_UNKNOWN )
        style = PCS_LOCAL_LABEL;

    wxString net = wxString::FromUTF8( aCtx.Request.net() );

    if( net.IsEmpty() && style != PCS_NO_CONNECT )
        return tl::unexpected( makeError( AS_BAD_REQUEST, "a net name is required" ) );

    int stub = schIUScale.MilsToIU( 100 );

    if( aCtx.Request.has_stub_length() )
        stub = UnpackDistance( aCtx.Request.stub_length(), schIUScale );

    if( stub < 0 )
        return tl::unexpected( makeError( AS_BAD_REQUEST, "stub_length must not be negative" ) );

    SCHEMATIC* sch = schematic();

    // Power symbols are loaded once and copied for every pin
    LIB_SYMBOL* powerLibSymbol = nullptr;
    LIB_ID      powerId;

    if( style == PCS_POWER_SYMBOL )
    {
        wxString lib = aCtx.Request.power_library().empty()
                               ? wxString( wxS( "power" ) )
                               : wxString::FromUTF8( aCtx.Request.power_library() );

        powerId = LIB_ID( lib, net );
        SYMBOL_LIBRARY_ADAPTER* adapter = PROJECT_SCH::SymbolLibAdapter( &project() );

        if( !adapter->IsLibraryLoaded( lib ) )
        {
            adapter->AsyncLoad();
            adapter->BlockUntilLoaded();
        }

        try
        {
            powerLibSymbol = adapter->LoadSymbol( powerId );
        }
        catch( const IO_ERROR& ioe )
        {
            return tl::unexpected( makeError( AS_BAD_REQUEST,
                                              fmt::format( "error loading power symbol '{}': {}",
                                                           powerId.Format().wx_str(),
                                                           ioe.What().utf8_string() ) ) );
        }

        if( !powerLibSymbol || !powerLibSymbol->IsPower() )
        {
            return tl::unexpected( makeError( AS_BAD_REQUEST,
                                              fmt::format( "no power symbol '{}'; use a global label for "
                                                           "this net instead",
                                                           powerId.Format().wx_str() ) ) );
        }
    }

    SCH_COMMIT*        commit = static_cast<SCH_COMMIT*>( getCurrentCommit( aCtx.ClientName ) );
    SCH_SHEET_LIST     hierarchy = sch->Hierarchy();
    SCH_REFERENCE_LIST existingRefs;
    hierarchy.GetSymbols( existingRefs, SYMBOL_FILTER_ALL );
    existingRefs.SortByReferenceOnly();

    ConnectPinsToNetResponse response;

    for( const PinReference& pinRef : aCtx.Request.pins() )
    {
        PinConnectionResult* result = response.add_results();
        *result->mutable_pin() = pinRef;

        wxString lookupError;
        auto     found = findPin( *sch, wxString::FromUTF8( pinRef.reference() ),
                                  wxString::FromUTF8( pinRef.pin() ), lookupError );

        if( !found )
        {
            result->set_ok( false );

            if( lookupError.IsEmpty() )
                result->set_error( fmt::format( "pin {}.{} not found", pinRef.reference(), pinRef.pin() ) );
            else
                result->set_error( lookupError.ToStdString() );

            continue;
        }

        auto& [pin, owner] = *found;
        SCH_SCREEN* screen = owner.sheet.LastScreen();
        VECTOR2I    start = pin->GetPosition();
        VECTOR2I    exit = exitVector( pin->PinDrawOrient( owner.symbol->GetTransform() ) );
        VECTOR2I    end = start + exit * stub;

        auto addItem =
                [&]( SCH_ITEM* aItem )
                {
                    commit->Add( aItem, screen );
                    result->add_created_items()->set_value( aItem->m_Uuid.AsStdString() );
                };

        if( style == PCS_NO_CONNECT )
        {
            addItem( new SCH_NO_CONNECT( start ) );
            result->set_ok( true );
            continue;
        }

        if( stub > 0 )
        {
            SCH_LINE* wire = new SCH_LINE( start, LAYER_WIRE );
            wire->SetEndPoint( end );
            addItem( wire );
        }

        switch( style )
        {
        case PCS_LOCAL_LABEL:
        case PCS_GLOBAL_LABEL:
        {
            SCH_LABEL_BASE* label = nullptr;

            if( style == PCS_GLOBAL_LABEL )
                label = new SCH_GLOBALLABEL( end, net );
            else
                label = new SCH_LABEL( end, net );

            label->SetSpinStyle( spinForExit( exit ) );
            addItem( label );
            break;
        }

        case PCS_POWER_SYMBOL:
        {
            SCH_SYMBOL* power = new SCH_SYMBOL( *powerLibSymbol, powerId, &owner.sheet, 1, 0, end );

            // Point the body of the power symbol away from the part: its pin must extend in the
            // same direction the stub left the part's pin.
            for( int orient : { SYM_ORIENT_0, SYM_ORIENT_90, SYM_ORIENT_180, SYM_ORIENT_270 } )
            {
                power->SetOrientation( orient );
                std::vector<SCH_PIN*> powerPins = power->GetPins( &owner.sheet );

                if( powerPins.empty() )
                    break;

                if( exitVector( powerPins.front()->PinDrawOrient( power->GetTransform() ) ) == -exit )
                    break;
            }

            power->SetPosition( end );
            AnnotateNewSymbol( power, { owner.sheet }, existingRefs, sch->Settings(), &hierarchy );
            addItem( power );
            break;
        }

        default:
            break;
        }

        result->set_ok( true );
    }

    if( !m_activeClients.contains( aCtx.ClientName ) )
        pushCurrentCommit( aCtx.ClientName, _( "Connected pins via API" ) );

    return response;
}


HANDLER_RESULT<CleanupSchematicWiringResponse>
API_HANDLER_SCH::handleCleanupSchematicWiring( const HANDLER_CONTEXT<CleanupSchematicWiring>& aCtx )
{
    if( HANDLER_RESULT<bool> validation = validateDocument( aCtx.Request.schematic() ); !validation )
        return tl::unexpected( validation.error() );

    if( std::optional<ApiResponseStatus> busy = checkForBusy() )
        return tl::unexpected( *busy );

    SCHEMATIC*  sch = schematic();
    SCH_COMMIT* commit = static_cast<SCH_COMMIT*>( getCurrentCommit( aCtx.ClientName ) );

    CleanupSchematicWiringResponse response;
    int                            junctionsAdded = 0;
    int                            wiresSplit = 0;

    SCH_SCREENS screens( sch->Root() );

    for( SCH_SCREEN* screen = screens.GetFirst(); screen; screen = screens.GetNext() )
    {
        // Every point where a junction may be needed: wire ends, pins and labels
        std::set<VECTOR2I> candidates;

        for( SCH_ITEM* item : screen->Items().OfType( SCH_LINE_T ) )
        {
            SCH_LINE* line = static_cast<SCH_LINE*>( item );

            if( !line->IsWire() && !line->IsBus() )
                continue;

            candidates.insert( line->GetStartPoint() );
            candidates.insert( line->GetEndPoint() );
        }

        for( SCH_ITEM* item : screen->Items().OfType( SCH_SYMBOL_T ) )
        {
            for( SCH_PIN* pin : static_cast<SCH_SYMBOL*>( item )->GetPins( nullptr ) )
                candidates.insert( pin->GetPosition() );
        }

        std::set<VECTOR2I> junctions;

        for( SCH_ITEM* item : screen->Items().OfType( SCH_JUNCTION_T ) )
            junctions.insert( item->GetPosition() );

        for( const VECTOR2I& pt : candidates )
        {
            if( junctions.contains( pt ) || !screen->IsExplicitJunctionNeeded( pt ) )
                continue;

            SCH_JUNCTION* junction = new SCH_JUNCTION( pt );
            commit->Add( junction, screen );
            junctions.insert( pt );
            junctionsAdded++;
        }

        // A wire passing through a junction must be split there to be connected
        for( const VECTOR2I& pt : junctions )
        {
            for( SCH_LINE* wire : screen->GetBusesAndWires( pt, true ) )
            {
                commit->Modify( wire, screen );
                SCH_LINE* newSegment = wire->BreakAt( commit, pt );
                screen->Append( newSegment );
                commit->Added( newSegment, screen );
                wiresSplit++;
            }
        }

        sch->CleanUp( commit, screen );
    }

    response.set_junctions_added( junctionsAdded );
    response.set_wires_split( wiresSplit );

    if( !m_activeClients.contains( aCtx.ClientName ) )
        pushCurrentCommit( aCtx.ClientName, _( "Cleaned up wiring via API" ) );

    return response;
}
