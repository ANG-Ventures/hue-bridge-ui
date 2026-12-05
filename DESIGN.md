---
version: alpha
name: Hue Bridge UI — Light as material
description: The interface is lit by the house. Every surface takes the real colour and brightness of the lights it controls; off things go matte.
colors:
  primary: "#FFB46A"
  night: "#07080C"
  night-2: "#0D0F15"
  slate: "#151822"
  slate-2: "#1C2030"
  nav: "#0A0B10"
  matte: "#2A2C33"
  ink: "#F3EFE6"
  ink-2: "#B9B4A8"
  ink-3: "#7C7870"
  warm: "#FFB46A"
  ok: "#8FE3A0"
  warn: "#FFCF5E"
  bad: "#FF7A6A"
  on-warm: "#07080C"
typography:
  display-xl:
    fontFamily: Outfit
    fontSize: 36px
    fontWeight: 600
    lineHeight: 1.1
    letterSpacing: "-0.02em"
  display-lg:
    fontFamily: Outfit
    fontSize: 28px
    fontWeight: 600
    lineHeight: 1.15
    letterSpacing: "-0.015em"
  display-md:
    fontFamily: Outfit
    fontSize: 20px
    fontWeight: 600
    lineHeight: 1.2
  display-sm:
    fontFamily: Outfit
    fontSize: 16px
    fontWeight: 600
    lineHeight: 1.25
  numeral:
    fontFamily: Outfit
    fontSize: 22px
    fontWeight: 500
    lineHeight: 1
    fontFeature: "tnum"
  body:
    fontFamily: Nunito Sans
    fontSize: 14px
    fontWeight: 400
    lineHeight: 1.5
  body-sm:
    fontFamily: Nunito Sans
    fontSize: 13px
    fontWeight: 400
    lineHeight: 1.45
  meta:
    fontFamily: Nunito Sans
    fontSize: 12px
    fontWeight: 400
    lineHeight: 1.4
  kicker:
    fontFamily: Outfit
    fontSize: 11px
    fontWeight: 600
    lineHeight: 1
    letterSpacing: "0.14em"
rounded:
  pill: 999px
  tile: 22px
  card: 14px
  chip: 10px
  control: 8px
  orb: 9999px
spacing:
  xs: 4px
  sm: 8px
  md: 12px
  lg: 16px
  xl: 24px
  xxl: 36px
  nav: 68px
  touch: 44px
components:
  tile:
    backgroundColor: "{colors.slate}"
    textColor: "{colors.ink}"
    rounded: "{rounded.tile}"
    padding: 16px
  tile-off:
    backgroundColor: "{colors.night-2}"
    textColor: "{colors.ink-2}"
    rounded: "{rounded.tile}"
    padding: 16px
  card:
    backgroundColor: "{colors.slate}"
    textColor: "{colors.ink}"
    rounded: "{rounded.card}"
    padding: 12px
  chip:
    backgroundColor: "{colors.slate-2}"
    textColor: "{colors.ink}"
    rounded: "{rounded.chip}"
    padding: 8px
  chip-selected:
    backgroundColor: "{colors.warm}"
    textColor: "{colors.on-warm}"
    rounded: "{rounded.chip}"
    padding: 8px
  button-primary:
    backgroundColor: "{colors.warm}"
    textColor: "{colors.on-warm}"
    rounded: "{rounded.pill}"
    padding: 12px
    height: 44px
  button-secondary:
    backgroundColor: "{colors.slate-2}"
    textColor: "{colors.ink}"
    rounded: "{rounded.pill}"
    padding: 12px
    height: 44px
  nav:
    backgroundColor: "{colors.nav}"
    textColor: "{colors.ink-2}"
    height: 68px
  nav-active:
    backgroundColor: "{colors.nav}"
    textColor: "{colors.warm}"
    height: 68px
  text-meta:
    backgroundColor: "{colors.slate}"
    textColor: "{colors.ink-2}"
    typography: "{typography.meta}"
  text-kicker:
    backgroundColor: "{colors.slate}"
    textColor: "{colors.ink-2}"
    typography: "{typography.kicker}"
  badge-ok:
    backgroundColor: "{colors.ok}"
    textColor: "{colors.on-warm}"
    rounded: "{rounded.pill}"
    padding: 4px
  badge-warn:
    backgroundColor: "{colors.warn}"
    textColor: "{colors.on-warm}"
    rounded: "{rounded.pill}"
    padding: 4px
  orb-off:
    backgroundColor: "{colors.matte}"
    textColor: "{colors.ink-2}"
    rounded: "{rounded.orb}"
    size: 44px
  page:
    backgroundColor: "{colors.night}"
    textColor: "{colors.ink}"
  text-disabled:
    backgroundColor: "{colors.slate}"
    textColor: "{colors.ink-3}"
    typography: "{typography.meta}"
  badge-bad:
    backgroundColor: "{colors.bad}"
    textColor: "{colors.on-warm}"
    rounded: "{rounded.pill}"
    padding: 4px
