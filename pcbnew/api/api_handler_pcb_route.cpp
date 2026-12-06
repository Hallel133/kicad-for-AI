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
 * @file api_handler_pcb_route.cpp
 * Headless single-connection routing with the PNS interactive router (RouteConnection).
 *
 * The router runs exactly as the "Route Single Track" tool does, but the clicks come from the
 * request: start item, waypoints (with optional layer changes through vias) and end item.  The
 * result is staged in the API client's commit, so it joins BeginCommit/EndCommit and undo.
 */

#include <api/api_enums.h>
#include <api/api_handler_pcb.h>
#include <api/api_utils.h>

#include <board.h>
#include <board_commit.h>
#include <board_design_settings.h>
#include <drc/drc_engine.h>
#include <footprint.h>
#include <netclass.h>
#include <netinfo.h>
#include <pad.h>
#include <pcb_track.h>

#include <fmt.h>

#include <cmath>

#include <router/pns_item.h>
#include <router/pns_kicad_iface.h>
#include <router/pns_node.h>
#include <router/pns_placement_algo.h>
#include <router/pns_router.h>
#include <router/pns_routing_settings.h>
#include <router/pns_sizes_settings.h>

using namespace kiapi::common;
using namespace kiapi::board::commands;


namespace
{

ApiResponseStatus routeError( ApiStatusCode aCode, const std::string& aMessage )
{
    ApiResponseStatus e;
    e.set_status( aCode );
    e.set_error_message( aMessage );
    return e;
}


/**
 * A router interface without a view or tool: router output goes into a caller-owned commit.
 *
 * Pads are never moved (component dragging is not used), so footprint offsets and group
 * bookkeeping of the interactive interface are dropped.
 */
class PNS_API_IFACE : public PNS_KICAD_IFACE
{
public:
    explicit PNS_API_IFACE( BOARD_COMMIT& aCommit ) :
            m_target( aCommit )
    {}

    void EraseView() override {}
    bool IsAnyLayerVisible( const PNS_LAYER_RANGE& aLayer ) const override { return true; }
    bool IsItemVisible( const PNS::ITEM* aItem ) const override { return true; }
    void HideItem( PNS::ITEM* aItem ) override {}

    void DisplayItem( const PNS::ITEM* aItem, int aClearance, bool aEdit = false,
                      int aFlags = 0 ) override
    {}

    void DisplayPathLine( const SHAPE_LINE_CHAIN& aLine, int aImportance ) override {}
    void DisplayRatline( const SHAPE_LINE_CHAIN& aRatline, PNS::NET_HANDLE aNet ) override {}

    EDA_UNITS GetUnits() const override { return EDA_UNITS::MM; }

    void AddItem( PNS::ITEM* aItem ) override
    {
        if( BOARD_CONNECTED_ITEM* boardItem = createBoardItem( aItem ) )
        {
            aItem->SetParent( boardItem );
            boardItem->ClearFlags();
            m_target.Add( boardItem );
            m_created.push_back( boardItem );
        }
    }

    void RemoveItem( PNS::ITEM* aItem ) override
    {
        if( aItem->OfKind( PNS::ITEM::SOLID_T ) )
            return;

        if( BOARD_ITEM* parent = aItem->Parent() )
            m_target.Remove( parent );
    }

    void UpdateItem( PNS::ITEM* aItem ) override
    {
        if( aItem->OfKind( PNS::ITEM::SOLID_T ) )
            return;

        modifyBoardItem( aItem, m_target );
    }

    void Commit() override
    {
        m_fpOffsets.clear();
        m_independentPads.clear();
        m_itemGroups.clear();
        m_removedItems.clear();
        m_replacementMap.clear();
    }

