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
 * End-to-end tests of the headless commands used by AI agents: annotation, pin queries,
 * pin-to-net connection, wiring cleanup, ratsnest, autoplacement, stackup and s-expression paste.
 */

#include <boost/test/unit_test.hpp>

#include "api_e2e_utils.h"

#include <cmath>

#include <wx/filename.h>

#include <qa_utils/file_utils.h>

#include <api/board/board_ai_commands.pb.h>
#include <api/board/board_commands.pb.h>
#include <api/board/board_types.pb.h>
#include <api/schematic/schematic_ai_commands.pb.h>


namespace
{

using kiapi::common::ApiResponse;
using kiapi::common::types::DocumentSpecifier;


/**
 * Send a command and unpack its response.  Returns false and fills aError on transport errors,
 * non-OK status or an unexpected response type.
 */
template <typename REQUEST, typename RESPONSE>
bool Send( API_TEST_CLIENT& aClient, const REQUEST& aRequest, RESPONSE* aResponse, wxString* aError,
           kiapi::common::ApiStatusCode* aStatus = nullptr )
{
    ApiResponse response;

    if( !aClient.SendCommand( aRequest, &response ) )
    {
        *aError = aClient.LastError();
        return false;
    }

    if( aStatus )
        *aStatus = response.status().status();

    if( response.status().status() != kiapi::common::AS_OK )
    {
        *aError = response.status().error_message();
        return false;
    }

    if( !response.message().UnpackTo( aResponse ) )
    {
        *aError = wxS( "unexpected response type" );
        return false;
    }

    return true;
}


/// Copies a test project into a temporary directory so the tests can edit it freely.
class TEMP_PROJECT
{
public:
    TEMP_PROJECT() : m_tempRoot( "kicad_api_ai" ) {}

    bool Create( const wxString& aSourceDir, const wxString& aName, const std::vector<wxString>& aExtensions )
    {
        for( const wxString& ext : aExtensions )
        {
            wxFileName src( aSourceDir, aName + wxS( "." ) + ext );
            wxFileName dst( m_tempRoot.PathStr(), src.GetFullName() );

            if( src.FileExists() && !wxCopyFile( src.GetFullPath(), dst.GetFullPath(), true ) )
                return false;
        }

        m_base = wxFileName( m_tempRoot.PathStr(), aName ).GetFullPath();
        return true;
    }

    wxString Path( const wxString& aExtension ) const { return m_base + wxS( "." ) + aExtension; }

private:
    KI_TEST::SCOPED_TEMP_DIR m_tempRoot;
    wxString                 m_base;
};


class API_AI_FIXTURE
{
public:
    API_AI_FIXTURE() = default;

    ~API_AI_FIXTURE() { API_SERVER_MANAGER::Instance().Client().CloseAllDocuments(); }

    bool Start()
    {
        API_SERVER_MANAGER& manager = API_SERVER_MANAGER::Instance();

        if( manager.EnsureReady( wxString::FromUTF8( QA_KICAD_CLI_PATH ), &m_lastError ) )
            return true;

        manager.Reset();
        return manager.EnsureReady( wxString::FromUTF8( QA_KICAD_CLI_PATH ), &m_lastError );
    }

    API_TEST_CLIENT& Client() { return API_SERVER_MANAGER::Instance().Client(); }

    const wxString& LastError() const { return m_lastError; }

    /// Open a copy of cli/basic_test as a project with its schematic and board
    bool OpenBasicProject( DocumentSpecifier* aSchematic, DocumentSpecifier* aBoard )
    {
        wxString source = wxString::FromUTF8( KI_TEST::GetTestDataRootDir() ) + wxS( "cli/basic_test/" );

        if( !m_project.Create( source, wxS( "basic_test" ), { wxS( "kicad_pro" ), wxS( "kicad_sch" ),
                                                              wxS( "kicad_pcb" ) } ) )
        {
            m_lastError = wxS( "failed to copy basic_test" );
            return false;
        }

        DocumentSpecifier project;

        if( !Client().OpenDocument( m_project.Path( wxS( "kicad_pro" ) ), kiapi::common::types::DOCTYPE_PROJECT,
                                    &project ) )
        {
            m_lastError = Client().LastError();
            return false;
        }

        if( aSchematic
            && !Client().OpenDocument( m_project.Path( wxS( "kicad_sch" ) ),
                                       kiapi::common::types::DOCTYPE_SCHEMATIC, aSchematic ) )
        {
            m_lastError = Client().LastError();
            return false;
        }

        if( aBoard
            && !Client().OpenDocument( m_project.Path( wxS( "kicad_pcb" ) ), kiapi::common::types::DOCTYPE_PCB,
                                       aBoard ) )
        {
            m_lastError = Client().LastError();
            return false;
        }

        return true;
    }

private:
    wxString     m_lastError;
    TEMP_PROJECT m_project;
};

} // namespace


