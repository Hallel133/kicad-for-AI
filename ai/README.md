# kicad-mcp: KiCad for AI agents

An MCP server that lets AI agents (Claude Code, Claude Desktop, Cursor, any MCP client) design a printed circuit
board from an empty folder to a manufacturing package. It drives a **headless KiCad**: the `kicad-cli api-server`
of this fork, which has extra API commands added for agents. There is no GUI, no screen scraping and no
computer use.

```
MCP client ──stdio/HTTP──> kicad-mcp (Python) ──protobuf/NNG──> kicad-cli api-server (C++, this fork)
                              │                                    └ schematic + board editing, ERC/DRC,
                              ├ library search index (SQLite FTS)    annotation, autoplace, exports
                              ├ checkpoints + rollback
                              └ Freerouting (autorouter), kicad-cli exports
```

## Why this works better than scripting KiCad directly

| Problem | What kicad-mcp does |
|---|---|
| Agents corrupt documents | Every edit runs as a transaction. The project files are checkpointed, the edit runs inside an API commit, then the result is saved and validated. Any failure drops the commit and restores the checkpoint. `undo` restores any earlier checkpoint. |
| Features that only exist in the GUI | New headless C++ commands: annotate, connect pins to a net, wiring cleanup with junctions, ratsnest query, autoplacement, stackup and layer count, headless interactive routing (PNS), s-expression paste of tracks, vias and zones. |
| Drawing wires is error-prone | `connect_pins(net, ["U1.VIN", "C1.1"])` puts an exact stub and label on each pin, oriented away from the body, using the pin's real position from KiCad. |
| Agents can't see what they made | `render_schematic` and `render_board` (2D or 3D) return images. |
| Routing a real board | The agent routes and KiCad's own interactive router (PNS) does the geometry, headless. `route_connection("U1.2", "C3.1", waypoints=[[x, y, "B.Cu"]])` is a click-route: DRC-clean, it walks around obstacles or shoves them, and it reports exactly where and why it is blocked. `route_nets` routes the rest shortest-first with fallback strategies. Freerouting (`autoroute`) is only a last resort for simple boards. |
| Footprints that break board-wide rules | `set_custom_rule` writes a scoped DRC rule to the project's `.kicad_dru`, e.g. a smaller hole clearance for one connector only, so the rest of the board keeps the fab's limits. |
| Finishing the board | `run_drc` with schematic parity and unrouted count, then `export_fab_package` for JLCPCB or PCBWay: Gerbers, drill, BOM, CPL, PDF, STEP, plus a copy downgraded for KiCad 10 or 9. |

## Tools

| Group | Tools |
|---|---|
| Project | `create_project`, `open_project`, `project_status`, `close_project` |
| Libraries | `search_symbols`, `get_symbol_info`, `search_footprints`, `get_footprint_info` |
| Schematic | `add_symbol`, `edit_symbol`, `list_symbols`, `get_symbol_pins`, `connect_pins`, `mark_no_connect`, `add_wire`, `add_label`, `annotate`, `cleanup_wiring`, `get_netlist`, `delete_items` |
| Checks | `run_erc`, `run_drc` |
| Board | `update_pcb_from_schematic`, `set_board_outline`, `set_stackup`, `set_design_rules`, `set_netclass`, `set_custom_rule`, `list_custom_rules`, `remove_custom_rule` |
| Placement | `list_footprints`, `place_footprint`, `auto_place`, `get_ratsnest` |
| Routing | `route_connection`, `route_nets`, `add_track`, `add_via`, `add_zone`, `refill_zones`, `delete_tracks`, `autoroute` |
| Visual | `render_schematic`, `render_board` |
| Output | `export_fab_package` |
| History | `list_checkpoints`, `undo` |

There is also a prompt, `design_pcb(requirements)`, that walks through the full flow. Two resources are
provided: `kicad://docs/agent-guide` and `kicad://project/status`.

## Running it

### Docker (Linux, and macOS through Docker Desktop)

```bash
docker build -f ai/docker/Dockerfile -t kicad-for-ai-mcp .
```

The image contains the KiCad fork, the KiCad symbol and footprint libraries, Java with Freerouting, and the
server. Projects live in the mounted `/work` folder. Use paths such as `/work/my_board` in tool calls.

### Native

1. Build this fork, or download the macOS artifact from the `kicad-mcp macOS build` workflow.
2. Install the server:

   ```bash
   cd ai && pip install grpcio-tools && python -m kicad_mcp.proto_gen && pip install .
   ```

3. Point the server at the binaries:

   | Variable | Meaning |
   |---|---|
   | `KICAD_CLI` | Path to this fork's `kicad-cli`. Required, because a stock KiCad 9/10 `kicad-cli` has no `api-server`. |
   | `KICAD10_SYMBOL_DIR`, `KICAD10_FOOTPRINT_DIR` | Library folders. Defaults to the KiCad.app libraries on macOS. |
   | `FREEROUTING_JAR` | Path to `freerouting.jar` (Java 21). Only needed for `autoroute`. |
   | `KICAD_MCP_CACHE` | Where the library index is kept (default `~/.cache/kicad-mcp`). |

### Client configuration

**Claude Code**

```bash
claude mcp add kicad -- docker run -i --rm -v "$HOME/pcb:/work" kicad-for-ai-mcp
```

or, native:

```bash
claude mcp add kicad --env KICAD_CLI=/opt/kicad-ai/bin/kicad-cli -- kicad-mcp
```

**Claude Desktop** (`~/Library/Application Support/Claude/claude_desktop_config.json`)

```json
{
  "mcpServers": {
    "kicad": {
      "command": "docker",
      "args": ["run", "-i", "--rm", "-v", "/Users/you/pcb:/work", "kicad-for-ai-mcp"]
    }
  }
}
```

**Cursor** (`.cursor/mcp.json`)

```json
{
  "mcpServers": {
    "kicad": {
      "command": "kicad-mcp",
      "env": { "KICAD_CLI": "/opt/kicad-ai/bin/kicad-cli", "FREEROUTING_JAR": "/opt/freerouting/freerouting.jar" }
    }
  }
}
```

**HTTP** (shared or remote): run `kicad-mcp --http 8765`, then connect clients to `http://host:8765/mcp`.

## Files written to a project

| Path | Content |
|---|---|
| `<project>/.kicad-mcp-backups/history/NNNN/` | Checkpoints. The last 50 are kept. |
| `<project>/.kicad-mcp-backups/render/` | Rendered images. |
| `<project>/fab/<timestamp>/` | Gerbers and drill zip, `bom.csv`, `cpl-<fab>.csv`, schematic PDF, STEP, and `kicad-10.0/` (the downgraded copy). |

## Tests

```bash
cd ai && pytest -q                    # unit tests; the e2e tests skip without the fork's kicad-cli
KICAD_CLI=/opt/kicad-ai/bin/kicad-cli pytest -q -m e2e   # golden board: USB-C + LDO + LED -> fab package
python3 tests/mcp_handshake.py kicad-mcp                 # MCP stdio handshake
```

The C++ commands have Boost tests in `qa/tests/api/test_api_ai_commands.cpp`. They run as part of `qa_api`.

## Licence

GPL-3.0-or-later, like KiCad. Freerouting is GPL-3.0. The Python dependencies (mcp, pynng, protobuf,
pydantic) are MIT or BSD.