---

## Overview

Hue Bridge UI is a self-hosted control app for Philips Hue houses; it was designed on a four-bridge house with 100 lights, 61 rooms and zones, 508 scenes, 87 switches and sensors. The direction was chosen from three round-1 variants (sketch 001, "Light as material") and round 2 was approved the same day. The design round is closed; later rounds evolve this file, they do not reopen the direction. **Reference implementation:** `design/r2/index.html` (open it, tap through it); where this file and the mockup disagree, this file wins and the mockup gets fixed.

The stance: **the interface is lit by the house.** A room tile, an orb, a slider fill or a scene swatch is painted with the real colour of the lights it represents (CIE xy → sRGB, mireds → Kelvin → sRGB) and its glow scales with real brightness. Nothing in the UI has a decorative colour of its own; the only UI-owned hue is one warm accent. Rooms that are off go matte charcoal and recede. There are no hairline tables anywhere; density comes from tiles, chips and sheets.

Two audiences, one page: the owner on a phone walking through the house (one-thumb control, 44 px targets, favourites first), and the owner at a desk programming switches, sensors, scenes and animations at iConnectHue depth (two-column detail, sticky rails, wiring-style programmers). Mobile is the primary layout; desktop is a deliberate widening, never a stretched phone.

## Colors

- **Night (#07080C) / Night-2 (#0D0F15):** the canvas and the off state. The page is dark so light can be the material.
- **Slate (#151822) / Slate-2 (#1C2030):** opaque surfaces for tiles, cards, chips and sheets. Text always sits on one of these (or on a scrim), never directly on a glow.
- **Matte (#2A2C33):** the body colour of an off room's orb and swatches. "Off" is a material, not a dimmed version of "on".
- **Ink (#F3EFE6) / Ink-2 (#B9B4A8) / Ink-3 (#7C7870):** three text levels: names and numbers; meta and kickers; disabled only. Ink-3 on Slate is 4.0:1, under WCAG AA, so it carries no information: kickers and all readable text stop at Ink-2 (the round-1 critique found off-room meta near-invisible; Ink-2 is the floor). `primary` is an alias of Warm for tooling.
- **Warm (#FFB46A):** the single UI accent: selection, active nav, primary button, the pin. It never recolours a light's representation.
- **OK (#8FE3A0) / Warn (#FFCF5E) / Bad (#FF7A6A):** capacity meters, battery, reachability. Painted at opacity 1, never tinted or blended; a half-opacity semantic colour composites to a different hex and every judgement made on it is wrong.
- **Light colours are data, not tokens.** The warm/cool/saturated colours you see on tiles come from the bridge at render time. Scrims (`rgba(8,9,14,.72)` and `.86`) sit between a glow and any text.

## Typography

- **Outfit** (display): room names, device names, numbers, chips, kickers, nav. Geometric and warm enough to sit on colour.
- **Nunito Sans** (body): descriptions, summaries, meta.
- Scale: 36 / 28 / 20 / 16 display; 15 for card and row titles, inputs and buttons (8 rules use it); 14 body; 13 body-sm; 12 meta; 11 kicker (tracked caps, the only place 11 px is allowed). Numerals use tabular figures so a brightness readout does not jiggle while a slider moves.
- Hierarchy is carried by type and luminance first, boxes and icons second.

## Layout

- **Mobile first at 390 px:** single column of tiles; a favourites (Pinned) strip above the room wall; bottom nav 68 px, opaque; bottom sheets for actions; every tap target ≥ 44 px.
- **≥ 900 px:** 3-column tile grid, sticky left rail (nav + capacity pill). **≥ 1300 px:** 4 columns. Room detail becomes two columns (hero + lights | scenes + programmer entry). Programmers put the drawn hardware on the left, sticky, and the bindings on the right.
- Spacing scale 4 / 6 / 8 / 10 / 12 / 14 / 16 / 18 / 24 / 36: the steps `style.css` actually uses. Counted in its padding, margin and gap values on main at 87350d9: 8 px 69 times, 10 px 68, 12 px 46, 6 px 40, 14 px 30, 16 px 20, 4 px 17, 18 px 11, 24 px 4. Use a step from this list; do not re-space the app to fit a shorter one. Tiles pad 16, cards 12, chips 8.
- No horizontal overflow at either width, ever; probe `scrollWidth <= innerWidth` on every screen.

## Elevation & Depth

Depth is light, not shadow stacks. A lit tile glows outward with its own colour (soft radial, blurred); the page carries an ambient layer of blurred blobs coloured by the brightest lit rooms. Off tiles are flat. The glass orb (power toggle) has a specular edge and an inner bloom proportional to brightness. Sliders have a white edge-knob so they stay findable on any fill; on a brightness bar it is two short ticks above and below the bar's text, so it never covers the label or the number. Sheets and popovers use an opaque surface plus a scrim behind them; nothing floats translucent over content.

## Shapes

Pill 999 px for buttons, nav and badges; 22 px for tiles; 14 px for cards and sheets; 10 px for chips; 8 px for small controls; orbs are circles. One radius family per element class, never mixed within a row.

## Components

- **Tile (room / zone):** name, `n/N on · bri% · bridge-cue`, glass orb, brightness pill-slider, up to five scene chips with a fade (never a hard clip). Orb toggles the room and updates the header on-count. The bridge appears only as a lowercase cue (`· yard`), never as an ID.
- **Favourites strip:** one `Pinned` row (pin a room from its page); the fastest path to "just the bathroom light". A second `Lit now` row was removed: the room wall below already lists lit rooms first, then by name, so the row repeated it.
- **Home:** the Rooms / Zones / All control defaults to All. Below the Pinned strip, a search box filters the tiles by name as you type (every word must appear, case-insensitive, no reload), with a clear control and a "no room or zone matches" line; it never filters the strip.
- **Devices (by bridge):** one header per bridge (name, IP, API version, capacity line: lights · rules · scenes · sensor slots), then Lights · Switches & remotes · Sensors · Plugs. Each header opens and closes only its own bridge; any number can be open at once, and the open set lives in the URL (`?open=front,middle`), so it survives a reload and can be linked. First visit opens the first bridge; an old `?bridge=<slug>` link opens that one. No bridge chips here (they read as a filter); search spans all four and opens every bridge with a match. Companion entries collapse into one physical device: a motion sensor is presence + light-level + temperature (3 bridge entries); a tap dial is switch + rotary (2). The house today: 82 lights, 18 plugs, 17 dimmers, 30 wall switch modules, 2 tap dials, 12 motion sensors (6 indoor, 6 outdoor). Tap a device to program it.
- **Programmers, drawn as the hardware**, reachable from a device, a room, or the Switches nav (kind filter All / Dimmers / Wall / Dials / Motion):
  - Dimmer (RWL022): 4 buttons × press / double-press / hold where the hardware reports them; button 1 can **cycle scenes** through an ordered, drag-reorderable list.
  - Wall switch module (RDM001 1-input, RDM004 2-input): drawn as the wall plate; mode single/dual × rocker/push (dual disabled on a 1-input module); per-input action; time-of-day variant.
  - Tap dial (RDM002): 4 buttons × press / hold, plus the ring as "brightness of <room>" with a 5 / 10 / 20 / 25 % step.
  - Motion sensor (SML003 indoor / SML004 outdoor): the puck whose eye glows with the on-motion scene; daylight threshold in lux from its own light sensor, time window, on-motion action, inactivity delay, then off / dim-then-off / restore.
  - Every programmer: a target room/zone picker limited to the device's own bridge, and a plain-language summary sentence that re-renders on every change. That sentence is the contract; the compiled rules must do exactly what it says.
- **Scene gallery / creator / editor:** creation from current state, a palette, or a gradient strip; per-light colour / temp / brightness; transition time; "used by" list.
- **Scene card** (room, zone, light page and `/scenes`, one macro `ui.scard`; the home tile's scene chips share its paint):
  - **Colours are what the scene stores**, read from `GET /scenes/<id>` by the poll thread and cached per scene (the v1 scene list has no light-states; a page load makes no bridge request). Never the lights' current colours: that was the "every card looks the same" bug.
  - A **band strip** across the top: one hard-edged band per distinct stored colour, as wide as its share of the lights with a 12 % floor so a single light's colour stays visible (the floor comes off the wider bands in proportion, and more than 8 bands share the strip equally), at most **16** (the largest live scenes store 16 colours); past 16 the strip keeps the 16 most common and the meta line says "+N colours".
  - **Palettes:** a dynamic / gallery scene's CLIP v2 `palette` (colour, colour-temperature and dimming entries) is read by the poll thread with ONE `GET /clip/v2/resource/scene` per bridge when a listed scene lacks a palette row (it counts against the 40-read budget, is cached per scene with the same stamp, and is backed off like a scene read; an unchanged house costs nothing). **Both sources:** the lights' bands come first, as wide as their lights; then each palette colour no band already paints (within 8 of 255 per channel), one light wide. When the palette has a colour, lights that store none take the palette's colours (no "keeps its colour" hatch). A scene whose palette holds only the bridge's `prism` effect (every "Rainbow" in the house: no colour stored anywhere) paints the prism's colour wheel and says "prism effect".
  - **Scene families:** iConnectHue writes one copy of a scene per room, each the scene's gradient sampled once per light, so a 3-light room's Dusk Glow stores 3 of the scene's colours. Copies are tied by name + the 8-hex appdata prefix (`0A1B2C3D_AB5<room>…`), the same on all four bridges with the same xy values (GET-only read, 2026-11-22). A copy's strip paints the family's richest colours: the stored v2 palette with the most colours, or the per-light colours of the copy that stores the most, ordered along the gradient (larger-x end first) with neighbours within 0.03 xy merged, whichever holds more (the palette on a tie), at the copy's own mean brightness, at most 16. Only when that is MORE colours than the copy stores itself; otherwise the copy keeps its own strip. Under a family strip a 6 px tick bar paints what THIS room's copy stores (on the card, not the edit page: the difference is visible where the strip is, no tap). The meta line's light count, the Now mark and the same-name cues read the copy's own colours, never the family's.
  - **Animations:** iConnectHue stores an animation as one same-name `<name>-Animation` scene per step (8 per room), appdata `<8 hex>_…` naming the step, and plays it with its own rule chain (`XFDani[<group>][<lane>]<prefix>` recalls a step when its step sensor reads N, a schedule advances the sensor). A room shows ONE card for the step set: the strip is the scene's first light at each step, in step order (the step numbers come from any chain in the house; the prefixes are the same in every room), the meta says "animation · tap shows step 1" (plus "its player is on the bridge" when this bridge holds a chain for the room), and a "N steps" disclosure lists every step as a chip that recalls it alone. Tapping the card recalls step 1, a still look, which is also what iConnectHue's own `rl:start` rule recalls first; Hue Bridge UI does not start the animation (that is a write to iConnectHue's sensor, out of scope). A band is its colour dimmed toward Night by the stored brightness; lights the scene turns off are a Matte band at the end; colour lights the scene turns on without storing a colour get a neutral hatch ("keeps its colour"), and plugs the incandescent default. A scene whose light-states are not read yet gets the neutral striped `p-none` strip and says "colours not read yet" in place. Offline (`setup --offline`, no bridge to read) the light-states come from the dump's v2 scene `actions`, and a scene still without colour keeps the strip but says nothing: no read will come.
  - Name and one meta line sit **below** the strip on the opaque card, never on the colour. The whole card is the recall target (≥ 104 px tall); **Edit** is its own 44 px column at the right, behind a divider, so a thumb aimed at the card never opens the editor. A name wraps at its spaces, never after a hyphen ("Rainbow" / "Mix-Animation"), and a card keeps its own height beside a taller one.
  - **Now:** a Warm border and a "Now" pill when every light of the scene shows its stored state right now (on/off; brightness within 3 bridge steps (1-254); ct within 3 mireds in ct mode; xy within 0.01 in xy mode; the effect, when the scene stores one), compared against the cache. A scene that is not read, whose read predates its latest edit, that lists a light the cache does not have, or has a light that cannot be compared, is never marked. A recall the bridge accepted moves the mark to that card without a reload; a later change to one of its lights clears the mark until the next page load re-checks it.
  - **Order:** by name, so a card stays where you last found it; the bridge keeps no scene order and the app keeps no usage counts or scene favourites (pins are rooms).
  - **Same name, same place:** copies that store the same thing show as one card ("· 3 identical copies"). Copies that differ are told apart by what differs, in this order: the colours in words, per-light words, "warmer" / "cooler", brightness, when each was saved (the card's light count also tells them apart); "version N" only when the stored states differ and none of those shows it, "copy N" when the states are not read yet (never claimed to differ). A chip, which shows no light count, adds the count to its cue when only the count tells two apart. Copies that differ only in fade time are not identical. Never an id fragment (this replaces an earlier short-id cue). Nothing on the bridge is deleted or renamed.
- **Effects:** tier 1 bridge-native per-light effects (the list comes from each light's reported capabilities, never hard-coded); tier 2 Hue Bridge UI server-run animations in a timeline editor (lanes = lights or a group, keyframes = colour + brightness, duration, loop / ping-pong, easing; presets) whose preview animates the tiles themselves, with a visible running state and stop.
  - **What ships first (the tiers above stay the long-run direction).** What ships first is two host-streamed generators and one bridge-stored sequence, on three tabs: **Run** (room or light chips within one bridge; a light that cannot stream is shown disabled with its reason, "on/off plug, can't stream"; Candle and Palette cycle cards; a two-thumb brightness band, speed presets plus a slider, order and spread chips, palette swatches from the scene creator's 12 named colours), **Bridge-stored** (installed sequences with their rule cost, Start / Stop & restore / Uninstall; a step editor: tap colours to add steps, dwell, fade, order, loop) and **Running** (one row per effect: name, residency badge, light names, started, state in words, actions).
  - **Run action bar:** Start is never the last control of a long form. An opaque Slate bar sticks to the bottom of the effects section (above the phone nav) at every width, so it is in the window at 390 × 844, 1280 × 800 and 1280 × 900 without scrolling. It names the picked effect and `<room> · N lights`, and its button says `Start <effect>`. Picking an effect card brings that effect's settings into view. After Start the bar turns into the running state in place (`<effect> · <state>`, Warm border) with **Stop & restore**; nothing navigates to Running. Notes and refusals for the Run form appear in the bar, word for word. The toast rises above the bar.
  - **Residency badge** on every effect card, Running row and installed sequence: `Runs on Hue Bridge UI` (Warm outline; "stops if Hue Bridge UI stops; restores your lights") or `Stored on bridge` (Ink-2 outline; "keeps running without Hue Bridge UI"). An outline pill on Slate-2, never a fill, so it never reads as a light colour or a semantic state.
  - **Running row states**, in words and coloured OK / Warn / Bad at opacity 1: `running`, `starting`, `reconnecting 2/3`, `stopping, restoring your lights`, `taken over by <label>`, `restore failed on <light>`, `not restored: lights changed since`, `stopped by restart, run again`, `failed, lights restored`. A taken-over row offers **Dismiss** only: no override, no "restore anyway". The holder label is another app's text and is shown escaped.
  - **Undo:** after Start the toast's action is **Undo** (= Stop & restore). After Stop the toast says "Restored N lights" and its only action is **Run again**. Installing a sequence keeps the receipt Undo (= uninstall).
  - **Running count** is a pill in the header (Warm border), shown only while something runs: at 0 it is hidden and takes no space. Server-rendered per page load; there is no dedicated count poll. Every successful effects response that carries `fx_n`, including the Bridge-stored tab's sequence-status poll, updates the pill in place, showing or hiding it; a refused write does not. A light an effect is driving shows an "In effect · stop the effect first" ribbon on its light and room pages, and its direct controls answer with that sentence instead of writing.
  - **Refusals are sentences**: "Entertainment slot in use by <label>. Nothing was sent.", "Not enough room on the bridge: <numbers>. Nothing was sent.", and so on; never a code.
- **Data-honesty labels:** anything the app cannot know is labelled in place ("not in this snapshot", `—` for an unread lux value, a stamped `SAMPLE` list) instead of being filled with a plausible value.
- **Capacity pill / meter:** rules used of 250 per bridge, ownership class (iConnectHue / other app / Hue Bridge UI), semantic colours at opacity 1, any marker positioned absolutely inside the track.
- **Button-primary** is warm and appears once per view. Chips are slate; a selected chip is warm with night text.

## Routes & deep links

Every view has a real URL, so a link opens the exact screen. The production app keeps the mockup's query shape as stable, shareable routes:

- `/` home · `/room/<bridge>/<group>` · `/devices?bridge=<front|back|middle|backyard>&q=<search>` · `/devices/<bridge>/<kind>/<id>`
- `/program/<bridge>/<accessory-id>` (the programmer for that device) · `/switches?kind=<dimmer|wall|dial|motion>`
- `/scenes?room=<bridge>/<group>&q=` · `/scenes/new?room=…&mode=<current|palette|gradient>` · `/scenes/<bridge>/<scene-id>/edit`
- `/effects?tab=<run|bridge|running>&room=<bridge>/<group>` or `&light=<bridge>/<id>` · `/capacity`

Bridge slugs are the lowercase short names; IDs are the bridge's own v1 ids. Back/forward work; a reload lands on the same screen with the same selection. HTMX swaps push the URL.

## Do's and Don'ts

- Do derive every light colour from bridge data; don't invent a palette for rooms.
- Do put text on an opaque surface or scrim; don't set text over a glow.
- Do keep Warm as the only UI accent; don't introduce a second accent, gradients on buttons, or purple anything.
- Do paint OK / Warn / Bad at opacity 1; don't tint, blend or half-alpha a semantic colour.
- Do fade an overflowing chip row; don't hard-clip a chip mid-word.
- Do keep off rooms readable (Ink-2 floor); don't let "off" mean "invisible".
- Do show the bridge as a quiet cue; don't make the user think in bridge IDs.
- Do keep a brightness readout in tabular numerals; don't let numbers jiggle.
- Do measure `main.clientWidth` on the live site and tune grids to it; don't tune on a bare 1440 canvas.
- Do label data the snapshot lacks ("not in this snapshot", `SAMPLE`); don't fill a gap with invented values.