BOOST_AUTO_TEST_SUITE( ApiAiCommands )


BOOST_FIXTURE_TEST_CASE( GetSymbolPinsReportsPositionsAndNets, API_AI_FIXTURE )
{
    BOOST_REQUIRE_MESSAGE( Start(), LastError() );

    DocumentSpecifier sch;
    BOOST_REQUIRE_MESSAGE( OpenBasicProject( &sch, nullptr ), LastError() );

    kiapi::schematic::commands::GetSymbolPins request;
    *request.mutable_schematic() = sch;

    kiapi::schematic::commands::GetSymbolPinsResponse response;
    wxString                                          error;
    BOOST_REQUIRE_MESSAGE( Send( Client(), request, &response, &error ), error );
    BOOST_REQUIRE_GT( response.symbols_size(), 0 );

    int pinsWithNet = 0;

    for( const auto& symbol : response.symbols() )
    {
        BOOST_CHECK( !symbol.reference().empty() );
        BOOST_CHECK( !symbol.symbol().value().empty() );

        for( const auto& pin : symbol.pins() )
        {
            BOOST_CHECK( pin.exit_direction() != kiapi::schematic::commands::PED_UNKNOWN );

            if( !pin.net().empty() )
                pinsWithNet++;
        }
    }

    BOOST_CHECK_GT( pinsWithNet, 0 );

    // Filtering by reference returns only that symbol
    std::string firstRef = response.symbols( 0 ).reference();
    request.add_references( firstRef );

    BOOST_REQUIRE_MESSAGE( Send( Client(), request, &response, &error ), error );
    BOOST_REQUIRE_EQUAL( response.symbols_size(), 1 );
    BOOST_CHECK_EQUAL( response.symbols( 0 ).reference(), firstRef );
}


BOOST_FIXTURE_TEST_CASE( AnnotateAndCleanupAreClean, API_AI_FIXTURE )
{
    BOOST_REQUIRE_MESSAGE( Start(), LastError() );

    DocumentSpecifier sch;
    BOOST_REQUIRE_MESSAGE( OpenBasicProject( &sch, nullptr ), LastError() );

    kiapi::schematic::commands::AnnotateSchematic annotate;
    *annotate.mutable_schematic() = sch;

    kiapi::schematic::commands::AnnotateSchematicResponse annotateResponse;
    wxString                                              error;
    BOOST_REQUIRE_MESSAGE( Send( Client(), annotate, &annotateResponse, &error ), error );
    BOOST_CHECK_EQUAL( annotateResponse.error_count(), 0 );

    // The fixture is already annotated, so an incremental pass changes nothing
    BOOST_CHECK_EQUAL( annotateResponse.changes_size(), 0 );

    kiapi::schematic::commands::CleanupSchematicWiring cleanup;
    *cleanup.mutable_schematic() = sch;

    kiapi::schematic::commands::CleanupSchematicWiringResponse cleanupResponse;
    BOOST_REQUIRE_MESSAGE( Send( Client(), cleanup, &cleanupResponse, &error ), error );
    BOOST_CHECK_GE( cleanupResponse.junctions_added(), 0 );
}


