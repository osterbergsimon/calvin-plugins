# Design

The project's design memory: every frontend lane reads it first and updates it in the same PR when it changes a
token, a component or a rule.

## Subject
Plugins and themes for the Calvin dashboard: a household's wall screen, also opened on phones and desktops. A
plugin panel's job is to be read at a glance.

## Where it lives
Python plugins (`<id>/plugin.py`) declare a `display_schema`; Calvin's built-in renderers draw it. This repo has
no frontend build and no component gallery: the renderers and their gallery are in `osterbergsimon/calvin`
(`frontend/renderer-gallery.html`). Theme packages: `<id>/theme.json`.

## Tokens
Calvin's role tokens (`frontend/src/styles/theme.css` in calvin). Plugins send data, never colours.

## Type
Calvin's `--font-ui` and `--font-display`; chosen by the renderer.

## Spacing and layout
Owned by the renderers (`docs/plugins/PLUGIN_FRONTEND_COMPONENTS.md` in calvin).

## Components
- Mealie, Week (`mealie/plugin.py`, `card-grid`): week, empty day, nothing planned, failed, stale.
- Mealie, Tonight first (`mealie/plugin.py`, `spotlight`): photo hero, type-only hero, nothing planned, failed.
  No stale state yet (Decisions).

## Principles
- The host words failures; a plugin's error message never reaches the wall.
- Every day of a range keeps its place, planned or not (Tonight first leaves out what is over; see Decisions).
- Today is marked once, and also named "Today" so it does not rest on colour.
- What must be read on the short wall goes in a row's main line; the second line may be dropped.
- Copy is sentence case, plain, with no developer words.

## Quality floor, added
800×480 wall (kiosk) as well as 390 and 1280.

## Seeing it run
Install the plugin into a scratch `CALVIN_DATA_DIR` of a Calvin dev backend and point it at a fake service on
127.0.0.1; never a real account.

## Decisions
- 2026-12-08: Mealie offers two layouts per instance, Week (default) and Tonight first (CPL-14).
- 2026-12-08: Tonight first leaves the hero's day out of the list unless it has meals still to come; those, and any
  row led by something other than dinner, name the meal in the main line (CPL-14).
- 2026-12-08: Week keeps `auto-fit-220`, not the design doc's `auto-fit-160`: below 190 px a card falls off Calvin's
  card size scale, which is not fixed yet (calvin-coy1) (CPL-14).
- 2026-12-08: Tonight first shows a failure instead of the last good plan: Calvin's spotlight cannot draw a stale
  state yet (calvin-fxjr). When it can, send the kept plan with `as_of` as Week does (CPL-14).
