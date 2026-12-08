# Driving KiCad through kicad-mcp

## Units and coordinates
- Everything is in millimetres. Y grows downwards, as in KiCad.
- Schematic positions snap to the 1.27 mm (50 mil) grid. Keep symbols at least 20 mm apart so labels have room.
- Board positions are free; footprints are placed by their anchor (usually the centre).

## Schematic
- Wire with `connect_pins`, not `add_wire`. It puts a 2.54 mm stub and a label on each pin, pointing away from
  the symbol body, so connections are exact and the drawing stays readable.
- Supply rails: `connect_pins(net="GND", pins=[...], style="power")`. Common names: GND, +3V3, +5V, VBUS, VCC.
  A rail fed only by a connector or regulator output needs a PWR_FLAG (`power:PWR_FLAG`) on it, or ERC reports
  "power input not driven".
- Pins can be named by number (`U1.3`) or by name (`U1.VIN`); `get_symbol_pins` lists both.
- Every unused pin should get `mark_no_connect`.
- After placing everything, call `annotate`, then `run_erc`. Only errors block fabrication; read warnings anyway.

## Footprints
- `add_symbol` uses the symbol's default footprint. Generic parts (Device:R, Device:C, Device:LED) have none:
  pass one, e.g. `Resistor_SMD:R_0603_1608Metric`, `Capacitor_SMD:C_0603_1608Metric`,
  `LED_SMD:LED_0603_1608Metric`.
- Put supplier part numbers in fields (`{"LCSC": "C25804"}`); they flow into the BOM.

## Board
- `update_pcb_from_schematic` after every schematic change; it is safe to repeat.
- Order: stackup, design rules, net classes, outline, then placement.
- `set_design_rules(min_thermal_spokes=1)` lets a pad tie to a pour with one spoke (connector shield tabs).
- A footprint that breaks a board-wide rule by itself (e.g. a USB-C receptacle whose pads sit 0.19 mm from its
  plastic pegs) gets a scoped rule, not a looser board rule:
  `set_custom_rule("USB-C pegs", "A.Parent == 'J1' || B.Parent == 'J1'", "hole_clearance", min=0.15)`.
- `set_custom_rule(name, condition, constraint, min/opt/max, layer, severity)` writes the project's .kicad_dru.
  condition is a KiCad rule expression over items A and B: `A.Parent == 'J1'`, `A.NetClass == 'Power'`,
  `A.Type == 'Via'`. constraint: clearance, hole_clearance, hole_to_hole, edge_clearance, track_width,
  via_diameter, hole_size, annular_width, courtyard_clearance, silk_clearance, thermal_relief_gap,
  thermal_spoke_width, min_resolved_spokes, length, skew, diff_pair_gap. Values in mm except counts.
  layer: "outer", "inner" or a layer name. severity: error (default), warning, info, ignore.
- Lock connectors and mounting holes where they must be, then `auto_place(mode="optimize")`.
  Parts that belong to one pin go there by hand, and locked, before `auto_place`: decoupling capacitors within
  about 2 mm of their pin, USB-C CC resistors right beside the CC pins. Placed elsewhere they block each other's
  routes. `place_footprint` returns the footprint's bounding box; `list_footprints` gives pad positions.
- `render_board` after placement; overlapping courtyards show up in `run_drc` too.

## Routing
- You route; KiCad's interactive router does the geometry. `route_connection("U1.2", "C3.1")` routes one
  connection exactly like a click-route in KiCad: clearances and net-class widths are respected, obstacles are
  walked around, and the track ends exactly on the pad.
- Steer with waypoints: `[x, y]` to pass through a point, `[x, y, "B.Cu"]` to drop through a via there.
- A blocked route changes nothing and reports `reached` and `blocked_by`; add a waypoint around the obstacle,
  try the other layer, or `shove=True`.
- Start on a layer the start pad is on; change layers only through a waypoint with a layer.
- Fan a pad out to a pour on the other layer with `route_connection("U1.4", [x, y], end_with_via=True)`: a short
  track from the pad to a via at the point.
- Order: critical nets by hand first (power paths with wider tracks, crystals, USB/high-speed pairs short and
  direct), then `route_nets(skip_nets=["GND"])` for the rest, then GND pours (`add_zone`) on both layers and
  `refill_zones`, then `route_nets()` again for ground pads the pour could not reach.
- `route_nets` tries each connection directly, on B.Cu, shoving, with sideways doglegs, then through vias near
  both ends. It keeps a route only if the ratsnest shrinks, rips up one blocking net and reroutes it when a
  connection is boxed in, and joins pour islands with checked stitching vias.
- `add_zone(..., pad_connection="thermal_tht")` (default) gives through-hole pads thermals and SMD pads a solid
  connection; use "thermal", "solid" or "none" to change it.
- `add_via(net, x, y, search_radius=1.0)` moves the via up to 1 mm to find a legal spot instead of failing.
- `get_ratsnest` lists what is left. `autoroute` (Freerouting) is a last resort for simple boards.
- Finish when `run_drc` reports 0 errors and 0 unrouted.

## Keep it cheap
Every result stays in the conversation and is paid for again on each later turn.
- Batch: `route_nets` for many connections, `connect_pins` with all pins of a net in one call.
- Render at milestones only (schematic done, placement done, routing done), not after every edit. `high_res=True`
  only when a detail is unreadable.
- `run_drc` / `run_erc` return counts per type and a few examples. Fix those, then drill into one type with
  `type=...`; `detail="full"` is rarely needed.
- Ask for what you need: `list_footprints(references=[...], include_pads=True)`, `get_netlist(nets=[...])`,
  `get_ratsnest(nets=[...])`. Do not re-list everything after each move: edit results already report the
  new state.

## Safety
- Every edit is checkpointed. If a result looks wrong, `undo` restores the previous state exactly.
- Failed edits are rolled back automatically; the error message says what went wrong.

## Manufacturing
- `export_fab_package(fab="jlcpcb")` checks ERC and DRC, then writes Gerbers, drill, BOM, CPL, PDF and STEP,
  plus a copy downgraded to KiCad 10 (or 9) that opens in older KiCad versions.