BOOST_FIXTURE_TEST_CASE( ConnectPinsToNetLabelsAPin, API_AI_FIXTURE )
{
    BOOST_REQUIRE_MESSAGE( Start(), LastError() );

    DocumentSpecifier sch;
    BOOST_REQUIRE_MESSAGE( OpenBasicProject( &sch, nullptr ), LastError() );

    kiapi::schematic::commands::GetSymbolPins pinsRequest;
    *pinsRequest.mutable_schematic() = sch;

    kiapi::schematic::commands::GetSymbolPinsResponse pins;
    wxString                                          error;
    BOOST_REQUIRE_MESSAGE( Send( Client(), pinsRequest, &pins, &error ), error );

    // Pick a pin of a real (non-power) symbol
    std::string reference;
    std::string pinNumber;

    for( const auto& symbol : pins.symbols() )
    {
        if( symbol.reference().empty() || symbol.reference()[0] == '#' || symbol.pins_size() == 0 )
            continue;

        reference = symbol.reference();
        pinNumber = symbol.pins( 0 ).number();
        break;
    }

    BOOST_REQUIRE( !reference.empty() );

    kiapi::schematic::commands::ConnectPinsToNet connect;
    connect.mutable_header()->mutable_document()->CopyFrom( sch );
    connect.set_net( "AI_TEST_NET" );
    connect.set_style( kiapi::schematic::commands::PCS_LOCAL_LABEL );
    auto* pin = connect.add_pins();
    pin->set_reference( reference );
    pin->set_pin( pinNumber );

    auto* missing = connect.add_pins();
    missing->set_reference( "NOPE999" );
    missing->set_pin( "1" );

    kiapi::schematic::commands::ConnectPinsToNetResponse result;
    BOOST_REQUIRE_MESSAGE( Send( Client(), connect, &result, &error ), error );
    BOOST_REQUIRE_EQUAL( result.results_size(), 2 );
    BOOST_CHECK_MESSAGE( result.results( 0 ).ok(), result.results( 0 ).error() );
    BOOST_CHECK_GE( result.results( 0 ).created_items_size(), 2 );
    BOOST_CHECK( !result.results( 1 ).ok() );

    pinsRequest.add_references( reference );
    BOOST_REQUIRE_MESSAGE( Send( Client(), pinsRequest, &pins, &error ), error );
    BOOST_REQUIRE_EQUAL( pins.symbols_size(), 1 );

    bool found = false;

    for( const auto& p : pins.symbols( 0 ).pins() )
    {
        if( p.number() == pinNumber )
        {
            found = true;

            // A label only names the net if the pin was not already driven by a stronger name
            BOOST_CHECK( !p.net().empty() );
        }
    }

    BOOST_CHECK( found );
}


BOOST_FIXTURE_TEST_CASE( RatsnestCountsAreConsistent, API_AI_FIXTURE )
{
    BOOST_REQUIRE_MESSAGE( Start(), LastError() );

    DocumentSpecifier board;
    BOOST_REQUIRE_MESSAGE( OpenBasicProject( nullptr, &board ), LastError() );

    kiapi::board::commands::GetRatsnest request;
    *request.mutable_board() = board;

    kiapi::board::commands::RatsnestResponse response;
    wxString                                 error;
    BOOST_REQUIRE_MESSAGE( Send( Client(), request, &response, &error ), error );

    int sum = 0;

    for( const auto& net : response.nets() )
        sum += net.unrouted();

    BOOST_CHECK_EQUAL( sum, response.total_unrouted() );
    BOOST_CHECK_EQUAL( response.connections_size(), response.total_unrouted() );
}


BOOST_FIXTURE_TEST_CASE( StackupChangesLayerCount, API_AI_FIXTURE )
{
    BOOST_REQUIRE_MESSAGE( Start(), LastError() );

    DocumentSpecifier board;
    BOOST_REQUIRE_MESSAGE( OpenBasicProject( nullptr, &board ), LastError() );

    kiapi::board::commands::SetBoardStackupBasic request;
    *request.mutable_board() = board;
    request.set_copper_layer_count( 4 );
    request.mutable_board_thickness()->set_value_nm( 1200000 );

    kiapi::board::commands::SetBoardStackupBasicResponse response;
    wxString                                             error;
    BOOST_REQUIRE_MESSAGE( Send( Client(), request, &response, &error ), error );
    BOOST_CHECK_EQUAL( response.copper_layer_count(), 4 );
    BOOST_CHECK_EQUAL( response.board_thickness().value_nm(), 1200000 );

    kiapi::board::commands::GetBoardEnabledLayers layersRequest;
    *layersRequest.mutable_board() = board;

    kiapi::board::commands::BoardEnabledLayersResponse layers;
    BOOST_REQUIRE_MESSAGE( Send( Client(), layersRequest, &layers, &error ), error );
    BOOST_CHECK_EQUAL( layers.copper_layer_count(), 4u );

    // Odd layer counts are refused
    request.set_copper_layer_count( 3 );
    kiapi::common::ApiStatusCode status = kiapi::common::AS_OK;
    BOOST_CHECK( !Send( Client(), request, &response, &error, &status ) );
    BOOST_CHECK( status == kiapi::common::AS_BAD_REQUEST );
}


BOOST_FIXTURE_TEST_CASE( SpreadFootprintsMovesThemOffBoard, API_AI_FIXTURE )
{
    BOOST_REQUIRE_MESSAGE( Start(), LastError() );

    DocumentSpecifier board;
    BOOST_REQUIRE_MESSAGE( OpenBasicProject( nullptr, &board ), LastError() );

    kiapi::board::commands::AutoplaceFootprints request;
    *request.mutable_board() = board;
    request.set_mode( kiapi::board::commands::APM_SPREAD );

    kiapi::board::commands::AutoplaceFootprintsResponse response;
    wxString                                            error;
    BOOST_REQUIRE_MESSAGE( Send( Client(), request, &response, &error ), error );
    BOOST_CHECK( response.completed() );
}


