# UEFA Away-Draw Network Map

An interactive, **fully self-contained** Leaflet map of 55 UEFA associations,
shaded by an away-team *draw factor* and overlaid with a directional
country-to-country **draw network** on hover.

- **[`away_draw_map.html`](away_draw_map.html)** — the deliverable. One file,
  Leaflet (JS + CSS) inlined, all data embedded. **No runtime network requests**:
  it runs from `file://`, basemap tiles are optional and a blocked tile server is
  never fatal.
- **[`build_map.py`](build_map.py)** — the preprocessing/build step that produces it.
- **[`index.html`](index.html)** — a redirect to the map (so GitHub Pages serves it).

## Features

- **Choropleth** of the away draw factor on a red↔blue diverging scale, with
  **white anchored at the overall pooled mean** (blue below, red above).
- **Mean / Median toggle** for the node colouring (the white anchor follows the
  active statistic).
- **Per-country tooltips**: draw factor, mean, median, and away-game count.
- **Ego-network on hover**: curved (bézier) edges from the hovered country to each
  partner it has a draw relationship with, drawn in a Leaflet pane above the
  polygons. Edges are **directional (away → host, arrowheads)**; width and a
  **sequential green ramp** both encode the pair weight — deliberately distinct
  from the red↔blue node scale. Non-incident countries fade to keep focus.
- **Direction toggle** (`Away games` / `Home games`): shows one direction at a time
  to avoid clutter. *Away* = the selected country playing away (arrows point
  outward to its hosts); *Home* = others playing away at it (arrows point inward).
  A live caption spells out exactly what is shown, e.g. *"England playing away → 33
  hosts"*.
- **Click to pin** an ego-network so it persists; click it again or click empty
  space to clear.
- **Min-games switch (≥ 1 / ≥ 2 games)**: toggles between the two supplied
  matrices, hiding thinner-data edges and greying associations that have no edges
  under the stricter filter. A **live visible-edge count** updates with every
  change.
- **"Show all edges"** toggle (off by default) to render the full network at once.
- Geometry niceties: the **UK is split** into England, Scotland, Wales and Northern
  Ireland; **Belgium is merged** from its three regions; **Gibraltar** is rendered
  as a point (it has no 50 m polygon). Centroids are computed from polygon geometry
  (Russia/Kazakhstan are pinned to Moscow/Astana so their edges stay readable).
- A visible **error banner** surfaces any runtime error instead of failing silently.

## Data

All inputs live in [`data/`](data/):

| File | What it is |
| --- | --- |
| `away_draw_scores.csv` | Per-association stats: `TEAM_ID, TEAM_NAME, mean, median, n_away_games`. |
| `rel_att_matrix.csv` | 55×55 directional draw-factor matrix — pairs with **≥ 1** game. |
| `rel_att_matrix2.csv` | Same matrix — pairs with **≥ 2** games (a strict subset). |

**Matrix orientation** (verified by correlating row/column means against the away
scores: `corr(column-mean, away_score) = 0.99`): the matrix is **directional and
asymmetric**, with cell `M[row = host][col = away]` giving the away team's relative
draw/attendance factor at that host. The map encodes each edge as **away → host**.
Keys are `TEAM_NAME` (no IDs in the matrices); all 55 names align exactly across the
three files.

The minimum-games control is a **two-state switch** (≥ 1 / ≥ 2 games) because we
currently have exactly those two thresholded matrices — not a free numeric input.
Each edge carries a flag for whether it survives the ≥ 2 filter.

## Build

Requires Python 3.9+ and `pandas`. Natural Earth geometry (50 m map-subunits) and
Leaflet 1.9.4 are downloaded **once at build time** and cached under
`data/_cache/` (git-ignored), then inlined into the output.

```bash
pip install -r requirements.txt
python build_map.py
```

This (re)writes `away_draw_map.html` and `index.html`. The build also
**syntax-checks** the generated `<script>` blocks (`node --check`, if Node is
available) and verifies the embedded JSON round-trips.

## View

Open `away_draw_map.html` in any browser — no server needed. (Double-click it, or
`file://` it.) Basemap tiles load from OpenStreetMap when online and are silently
skipped when not.

## Deploy to GitHub Pages

Two options:

1. **Deploy from a branch** — in *Settings → Pages*, set the source to the `main`
   branch, root (`/`). Pages serves `index.html`, which redirects to the map. The
   prebuilt HTML is committed, so this needs no build step.
2. **GitHub Actions** — set *Settings → Pages → Source* to *GitHub Actions*. The
   included workflow ([`.github/workflows/deploy-pages.yml`](.github/workflows/deploy-pages.yml))
   reinstalls dependencies, rebuilds the map from the CSVs, and deploys it on every
   push to `main`.

## Testing

A headless smoke test (page loads, ego-network appears on hover, pin/clear works,
toggles flip, fully-offline render has no errors) can be run with Playwright:

```bash
pip install -r requirements-dev.txt
python -m playwright install chromium
```
