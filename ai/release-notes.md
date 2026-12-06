kicad-mcp @VERSION@: an MCP server that lets AI agents design a PCB in KiCad from an empty folder to a
manufacturing package. It runs on a headless fork of KiCad (based on KiCad 11 development, 10.99).

## Downloads

| File | For |
|---|---|
| `kicad-for-ai-@VERSION@-macos-arm64.zip` | macOS @MACOS_MIN@ or later on Apple Silicon: `KiCad-AI/KiCad.app`, signed and notarized |
| `kicad_mcp-@VERSION@-py3-none-any.whl` | The MCP server (Python 3.10+) for a native install |
| `@IMAGE@:@VERSION@` | Docker image for linux/amd64 and linux/arm64 with KiCad, the libraries, Freerouting and the server |
| `SHA256SUMS.txt` | Checksums of the files above |

## macOS (native)

1. Unzip and move the `KiCad-AI` folder to `/Applications`, so the app is at
   `/Applications/KiCad-AI/KiCad.app`. It installs next to a regular KiCad 9/10 without touching it.
2. Install the server:

   ```bash
   pipx install https://github.com/@REPOSITORY@/releases/download/@TAG@/kicad_mcp-@VERSION@-py3-none-any.whl
   ```

3. Add it to your client. The server finds `/Applications/KiCad-AI/KiCad.app` by itself, and uses the
   symbol and footprint libraries of an installed KiCad 9/10 (`/Applications/KiCad/KiCad.app`).

   ```bash
   claude mcp add kicad -- kicad-mcp
   ```

   For Freerouting (`autoroute`, optional), install Java 21 and set `FREEROUTING_JAR`.

## Docker (Linux, or macOS with Docker Desktop)

```bash
docker pull @IMAGE@:@VERSION@
claude mcp add kicad -- docker run -i --rm -v "$HOME/pcb:/work" @IMAGE@:@VERSION@
```

Projects live in the mounted `/work` folder; use paths such as `/work/my_board` in tool calls.

Configuration for Claude Desktop and Cursor is in
[ai/README.md](https://github.com/@REPOSITORY@/blob/@TAG@/ai/README.md#client-configuration).
