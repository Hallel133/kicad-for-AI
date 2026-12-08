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

Releases are on the GitHub [Releases](https://github.com/Hallel133/kicad-for-AI/releases) page: a signed and
notarized `KiCad.app` for Apple Silicon, the server as a wheel, and a multi-arch Docker image.

### Docker (Linux, and macOS through Docker Desktop)

```bash
docker pull ghcr.io/hallel133/kicad-for-ai-mcp:latest
```

Or build it yourself: `docker build -f ai/docker/Dockerfile -t kicad-for-ai-mcp .` from the repository root.

The image contains the KiCad fork, the KiCad symbol and footprint libraries, Java with Freerouting, and the
server. Projects live in the mounted `/work` folder. Use paths such as `/work/my_board` in tool calls.

### Native

1. On macOS, unzip the release's `kicad-for-ai-<version>-macos-arm64.zip` and move the `KiCad-AI` folder to
   `/Applications`. It installs next to a regular KiCad without touching it. Elsewhere, build this fork.
2. Install the server: `pipx install <wheel URL from the release>`, or from a checkout:

   ```bash
   cd ai && pip install grpcio-tools && python -m kicad_mcp.proto_gen && pip install .
   ```

3. Point the server at the binaries:

   | Variable | Meaning |
   |---|---|
   | `KICAD_CLI` | Path to this fork's `kicad-cli`. Found by itself at `/Applications/KiCad-AI/KiCad.app`; a stock KiCad 9/10 `kicad-cli` has no `api-server`. |
   | `KICAD10_SYMBOL_DIR`, `KICAD10_FOOTPRINT_DIR` | Library folders. Defaults to the KiCad.app libraries on macOS. |
   | `FREEROUTING_JAR` | Path to `freerouting.jar` (Java 21). Only needed for `autoroute`. |
   | `KICAD_MCP_CACHE` | Where the library index is kept (default `~/.cache/kicad-mcp`). |

### Client configuration

**Claude Code**

```bash
claude mcp add kicad -- docker run -i --rm -v "$HOME/pcb:/work" ghcr.io/hallel133/kicad-for-ai-mcp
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
      "args": ["run", "-i", "--rm", "-v", "/Users/you/pcb:/work", "ghcr.io/hallel133/kicad-for-ai-mcp"]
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

## Keeping token use down

The server is built to be cheap to drive:

- Results are compact JSON, rounded to 1 um, without empty fields or a duplicate structured copy.
- `run_drc` / `run_erc` return counts per violation type plus three examples of each. `type=...` or
  `detail="full"` give more. `route_nets` returns counts and failures only. `list_footprints` leaves pads out
  unless `include_pads=True`. `get_ratsnest` lists 30 connections by default.
- Tool schemas carry no titles or null branches, and the docstrings are short. Long guidance is in the
  `kicad://docs/agent-guide` resource, which the agent reads once.
- Renders are sized to stay under the image token cap: schematics at 100 dpi, one page per call, and 3D views
  at 1000x750. `high_res=True` gives the full size.

What you can do in the client:

| Where | What |
|---|---|
| Claude Code | `/cost` shows what a session has used. `/compact` between design phases (schematic, placement, routing) drops old tool results. `/clear` before starting another board. |
| Claude Code | Routine steps (wiring, routing retries) run fine on a smaller model: `/model`. |
| Any client | Disable MCP servers you are not using: each one's tool definitions are sent with every request. |
| Prompt | Ask for renders only at milestones, and for batch tools (`route_nets`, `connect_pins` with many pins). |

`python3 tests/measure_tokens.py --golden` prints the size of the tool definitions and of every result during the
golden test.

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

## Making a release

1. Set `version` in `ai/pyproject.toml`, commit, and push a tag `mcp-v<version>`, e.g. `mcp-v0.1.0`.
2. The `kicad-mcp release` workflow builds the wheel, the amd64 and arm64 images and the macOS app, tests
   each, signs and notarizes the app, pushes `ghcr.io/hallel133/kicad-for-ai-mcp:<version>` and `:latest`,
   and creates the GitHub Release with checksums.

Pushes to `claude/**` branches that change the release files run the same workflow as a dry run, with
nothing published and the app left unsigned.

Signing uses these repository secrets (Settings, Secrets and variables, Actions):

| Secret | Value |
|---|---|
| `MACOS_CERTIFICATE_P12_BASE64` | "Developer ID Application" certificate with its private key, exported as .p12, then `base64 -i cert.p12` |
| `MACOS_CERTIFICATE_PASSWORD` | Password of the .p12 |
| `MACOS_SIGNING_IDENTITY` | Certificate name, e.g. `Developer ID Application: Jane Doe (AB12CD34EF)` (`security find-identity -v -p codesigning`) |
| `APPLE_ID` | Apple ID e-mail of the developer account |
| `APPLE_APP_SPECIFIC_PASSWORD` | App-specific password from account.apple.com, used by `notarytool` |
| `APPLE_TEAM_ID` | 10-character team ID |

A tag without these secrets fails rather than publishing an unsigned app.

## Licence

GPL-3.0-or-later, like KiCad. Freerouting is GPL-3.0. The Python dependencies (mcp, pynng, protobuf,
pydantic) are MIT or BSD.
