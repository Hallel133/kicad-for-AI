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
- Lock connectors and mounting holes where they must be, then `auto_place(mode="optimize")`.
  Decoupling capacitors belong within about 2 mm of the pin they decouple: place them by hand afterwards.
- `render_board` after placement; overlapping courtyards show up in `run_drc` too.

## Routing
- A full-board GND pour on B.Cu (`add_zone(net="GND", layer="B.Cu")`) removes most ground routing.
- `autoroute` uses Freerouting and keeps existing tracks. Route sensitive nets by hand first with `add_track`.
- Finish when `run_drc` reports 0 errors and 0 unrouted.

## Safety
- Every edit is checkpointed. If a result looks wrong, `undo` restores the previous state exactly.
- Failed edits are rolled back automatically; the error message says what went wrong.

## Manufacturing
- `export_fab_package(fab="jlcpcb")` checks ERC and DRC, then writes Gerbers, drill, BOM, CPL, PDF and STEP,
  plus a copy downgraded to KiCad 10 (or 9) that opens in older KiCad versions.