    /// Board items created by the last commit of the router
    const std::vector<BOARD_CONNECTED_ITEM*>& Created() const { return m_created; }

private:
    BOARD_COMMIT&                      m_target;
    std::vector<BOARD_CONNECTED_ITEM*> m_created;
};


struct RESOLVED_ENDPOINT
{
    VECTOR2I   position;
    PNS::ITEM* item = nullptr;
    PAD*       pad = nullptr;
    wxString   describe;
};


/**
 * Find the router item for an endpoint: a pad by footprint reference and number, or copper of
 * aNet (any net when null) at a position.
 */
std::optional<RESOLVED_ENDPOINT> resolveEndpoint( BOARD* aBoard, PNS::ROUTER& aRouter,
                                                  const RouteEndpoint& aEndpoint, PNS::NET_HANDLE aNet,
                                                  std::string* aError )
{
    RESOLVED_ENDPOINT out;

    if( aEndpoint.has_pad() )
    {
        wxString reference = wxString::FromUTF8( aEndpoint.pad().reference() );
        wxString number = wxString::FromUTF8( aEndpoint.pad().pad() );
        FOOTPRINT* footprint = aBoard->FindFootprintByReference( reference );

        if( !footprint )
        {
            *aError = fmt::format( "no footprint {}", reference.ToStdString() );
            return std::nullopt;
        }

        // Several pads can share a number (shield tabs, thermal pads); a position, when given, picks the nearest
        PAD*     pad = nullptr;
        VECTOR2I near;
        bool     hasNear = aEndpoint.pad().has_position();

        if( hasNear )
            near = UnpackVector2( aEndpoint.pad().position() );

        for( PAD* candidate : footprint->Pads() )
        {
            if( candidate->GetNumber() != number )
                continue;

            if( !pad || ( hasNear && ( candidate->GetPosition() - near ).EuclideanNorm()
                                             < ( pad->GetPosition() - near ).EuclideanNorm() ) )
            {
                pad = candidate;
            }
        }

        if( !pad )
        {
            *aError = fmt::format( "{} has no pad {}", reference.ToStdString(), number.ToStdString() );
            return std::nullopt;
        }

        out.pad = pad;
        out.position = pad->GetPosition();
        out.item = aRouter.GetWorld()->FindItemByParent( pad );
        out.describe = reference + wxS( "." ) + number;

        if( !out.item )
        {
            *aError = fmt::format( "pad {} is not routable copper", out.describe.ToStdString() );
            return std::nullopt;
        }

        return out;
    }

    if( !aEndpoint.has_position() )
    {
        *aError = "endpoint needs a pad or a position";
        return std::nullopt;
    }

    out.position = UnpackVector2( aEndpoint.position() );
    out.describe = wxString::Format( wxS( "(%.3f, %.3f) mm" ), pcbIUScale.IUTomm( out.position.x ),
                                     pcbIUScale.IUTomm( out.position.y ) );

    // Prefer joints (pads and vias), then track ends, of the wanted net
    const PNS::ITEM_SET hits = aRouter.GetWorld()->HitTest( out.position );
    int bestScore = -1;

    for( PNS::ITEM* item : hits.CItems() )
    {
        if( aNet && item->Net() != aNet )
            continue;

        int score = item->OfKind( PNS::ITEM::SOLID_T | PNS::ITEM::VIA_T ) ? 2
                    : item->OfKind( PNS::ITEM::SEGMENT_T | PNS::ITEM::ARC_T ) ? 1 : -1;

        if( score > bestScore )
        {
            bestScore = score;
            out.item = item;
        }
    }

    if( !out.item )
    {
        *aError = fmt::format( "no copper{} at {}", aNet ? " of the net" : "", out.describe.ToStdString() );
        return std::nullopt;
    }

    if( out.item->Parent() && out.item->Parent()->Type() == PCB_PAD_T )
        out.pad = static_cast<PAD*>( out.item->Parent() );

    return out;
}


/// References of footprints and nets of tracks close to a point, to explain a blocked route
std::vector<std::string> itemsNear( BOARD* aBoard, const VECTOR2I& aPoint, int aRadius, const NETINFO_ITEM* aOwnNet )
{
    std::set<std::string> found;
    BOX2I                 probe( aPoint - VECTOR2I( aRadius, aRadius ), VECTOR2I( 2 * aRadius, 2 * aRadius ) );

    for( FOOTPRINT* footprint : aBoard->Footprints() )
    {
        for( PAD* pad : footprint->Pads() )
        {
            if( pad->GetNet() == aOwnNet )
                continue;

            if( pad->GetBoundingBox().Intersects( probe ) )
                found.insert( ( footprint->GetReference() + wxS( "." ) + pad->GetNumber() ).ToStdString() );
        }
    }

    for( PCB_TRACK* track : aBoard->Tracks() )
    {
        if( track->GetNet() == aOwnNet )
            continue;

        if( track->GetBoundingBox().Intersects( probe ) )
            found.insert( fmt::format( "{} on net {}", track->Type() == PCB_VIA_T ? "via" : "track",
                                       track->GetNetname().ToStdString() ) );
    }

    return { found.begin(), found.end() };
}

} // namespace


