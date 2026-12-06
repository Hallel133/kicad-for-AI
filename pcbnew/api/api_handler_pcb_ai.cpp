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
 * @file api_handler_pcb_ai.cpp
 * Higher-level board commands for automated clients (see board_ai_commands.proto).
 * Every handler here works without an editor frame so it can run under kicad-cli api-server.
 */

#include <api/api_handler_pcb.h>
#include <api/api_enums.h>
#include <api/api_utils.h>

#include <autorouter/ar_autoplacer.h>
#include <autorouter/spread_footprints.h>
#include <board.h>
#include <board_commit.h>
#include <board_design_settings.h>
#include <board_stackup_manager/board_stackup.h>
#include <connectivity/connectivity_algo.h>
#include <connectivity/connectivity_data.h>
#include <footprint.h>
#include <pad.h>

#include <fmt.h>

using namespace kiapi::common;
using namespace kiapi::board::commands;


namespace
{

ApiResponseStatus makeError( ApiStatusCode aCode, const std::string& aMessage )
{
    ApiResponseStatus e;
    e.set_status( aCode );
    e.set_error_message( aMessage );
    return e;
}


void packEndpoint( RatsnestEndpoint* aOut, const BOARD_CONNECTED_ITEM* aItem, const VECTOR2I& aPos )
{
    PackVector2( *aOut->mutable_position(), aPos );

    if( !aItem )
        return;

    aOut->mutable_item()->set_value( aItem->m_Uuid.AsStdString() );

    if( aItem->Type() == PCB_PAD_T )
    {
        const PAD* pad = static_cast<const PAD*>( aItem );
        aOut->set_pad( pad->GetNumber().ToUTF8() );

        if( const FOOTPRINT* fp = pad->GetParentFootprint() )
            aOut->set_reference( fp->GetReference().ToUTF8() );
    }
}

} // namespace


HANDLER_RESULT<RatsnestResponse> API_HANDLER_PCB::handleGetRatsnest( const HANDLER_CONTEXT<GetRatsnest>& aCtx )
{
    if( HANDLER_RESULT<bool> validation = validateDocument( aCtx.Request.board() ); !validation )
        return tl::unexpected( validation.error() );

    if( std::optional<ApiResponseStatus> busy = checkForBusy() )
        return tl::unexpected( *busy );

    BOARD* brd = board();

    std::set<wxString> wanted;

    for( const std::string& net : aCtx.Request.nets() )
        wanted.insert( wxString::FromUTF8( net ) );

    // Rebuild from scratch, as DRC does: incremental updates after zone fills and many small edits can leave
    // stale clusters, and the agent must see the same unconnected items that DRC will report
    brd->BuildConnectivity();

    std::shared_ptr<CONNECTIVITY_DATA> connectivity = brd->GetConnectivity();
    connectivity->RecalculateRatsnest();

    RatsnestResponse         response;
    std::map<wxString, int>  perNet;
    int                      total = 0;

    connectivity->RunOnUnconnectedEdges(
            [&]( CN_EDGE& aEdge )
            {
                if( !aEdge.GetSourceNode() || !aEdge.GetTargetNode() || !aEdge.IsVisible() )
                    return true;

                const BOARD_CONNECTED_ITEM* source = aEdge.GetSourceNode()->Parent();
                const BOARD_CONNECTED_ITEM* target = aEdge.GetTargetNode()->Parent();

                if( !source || !target )
                    return true;

                wxString net = source->GetNetname();

                if( !wanted.empty() && !wanted.contains( net ) )
                    return true;

                UnroutedConnection* conn = response.add_connections();
                conn->set_net( net.ToUTF8() );
                packEndpoint( conn->mutable_from(), source, aEdge.GetSourcePos() );
                packEndpoint( conn->mutable_to(), target, aEdge.GetTargetPos() );
                PackDistance( *conn->mutable_length(), static_cast<int>( aEdge.GetLength() ) );

                perNet[net]++;
                total++;
                return true;
            } );

    for( const auto& [net, count] : perNet )
    {
        NetRatsnestSummary* summary = response.add_nets();
        summary->set_net( net.ToUTF8() );
        summary->set_unrouted( count );
    }

    response.set_total_unrouted( total );
    return response;
}