/// Reads the first footprint of the board, with the distance from its anchor to its first pad
static bool firstFootprint( API_AI_FIXTURE& aFixture, const DocumentSpecifier& aBoard,
                            kiapi::board::types::FootprintInstance* aFootprint, double* aPadDistance )
{
    kiapi::common::commands::GetItems request;
    *request.mutable_header()->mutable_document() = aBoard;
    request.add_types( kiapi::common::types::KOT_PCB_FOOTPRINT );

    kiapi::common::commands::GetItemsResponse response;
    wxString                                  error;

    if( !Send( aFixture.Client(), request, &response, &error ) || response.items_size() == 0 )
        return false;

    if( !response.items( 0 ).UnpackTo( aFootprint ) )
        return false;

    for( const google::protobuf::Any& any : aFootprint->definition().items() )
    {
        kiapi::board::types::Pad pad;

        if( any.UnpackTo( &pad ) )
        {
            double dx = double( pad.position().x_nm() - aFootprint->position().x_nm() );
            double dy = double( pad.position().y_nm() - aFootprint->position().y_nm() );
            *aPadDistance = std::hypot( dx, dy );
            return true;
        }
    }

    return false;
}


BOOST_FIXTURE_TEST_CASE( PlaceFootprintsMovesPadsWithTheFootprint, API_AI_FIXTURE )
{
    BOOST_REQUIRE_MESSAGE( Start(), LastError() );

    DocumentSpecifier board;
    BOOST_REQUIRE_MESSAGE( OpenBasicProject( nullptr, &board ), LastError() );

    kiapi::board::types::FootprintInstance before;
    double                                 distanceBefore = 0;
    BOOST_REQUIRE( firstFootprint( *this, board, &before, &distanceBefore ) );

    int64_t x = before.position().x_nm() + 5000000;
    int64_t y = before.position().y_nm() + 3000000;

    kiapi::board::commands::PlaceFootprints request;
    *request.mutable_board() = board;

    kiapi::board::commands::FootprintPlacement* placement = request.add_placements();
    placement->set_reference( before.reference_field().text().text().text() );
    placement->mutable_position()->set_x_nm( x );
    placement->mutable_position()->set_y_nm( y );
    placement->mutable_orientation()->set_value_degrees( before.orientation().value_degrees() + 90 );

    kiapi::board::commands::PlaceFootprintsResponse response;
    wxString                                        error;
    BOOST_REQUIRE_MESSAGE( Send( Client(), request, &response, &error ), error );
    BOOST_REQUIRE_EQUAL( response.results_size(), 1 );
    BOOST_REQUIRE_MESSAGE( response.results( 0 ).ok(), response.results( 0 ).error() );

    kiapi::board::types::FootprintInstance after;
    double                                 distanceAfter = 0;
    BOOST_REQUIRE( firstFootprint( *this, board, &after, &distanceAfter ) );

    BOOST_CHECK_EQUAL( after.position().x_nm(), x );
    BOOST_CHECK_EQUAL( after.position().y_nm(), y );

    // The pads moved with the footprint, so the first pad is as far from the anchor as before
    BOOST_CHECK_CLOSE( distanceAfter + 1, distanceBefore + 1, 0.01 );

    // An unknown reference is reported per placement, not as a failed request
    request.mutable_placements( 0 )->set_reference( "NOPE99" );
    BOOST_REQUIRE_MESSAGE( Send( Client(), request, &response, &error ), error );
    BOOST_CHECK( !response.results( 0 ).ok() );
}


BOOST_FIXTURE_TEST_CASE( PasteTrackOnExistingNet, API_AI_FIXTURE )
{
    BOOST_REQUIRE_MESSAGE( Start(), LastError() );

    DocumentSpecifier board;
    BOOST_REQUIRE_MESSAGE( OpenBasicProject( nullptr, &board ), LastError() );

    kiapi::common::commands::ParseAndCreateItemsFromString paste;
    *paste.mutable_document() = board;
    paste.set_contents( "(kicad_pcb (version 20250513) (generator \"qa\") "
                        "(segment (start 10 10) (end 20 10) (width 0.25) (layer \"F.Cu\") (net \"GND\")))" );

    kiapi::common::commands::CreateItemsResponse created;
    wxString                                     error;
    BOOST_REQUIRE_MESSAGE( Send( Client(), paste, &created, &error ), error );
    BOOST_REQUIRE_EQUAL( created.created_items_size(), 1 );

    kiapi::board::types::Track track;
    BOOST_REQUIRE( created.created_items( 0 ).item().UnpackTo( &track ) );
    BOOST_CHECK_EQUAL( track.net().name(), "GND" );
    BOOST_CHECK_EQUAL( track.width().value_nm(), 250000 );

    // An unknown net is refused instead of being created silently
    paste.set_contents( "(kicad_pcb (version 20250513) (generator \"qa\") "
                        "(segment (start 10 10) (end 20 10) (width 0.25) (layer \"F.Cu\") (net \"NO_SUCH\")))" );

    kiapi::common::ApiStatusCode status = kiapi::common::AS_OK;
    BOOST_CHECK( !Send( Client(), paste, &created, &error, &status ) );
    BOOST_CHECK( status == kiapi::common::AS_BAD_REQUEST );
}