HANDLER_RESULT<RouteConnectionResponse>
API_HANDLER_PCB::handleRouteConnection( const HANDLER_CONTEXT<RouteConnection>& aCtx )
{
    if( HANDLER_RESULT<bool> validation = validateDocument( aCtx.Request.board() ); !validation )
        return tl::unexpected( validation.error() );

    if( std::optional<ApiResponseStatus> busy = checkForBusy() )
        return tl::unexpected( *busy );

    BOARD* brd = board();

    // Clearances come from the DRC engine, which must know the current rules
    if( std::shared_ptr<DRC_ENGINE> drc = brd->GetDesignSettings().m_DRCEngine )
    {
        try
        {
            drc->InitEngine( brd->GetDesignRulesPath() );
        }
        catch( const PARSE_ERROR& )
        {
            return tl::unexpected( routeError( AS_BAD_REQUEST, "custom design rules do not compile" ) );
        }
    }

    BOARD_COMMIT* commit = static_cast<BOARD_COMMIT*>( getCurrentCommit( aCtx.ClientName ) );

    PNS_API_IFACE         iface( *commit );
    PNS::ROUTER           router;
    PNS::ROUTING_SETTINGS settings( nullptr, "" );

    iface.SetBoard( brd );
    router.SetInterface( &iface );
    router.ClearWorld();
    router.SyncWorld();

    settings.SetMode( aCtx.Request.avoid_mode() == RAM_SHOVE ? PNS::RM_Shove : PNS::RM_Walkaround );
    settings.SetRemoveLoops( false );
    settings.SetSuggestFinish( false );
    settings.SetSmartPads( true );
    settings.SetAllowDRCViolations( false );
    router.LoadSettings( &settings );
    router.SetMode( PNS::PNS_MODE_ROUTE_SINGLE );

    std::string error;
    std::optional<RESOLVED_ENDPOINT> start = resolveEndpoint( brd, router, aCtx.Request.start(), nullptr, &error );

    if( !start )
        return tl::unexpected( routeError( AS_BAD_REQUEST, "start: " + error ) );

    PNS::NET_HANDLE net = start->item->Net();

    if( !net || iface.GetNetCode( net ) <= 0 )
        return tl::unexpected( routeError( AS_BAD_REQUEST, "the start item has no net" ) );

    bool viaEnd = aCtx.Request.end_with_via();

    if( viaEnd && !aCtx.Request.end().has_position() )
        return tl::unexpected( routeError( AS_BAD_REQUEST, "end_with_via needs the end as a position" ) );

    // A via end needs no copper at the end position, so it is a free point with no item
    std::optional<RESOLVED_ENDPOINT> end;

    if( viaEnd )
    {
        end = RESOLVED_ENDPOINT();
        end->position = UnpackVector2( aCtx.Request.end().position() );
        end->describe = wxString::Format( wxS( "a via at (%.3f, %.3f) mm" ), pcbIUScale.IUTomm( end->position.x ),
                                          pcbIUScale.IUTomm( end->position.y ) );
    }
    else
    {
        end = resolveEndpoint( brd, router, aCtx.Request.end(), net, &error );
    }

    if( !end )
    {
        // Say clearly when the end exists but belongs to another net
        if( aCtx.Request.end().has_pad() )
        {
            if( std::optional<RESOLVED_ENDPOINT> other = resolveEndpoint( brd, router, aCtx.Request.end(), nullptr,
                                                                          &error ) )
            {
                return tl::unexpected( routeError(
                        AS_BAD_REQUEST, fmt::format( "{} is on net {}, not {}", other->describe.ToStdString(),
                                                     iface.GetNetName( other->item->Net() ).ToStdString(),
                                                     iface.GetNetName( net ).ToStdString() ) ) );
            }
        }

        return tl::unexpected( routeError( AS_BAD_REQUEST, "end: " + error ) );
    }

    if( end->item && end->item->Net() != net )
    {
        return tl::unexpected( routeError( AS_BAD_REQUEST,
                                           fmt::format( "{} is not on net {}", end->describe.ToStdString(),
                                                        iface.GetNetName( net ).ToStdString() ) ) );
    }

    // Start layer: as requested, else the pad's own layer for single-layer pads, else the top
    PCB_LAYER_ID startLayer = F_Cu;

    if( aCtx.Request.has_layer() )
        startLayer = FromProtoEnum<PCB_LAYER_ID, kiapi::board::types::BoardLayer>( aCtx.Request.layer() );
    else if( start->pad && start->pad->GetAttribute() == PAD_ATTRIB::SMD )
        startLayer = start->pad->GetPrincipalLayer();

    if( !IsCopperLayer( startLayer ) || !brd->IsLayerEnabled( startLayer ) )
        return tl::unexpected( routeError( AS_BAD_REQUEST, "layer is not an enabled copper layer" ) );

    int pnsStartLayer = iface.GetPNSLayerFromBoardLayer( startLayer );

    // A track started on a layer the start item is not on would only touch it, without connecting
    if( !start->item->Layers().Overlaps( pnsStartLayer ) )
    {
        return tl::unexpected( routeError( AS_BAD_REQUEST,
                                           fmt::format( "{} is not on {}; start on its own layer and change "
                                                        "layers with a waypoint",
                                                        start->describe.ToStdString(),
                                                        brd->GetLayerName( startLayer ).ToStdString() ) ) );
    }

    if( start->item == end->item )
    {
        return tl::unexpected( routeError( AS_BAD_REQUEST,
                                           fmt::format( "start and end are both {}",
                                                        start->describe.ToStdString() ) ) );
    }

    PNS::SIZES_SETTINGS sizes( router.Sizes() );
    iface.SetStartLayerFromPCBNew( startLayer );
    brd->GetDesignSettings().m_TempOverrideTrackWidth = false;
    iface.ImportSizes( sizes, start->item, nullptr, start->position );

    if( aCtx.Request.has_track_width() )
        sizes.SetTrackWidth( UnpackDistance( aCtx.Request.track_width() ) );

    if( aCtx.Request.has_via_diameter() )
        sizes.SetViaDiameter( UnpackDistance( aCtx.Request.via_diameter() ) );

    if( aCtx.Request.has_via_drill() )
        sizes.SetViaDrill( UnpackDistance( aCtx.Request.via_drill() ) );

    sizes.SetViaType( VIATYPE::THROUGH );
    sizes.ClearLayerPairs();
    sizes.AddLayerPair( iface.GetPNSLayerFromBoardLayer( F_Cu ), iface.GetPNSLayerFromBoardLayer( B_Cu ) );
    router.UpdateSizes( sizes );

    if( !router.StartRouting( start->position, start->item, pnsStartLayer ) )
    {
        return tl::unexpected( routeError( AS_BAD_REQUEST, fmt::format( "cannot start at {}: {}",
                                                                         start->describe.ToStdString(),
                                                                         router.FailureReason().ToStdString() ) ) );
    }

    RouteConnectionResponse response;
    NETINFO_ITEM*           ownNet = static_cast<NETINFO_ITEM*>( net );
    bool                    blocked = false;
    VECTOR2I                target;

    // Routes the head to a point and reports whether the head got there
    auto moveTo =
            [&]( const VECTOR2I& aPoint, PNS::ITEM* aEndItem ) -> bool
            {
                target = aPoint;
                router.Move( aPoint, aEndItem );
                return router.Placer() && router.Placer()->CurrentEnd() == aPoint;
            };

    for( const RouteWaypoint& waypoint : aCtx.Request.waypoints() )
    {
        VECTOR2I point = UnpackVector2( waypoint.position() );

        if( !moveTo( point, nullptr ) )
        {
            blocked = true;
            break;
        }

        int currentLayer = router.GetCurrentLayer();
        int wantedLayer = currentLayer;

        if( waypoint.has_layer() )
        {
            PCB_LAYER_ID layer = FromProtoEnum<PCB_LAYER_ID, kiapi::board::types::BoardLayer>( waypoint.layer() );

            if( !IsCopperLayer( layer ) || !brd->IsLayerEnabled( layer ) )
            {
                router.StopRouting();
                return tl::unexpected( routeError( AS_BAD_REQUEST,
                                                   "waypoint layer is not an enabled copper layer" ) );
            }

            wantedLayer = iface.GetPNSLayerFromBoardLayer( layer );
        }

        if( wantedLayer != currentLayer )
        {
            // Through via at the waypoint, then continue on the new layer
            if( !router.IsPlacingVia() )
                router.ToggleViaPlacement();

            if( !moveTo( point, nullptr ) )
            {
                response.set_message( "no room for a via at the waypoint" );
                blocked = true;
                break;
            }

            router.FixRoute( point, nullptr, false, false );

            if( router.IsPlacingVia() )
                router.ToggleViaPlacement();

            router.SwitchLayer( wantedLayer );
            router.Move( point, nullptr );
        }
        else
        {
            router.FixRoute( point, nullptr, false, false );
        }
    }

    if( !blocked && viaEnd )
    {
        // Route to the point, then turn the end into a via
        if( !moveTo( end->position, nullptr ) )
        {
            blocked = true;
        }
        else
        {
            if( !router.IsPlacingVia() )
                router.ToggleViaPlacement();

            if( !moveTo( end->position, nullptr ) )
            {
                response.set_message( "no room for a via at the end" );
                blocked = true;
            }
        }
    }
    // Reaching the end point is not enough: the head must also be on a layer of the end item, or the track
    // would stop on top of it without connecting
    else if( !blocked
             && ( !moveTo( end->position, end->item )
                  || !end->item->Layers().Overlaps( router.GetCurrentLayer() ) ) )
    {
        blocked = true;

        if( !end->item->Layers().Overlaps( router.GetCurrentLayer() ) )
        {
            response.set_message( fmt::format( "{} is not on {}: add a waypoint with a layer change before it",
                                               end->describe.ToStdString(),
                                               brd->GetLayerName( iface.GetBoardLayerFromPNSLayer(
                                                       router.GetCurrentLayer() ) ).ToStdString() ) );
        }
    }

    VECTOR2I reached = router.Placer() ? router.Placer()->CurrentEnd() : start->position;
    PackVector2( *response.mutable_reached(), reached );

    if( blocked )
    {
        if( response.message().empty() )
        {
            response.set_message( fmt::format( "blocked at ({:.3f}, {:.3f}) mm on the way to ({:.3f}, {:.3f}) mm",
                                               pcbIUScale.IUTomm( reached.x ), pcbIUScale.IUTomm( reached.y ),
                                               pcbIUScale.IUTomm( target.x ), pcbIUScale.IUTomm( target.y ) ) );
        }

        // Look a little ahead of the blocking point for the obstacle
        VECTOR2I ahead = reached;

        if( target != reached )
            ahead = reached + ( target - reached ).Resize( pcbIUScale.mmToIU( 0.5 ) );

        for( const std::string& name : itemsNear( brd, ahead, sizes.TrackWidth() + pcbIUScale.mmToIU( 0.5 ),
                                                  ownNet ) )
        {
            response.add_blocked_by( name );
        }

        if( !aCtx.Request.allow_partial() )
        {
            router.StopRouting();
            response.set_completed( false );
            return response;
        }

        router.FixRoute( reached, nullptr, true, false );
    }
    else
    {
        router.FixRoute( end->position, viaEnd ? nullptr : end->item, true, false );
    }

    router.CommitRouting();

    long long length = 0;
    int       vias = 0;

    for( BOARD_CONNECTED_ITEM* item : iface.Created() )
    {
        response.add_created_items()->set_value( item->m_Uuid.AsStdString() );

        if( item->Type() == PCB_VIA_T )
            vias++;
        else if( item->Type() == PCB_TRACE_T || item->Type() == PCB_ARC_T )
            length += static_cast<PCB_TRACK*>( item )->GetLength();
    }

    response.set_completed( !blocked );
    response.mutable_length()->set_value_nm( length );
    response.set_via_count( vias );

    if( !blocked )
        response.set_message( "routed" );

    if( !m_activeClients.contains( aCtx.ClientName ) )
        pushCurrentCommit( aCtx.ClientName, _( "Routed connection via API" ) );

    return response;
}