HANDLER_RESULT<AutoplaceFootprintsResponse>
API_HANDLER_PCB::handleAutoplaceFootprints( const HANDLER_CONTEXT<AutoplaceFootprints>& aCtx )
{
    if( HANDLER_RESULT<bool> validation = validateDocument( aCtx.Request.board() ); !validation )
        return tl::unexpected( validation.error() );

    if( std::optional<ApiResponseStatus> busy = checkForBusy() )
        return tl::unexpected( *busy );

    BOARD* brd = board();

    std::set<wxString> wanted;

    for( const std::string& ref : aCtx.Request.references() )
        wanted.insert( wxString::FromUTF8( ref ) );

    std::vector<FOOTPRINT*> footprints;

    for( FOOTPRINT* fp : brd->Footprints() )
    {
        if( fp->IsLocked() )
            continue;

        if( !wanted.empty() && !wanted.contains( fp->GetReference() ) )
            continue;

        footprints.push_back( fp );
    }

    AutoplaceFootprintsResponse response;

    if( footprints.empty() )
    {
        response.set_completed( true );
        response.set_message( "no unlocked footprints matched" );
        return response;
    }

    BOARD_COMMIT* commit = static_cast<BOARD_COMMIT*>( getCurrentCommit( aCtx.ClientName ) );

    if( aCtx.Request.mode() == APM_AUTOPLACE )
    {
        if( brd->GetBoardEdgesBoundingBox().GetWidth() == 0 )
        {
            return tl::unexpected( makeError( AS_BAD_REQUEST,
                                              "autoplace needs a board outline on Edge.Cuts" ) );
        }

        AR_AUTOPLACER autoplacer( brd );
        AR_RESULT     result = autoplacer.AutoplaceFootprints( footprints, commit, false );

        response.set_completed( result == AR_COMPLETED );
        response.set_message( result == AR_COMPLETED ? "completed" : "autoplacer did not complete" );
    }
    else
    {
        VECTOR2I origin;

        if( aCtx.Request.has_origin() )
        {
            origin = UnpackVector2( aCtx.Request.origin() );
        }
        else
        {
            BOX2I bbox = brd->GetBoardEdgesBoundingBox();
            origin = bbox.GetWidth() > 0 ? VECTOR2I( bbox.GetRight() + pcbIUScale.mmToIU( 5 ), bbox.GetTop() )
                                         : VECTOR2I( 0, 0 );
        }

        int gap = aCtx.Request.has_gap() ? UnpackDistance( aCtx.Request.gap() ) : pcbIUScale.mmToIU( 1 );

        for( FOOTPRINT* fp : footprints )
            commit->Modify( fp );

        SpreadFootprints( &footprints, origin, true, gap, gap * 2 );
        response.set_completed( true );
        response.set_message( "spread" );
    }

    response.set_placed( static_cast<int>( footprints.size() ) );

    if( !m_activeClients.contains( aCtx.ClientName ) )
        pushCurrentCommit( aCtx.ClientName, _( "Placed footprints via API" ) );

    return response;
}