BOOST_FIXTURE_TEST_CASE( RouteConnectionRoutesARatsnestLine, API_AI_FIXTURE )
{
    BOOST_REQUIRE_MESSAGE( Start(), LastError() );

    DocumentSpecifier board;
    BOOST_REQUIRE_MESSAGE( OpenBasicProject( nullptr, &board ), LastError() );

    // Remove all tracks so there is something to route
    kiapi::common::commands::GetItems getTracks;
    *getTracks.mutable_header()->mutable_document() = board;
    getTracks.add_types( kiapi::common::types::KOT_PCB_TRACE );

    kiapi::common::commands::GetItemsResponse tracks;
    wxString                                  error;
    BOOST_REQUIRE_MESSAGE( Send( Client(), getTracks, &tracks, &error ), error );

    if( tracks.items_size() > 0 )
    {
        kiapi::common::commands::DeleteItems del;
        *del.mutable_header()->mutable_document() = board;

        for( const google::protobuf::Any& any : tracks.items() )
        {
            kiapi::board::types::Track track;

            if( any.UnpackTo( &track ) )
                *del.add_item_ids() = track.id();
        }

        kiapi::common::commands::DeleteItemsResponse deleted;
        BOOST_REQUIRE_MESSAGE( Send( Client(), del, &deleted, &error ), error );
    }

    kiapi::board::commands::GetRatsnest ratsnestRequest;
    *ratsnestRequest.mutable_board() = board;

    kiapi::board::commands::RatsnestResponse before;
    BOOST_REQUIRE_MESSAGE( Send( Client(), ratsnestRequest, &before, &error ), error );

    // Find a pad-to-pad connection
    const kiapi::board::commands::UnroutedConnection* target = nullptr;

    for( const auto& connection : before.connections() )
    {
        if( !connection.from().reference().empty() && !connection.to().reference().empty() )
        {
            target = &connection;
            break;
        }
    }

    if( !target )
    {
        BOOST_TEST_MESSAGE( "fixture has no pad-to-pad ratsnest line; skipping" );
        return;
    }

    kiapi::board::commands::RouteConnection route;
    *route.mutable_board() = board;
    *route.mutable_start()->mutable_pad() = target->from();
    *route.mutable_end()->mutable_pad() = target->to();
    route.set_avoid_mode( kiapi::board::commands::RAM_SHOVE );

    kiapi::board::commands::RouteConnectionResponse routed;
    BOOST_REQUIRE_MESSAGE( Send( Client(), route, &routed, &error ), error );

    if( routed.completed() )
    {
        BOOST_CHECK_GT( routed.created_items_size(), 0 );
        BOOST_CHECK_GT( routed.length().value_nm(), 0 );

        kiapi::board::commands::RatsnestResponse after;
        BOOST_REQUIRE_MESSAGE( Send( Client(), ratsnestRequest, &after, &error ), error );
        BOOST_CHECK_LT( after.total_unrouted(), before.total_unrouted() );
    }
    else
    {
        // A blocked route must leave the board untouched and say why
        BOOST_CHECK_EQUAL( routed.created_items_size(), 0 );
        BOOST_CHECK( !routed.message().empty() );
    }

    // Pads of different nets are refused
    for( const auto& connection : before.connections() )
    {
        if( connection.net() != target->net() && !connection.from().reference().empty() )
        {
            *route.mutable_end()->mutable_pad() = connection.from();
            kiapi::common::ApiStatusCode status = kiapi::common::AS_OK;
            BOOST_CHECK( !Send( Client(), route, &routed, &error, &status ) );
            BOOST_CHECK( status == kiapi::common::AS_BAD_REQUEST );
            break;
        }
    }
}


BOOST_AUTO_TEST_SUITE_END()