HANDLER_RESULT<PlaceStitchingViaResponse>
API_HANDLER_PCB::handlePlaceStitchingVia( const HANDLER_CONTEXT<PlaceStitchingVia>& aCtx )
{
    if( HANDLER_RESULT<bool> validation = validateDocument( aCtx.Request.board() ); !validation )
        return tl::unexpected( validation.error() );

    if( std::optional<ApiResponseStatus> busy = checkForBusy() )
        return tl::unexpected( *busy );

    BOARD*        brd = board();
    NETINFO_ITEM* net = brd->FindNet( wxString::FromUTF8( aCtx.Request.net() ) );

    if( !net || net->GetNetCode() <= 0 )
        return tl::unexpected( routeError( AS_BAD_REQUEST, fmt::format( "no net {}", aCtx.Request.net() ) ) );

    // Clearances come from the DRC engine, which must know the current rules
    if( std::shared_ptr<DRC_ENGINE> drc = brd->GetDesignSettings().m_DRCEngine )
    {
        try
        {
            drc->InitEngine( brd->GetDesignRulesPath() );
        }
        catch( const PARSE_ERROR& )
        {
            return tl::unexpected( routeError( AS_BAD_REQUEST, "custom design rules do not compile" ) );
        }
    }

    BOARD_COMMIT* commit = static_cast<BOARD_COMMIT*>( getCurrentCommit( aCtx.ClientName ) );

    PNS_API_IFACE iface( *commit );
    PNS::ROUTER   router;

    iface.SetBoard( brd );
    router.SetInterface( &iface );
    router.ClearWorld();
    router.SyncWorld();

    const NETCLASS* netclass = net->GetNetClass();
    int diameter = aCtx.Request.has_via_diameter() ? UnpackDistance( aCtx.Request.via_diameter() )
                                                   : netclass ? netclass->GetViaDiameter() : -1;
    int drill = aCtx.Request.has_via_drill() ? UnpackDistance( aCtx.Request.via_drill() )
                                             : netclass ? netclass->GetViaDrill() : -1;

    if( diameter <= 0 || drill <= 0 || drill >= diameter )
        return tl::unexpected( routeError( AS_BAD_REQUEST, "no valid via diameter and drill" ) );

    VECTOR2I center = UnpackVector2( aCtx.Request.position() );
    int radius = aCtx.Request.has_search_radius() ? UnpackDistance( aCtx.Request.search_radius() )
                                                  : pcbIUScale.mmToIU( 1 );
    int step = pcbIUScale.mmToIU( 0.1 );

    PNS_LAYER_RANGE layers( iface.GetPNSLayerFromBoardLayer( F_Cu ), iface.GetPNSLayerFromBoardLayer( B_Cu ) );
    std::optional<VECTOR2I> spot;

    // Rings of candidates around the position, nearest first
    for( int ring = 0; ring <= radius && !spot; ring += step )
    {
        int count = ring == 0 ? 1 : std::max( 8, int( 2 * M_PI * ring / step ) );

        for( int ii = 0; ii < count && !spot; ++ii )
        {
            double   angle = 2 * M_PI * ii / count;
            VECTOR2I candidate = center + VECTOR2I( KiROUND( ring * std::cos( angle ) ),
                                                    KiROUND( ring * std::sin( angle ) ) );

            PNS::VIA via( candidate, layers, diameter, drill, net, VIATYPE::THROUGH );

            if( !router.GetWorld()->CheckColliding( &via ) )
                spot = candidate;
        }
    }

    PlaceStitchingViaResponse response;

    if( !spot )
    {
        response.set_placed( false );
        response.set_message( fmt::format( "no room for a {:.2f} mm via within {:.2f} mm",
                                           pcbIUScale.IUTomm( diameter ), pcbIUScale.IUTomm( radius ) ) );
        return response;
    }

    PCB_VIA* via = new PCB_VIA( brd );
    via->SetPosition( *spot );
    via->SetViaType( VIATYPE::THROUGH );
    via->SetLayerPair( F_Cu, B_Cu );
    via->SetWidth( diameter );
    via->SetDrill( drill );
    via->SetNet( net );
    commit->Add( via );

    response.set_placed( true );
    PackVector2( *response.mutable_position(), *spot );
    response.mutable_via()->set_value( via->m_Uuid.AsStdString() );

    if( !m_activeClients.contains( aCtx.ClientName ) )
        pushCurrentCommit( aCtx.ClientName, _( "Placed stitching via via API" ) );

    return response;
}