HANDLER_RESULT<PlaceFootprintsResponse>
API_HANDLER_PCB::handlePlaceFootprints( const HANDLER_CONTEXT<PlaceFootprints>& aCtx )
{
    if( HANDLER_RESULT<bool> validation = validateDocument( aCtx.Request.board() ); !validation )
        return tl::unexpected( validation.error() );

    if( std::optional<ApiResponseStatus> busy = checkForBusy() )
        return tl::unexpected( *busy );

    BOARD*                  brd = board();
    BOARD_COMMIT*           commit = static_cast<BOARD_COMMIT*>( getCurrentCommit( aCtx.ClientName ) );
    PlaceFootprintsResponse response;

    for( const FootprintPlacement& placement : aCtx.Request.placements() )
    {
        FootprintPlacementResult* result = response.add_results();
        result->set_reference( placement.reference() );

        FOOTPRINT* fp = brd->FindFootprintByReference( wxString::FromUTF8( placement.reference() ) );

        if( !fp )
        {
            result->set_ok( false );
            result->set_error( fmt::format( "footprint {} not found", placement.reference() ) );
            continue;
        }

        PCB_LAYER_ID side = fp->GetLayer();

        if( placement.has_layer() )
        {
            side = FromProtoEnum<PCB_LAYER_ID, kiapi::board::types::BoardLayer>( placement.layer() );

            if( side != F_Cu && side != B_Cu )
            {
                result->set_ok( false );
                result->set_error( "layer must be F_Cu or B_Cu" );
                continue;
            }
        }

        commit->Modify( fp );

        // Flip about the anchor first, so the requested position and orientation apply to the final side
        if( side != fp->GetLayer() )
            fp->Flip( fp->GetPosition(), FLIP_DIRECTION::LEFT_RIGHT );

        if( placement.has_orientation() )
            fp->SetOrientation( EDA_ANGLE( placement.orientation().value_degrees(), DEGREES_T ) );

        if( placement.has_position() )
            fp->SetPosition( UnpackVector2( placement.position() ) );

        if( placement.has_locked() )
            fp->SetLocked( placement.locked() == kiapi::common::types::LS_LOCKED );

        result->set_ok( true );
        PackVector2( *result->mutable_position(), fp->GetPosition() );
        result->mutable_orientation()->set_value_degrees( fp->GetOrientation().AsDegrees() );
        result->set_layer( ToProtoEnum<PCB_LAYER_ID, kiapi::board::types::BoardLayer>( fp->GetLayer() ) );
        PackBox2( *result->mutable_bounding_box(), fp->GetBoundingBox( false ) );
    }

    if( !m_activeClients.contains( aCtx.ClientName ) )
        pushCurrentCommit( aCtx.ClientName, _( "Placed footprints via API" ) );

    return response;
}


HANDLER_RESULT<SetBoardStackupBasicResponse>
API_HANDLER_PCB::handleSetBoardStackupBasic( const HANDLER_CONTEXT<SetBoardStackupBasic>& aCtx )
{
    if( HANDLER_RESULT<bool> validation = validateDocument( aCtx.Request.board() ); !validation )
        return tl::unexpected( validation.error() );

    if( std::optional<ApiResponseStatus> busy = checkForBusy() )
        return tl::unexpected( *busy );

    int count = static_cast<int>( aCtx.Request.copper_layer_count() );

    if( count < 2 || count % 2 != 0 || count > MAX_CU_LAYERS )
    {
        return tl::unexpected( makeError( AS_BAD_REQUEST,
                                          fmt::format( "copper_layer_count must be an even number between "
                                                       "2 and {}", MAX_CU_LAYERS ) ) );
    }

    int thickness = aCtx.Request.has_board_thickness() ? UnpackDistance( aCtx.Request.board_thickness() )
                                                       : pcbIUScale.mmToIU( 1.6 );

    if( thickness < pcbIUScale.mmToIU( 0.2 ) || thickness > pcbIUScale.mmToIU( 10 ) )
        return tl::unexpected( makeError( AS_BAD_REQUEST, "board_thickness must be between 0.2 and 10 mm" ) );

    BOARD*                 brd = board();
    BOARD_DESIGN_SETTINGS& bds = brd->GetDesignSettings();

    LSET previous = brd->GetEnabledLayers();
    LSET enabled = previous;
    enabled &= ~LSET::AllCuMask();
    enabled |= LSET::AllCuMask( count );

    for( PCB_LAYER_ID layer : previous )
    {
        if( !enabled[layer] && brd->HasItemsOnLayer( layer ) )
            brd->RemoveAllItemsOnLayer( layer );
    }

    brd->SetEnabledLayers( enabled );
    brd->SetVisibleLayers( brd->GetVisibleLayers() | enabled );
    bds.SetBoardThickness( thickness );

    BOARD_STACKUP& stackup = bds.GetStackupDescriptor();
    stackup.RemoveAll();
    stackup.BuildDefaultStackupList( &bds, count );
    bds.m_HasStackup = true;

    onModified();

    SetBoardStackupBasicResponse response;
    response.set_copper_layer_count( brd->GetCopperLayerCount() );
    PackDistance( *response.mutable_board_thickness(), bds.GetBoardThickness() );
    return response;
}
