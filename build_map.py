#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Build a single self-contained Leaflet map of UEFA away-draw factors.

Inputs (data/):
  - away_draw_scores.csv         TEAM_ID, TEAM_NAME, mean, median, n_away_games
  - rel_att_matrix.csv           55x55 directional draw-factor matrix, pairs with >=1 game
  - rel_att_matrix2.csv          same, pairs with >=2 games (subset)

Matrix orientation (verified by correlation against away scores):
  cell M[row=host][col=away] = away team's relative draw/attendance factor at that host.
  We encode each edge as away -> host (arrowhead points to the host).

Output:
  - away_draw_map.html           self-contained map (Leaflet inlined, no runtime fetches)
  - index.html                   small redirect so GitHub Pages serves the map

Geometry (Natural Earth 50m map-subunits) and Leaflet assets are fetched once at
build time and cached under data/_cache/. The generated HTML embeds everything and
performs no network requests at runtime (tiles are optional / wrapped in try-catch).
"""

import json
import math
import os
import subprocess
import sys
import tempfile
import unicodedata
import urllib.request

import pandas as pd

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(ROOT, "data")
CACHE = os.path.join(DATA, "_cache")
os.makedirs(CACHE, exist_ok=True)

NE_URL = ("https://raw.githubusercontent.com/nvkelso/natural-earth-vector/"
          "master/geojson/ne_50m_admin_0_map_subunits.geojson")
LEAFLET_JS_URL = "https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"
LEAFLET_CSS_URL = "https://unpkg.com/leaflet@1.9.4/dist/leaflet.css"

COORD_DP = 3          # polygon coordinate decimals (~110 m)
CENTROID_DP = 4       # centroid decimals
WEIGHT_DP = 3         # edge weight decimals

# Associations with no usable 50m polygon -> rendered as a point (lon, lat).
POINT_NODES = {"Gibraltar": (-5.3536, 36.1408)}

# Centroid overrides (lon, lat) where the geometric centroid is unhelpful
# (transcontinental countries whose mass centre lands far from Europe).
CENTROID_OVERRIDE = {
    "Russia": (37.62, 55.75),       # Moscow, keeps the ego network readable in Europe
    "Kazakhstan": (71.43, 51.13),   # Astana
}


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def log(msg):
    print(msg, flush=True)


def fetch(url, path):
    if not os.path.exists(path):
        log("  downloading %s" % os.path.basename(path))
        urllib.request.urlretrieve(url, path)
    return path


def slug(s):
    """Casefolded, diacritic-stripped key (handles 'Türki̇ye' with combining dot)."""
    s = unicodedata.normalize("NFKD", str(s))
    s = "".join(c for c in s if not unicodedata.combining(c))
    return s.casefold().strip()


def ne_match_predicate(name):
    """Return a predicate(properties)->bool selecting the NE feature(s) for an association."""
    sl = slug(name)
    uk = {"england", "scotland", "wales", "northern ireland"}
    if sl in uk:
        return lambda p: slug(p.get("GEOUNIT", "")) == sl
    if sl == "belgium":
        return lambda p: p.get("ADMIN") == "Belgium"          # merge 3 regions
    if sl == "republic of ireland":
        return lambda p: p.get("GEOUNIT") == "Ireland"
    if sl == "czechia":
        return lambda p: p.get("GEOUNIT") in ("Czechia", "Czech Republic")
    if sl == "turkiye":
        return lambda p: p.get("GEOUNIT") == "Turkey" or p.get("ADMIN") == "Turkey"
    if sl == "north macedonia":
        return lambda p: p.get("ADMIN") in ("Macedonia", "North Macedonia")
    # generic: try GEOUNIT (European unit), then ADMIN, then names
    def pred(p):
        for key in ("GEOUNIT", "ADMIN", "NAME", "NAME_EN", "NAME_LONG"):
            if slug(p.get(key, "")) == sl:
                return True
        return False
    return pred


def each_ring(geom):
    """Yield exterior rings (list of [x,y]) for Polygon / MultiPolygon."""
    t = geom["type"]
    if t == "Polygon":
        if geom["coordinates"]:
            yield geom["coordinates"][0]
    elif t == "MultiPolygon":
        for poly in geom["coordinates"]:
            if poly:
                yield poly[0]


def ring_area_centroid(ring):
    """Signed area and area-weighted centroid of a closed ring."""
    a = cx = cy = 0.0
    n = len(ring)
    for i in range(n - 1):
        x0, y0 = ring[i][0], ring[i][1]
        x1, y1 = ring[i + 1][0], ring[i + 1][1]
        cross = x0 * y1 - x1 * y0
        a += cross
        cx += (x0 + x1) * cross
        cy += (y0 + y1) * cross
    a *= 0.5
    if abs(a) < 1e-12:
        xs = [p[0] for p in ring]
        ys = [p[1] for p in ring]
        return 0.0, sum(xs) / n, sum(ys) / n
    return a, cx / (6 * a), cy / (6 * a)


def largest_ring_centroid(geoms):
    """Centroid of the single largest exterior ring across the given geometries (lon, lat)."""
    best_area = -1.0
    best = None
    for g in geoms:
        for ring in each_ring(g):
            if len(ring) < 4:
                continue
            area, cx, cy = ring_area_centroid(ring)
            if abs(area) > best_area:
                best_area = abs(area)
                best = (cx, cy)
    return best


def round_geom(geom, dp):
    """Round coordinates and drop consecutive duplicate points; returns MultiPolygon coords list."""
    def round_ring(ring):
        out = []
        last = None
        for pt in ring:
            rp = [round(pt[0], dp), round(pt[1], dp)]
            if rp != last:
                out.append(rp)
                last = rp
        # ensure closed
        if len(out) >= 3 and out[0] != out[-1]:
            out.append(out[0])
        return out

    polys = []
    if geom["type"] == "Polygon":
        src = [geom["coordinates"]]
    elif geom["type"] == "MultiPolygon":
        src = geom["coordinates"]
    else:
        return polys
    for poly in src:
        rings = []
        for ring in poly:
            rr = round_ring(ring)
            if len(rr) >= 4:
                rings.append(rr)
        if rings:
            polys.append(rings)
    return polys


# --------------------------------------------------------------------------- #
# colour ramps (evaluated in Python for the legends, mirrored in JS at runtime)
# --------------------------------------------------------------------------- #
def build_data():
    log("Loading CSVs ...")
    scores = pd.read_csv(os.path.join(DATA, "away_draw_scores.csv"))
    scores["TEAM_NAME"] = scores["TEAM_NAME"].map(lambda s: unicodedata.normalize("NFC", str(s)))
    names = list(scores["TEAM_NAME"])

    def load_matrix(fn):
        m = pd.read_csv(os.path.join(DATA, fn), index_col=0)
        m = m.loc[:, ~m.columns.str.startswith("Unnamed")]
        m.index = [unicodedata.normalize("NFC", str(x)) for x in m.index]
        m.columns = [unicodedata.normalize("NFC", str(x)) for x in m.columns]
        return m

    m1 = load_matrix("rel_att_matrix.csv")
    m2 = load_matrix("rel_att_matrix2.csv")
    assert list(m1.index) == names and list(m1.columns) == names, "matrix1 keys misaligned"
    assert list(m2.index) == names and list(m2.columns) == names, "matrix2 keys misaligned"

    log("Loading Natural Earth subunits ...")
    fetch(NE_URL, os.path.join(CACHE, "ne_50m_subunits.geojson"))
    with open(os.path.join(CACHE, "ne_50m_subunits.geojson"), encoding="utf-8") as fh:
        ne = json.load(fh)
    feats = ne["features"]

    # ---- match each association to NE features, build merged geometry + centroid ----
    log("Matching associations to polygons ...")
    name_to_idx = {n: i for i, n in enumerate(names)}
    geo_features = []
    centroids = {}      # name -> [lon, lat]
    missing = []

    for name in names:
        if name in POINT_NODES:
            lon, lat = POINT_NODES[name]
            centroids[name] = [round(lon, CENTROID_DP), round(lat, CENTROID_DP)]
            continue
        pred = ne_match_predicate(name)
        matched = [f for f in feats if pred(f["properties"])]
        if not matched:
            missing.append(name)
            continue
        geoms = [f["geometry"] for f in matched]
        # centroid
        if name in CENTROID_OVERRIDE:
            lon, lat = CENTROID_OVERRIDE[name]
        else:
            c = largest_ring_centroid(geoms)
            if c is None:
                missing.append(name)
                continue
            lon, lat = c
        centroids[name] = [round(lon, CENTROID_DP), round(lat, CENTROID_DP)]
        # merge into one MultiPolygon, rounded
        multi = []
        for g in geoms:
            multi.extend(round_geom(g, COORD_DP))
        geo_features.append({
            "type": "Feature",
            "properties": {"i": name_to_idx[name], "name": name},
            "geometry": {"type": "MultiPolygon", "coordinates": multi},
        })

    if missing:
        raise SystemExit("ERROR: no geometry/centroid for: %r" % missing)

    geojson = {"type": "FeatureCollection", "features": geo_features}

    # ---- nodes ----
    srow = scores.set_index("TEAM_NAME")
    nodes = []
    for i, name in enumerate(names):
        lon, lat = centroids[name]
        nodes.append({
            "i": i,
            "name": name,
            "mean": round(float(srow.loc[name, "mean"]), 4),
            "median": round(float(srow.loc[name, "median"]), 4),
            "n": int(srow.loc[name, "n_away_games"]),
            "lon": lon,
            "lat": lat,
            "poly": name not in POINT_NODES,
        })

    # ---- edges: away (col) -> host (row), weight = M[host, away] ----
    log("Building edges ...")
    edges = []
    weights = []
    for hi, host in enumerate(names):           # row
        for ai, away in enumerate(names):       # col
            if hi == ai:
                continue
            v = m1.iat[hi, ai]
            if pd.isna(v):
                continue
            w = round(float(v), WEIGHT_DP)
            g2 = not pd.isna(m2.iat[hi, ai])
            edges.append({"a": ai, "b": hi, "w": w, "g2": g2})  # a=away(from), b=host(to)
            weights.append(w)

    weights.sort()
    n = len(weights)

    def pct(p):
        return weights[min(n - 1, max(0, int(p * (n - 1))))]

    pool_mean = float(scores["mean"].mean())
    pool_median = float(scores["median"].mean())

    n_g2 = sum(1 for e in edges if e["g2"])
    log("  nodes=%d  edges(>=1)=%d  edges(>=2)=%d" % (len(nodes), len(edges), n_g2))

    data = {
        "nodes": nodes,
        "edges": edges,
        "geo": geojson,
        "stat": {
            "mean":   {"min": round(float(scores["mean"].min()), 4),
                       "max": round(float(scores["mean"].max()), 4),
                       "pool": round(pool_mean, 4)},
            "median": {"min": round(float(scores["median"].min()), 4),
                       "max": round(float(scores["median"].max()), 4),
                       "pool": round(pool_median, 4)},
        },
        "wlo": round(pct(0.02), 3),
        "whi": round(pct(0.98), 3),
        "wmin": round(weights[0], 3),
        "wmax": round(weights[-1], 3),
        "counts": {"g1": len(edges), "g2": n_g2},
    }
    return data


# --------------------------------------------------------------------------- #
# HTML assembly
# --------------------------------------------------------------------------- #
APP_JS = r"""
/* ===== UEFA away-draw map: nodes + directional ego-network edges ===== */
(function () {
  "use strict";

  function fail(msg) {
    var box = document.getElementById("errbox");
    if (box) { box.style.display = "block"; box.textContent = "Error: " + msg; }
    if (window.console) console.error(msg);
  }
  window.addEventListener("error", function (e) {
    fail((e && e.message) ? e.message : String(e));
  });

  try {
    if (typeof L === "undefined") throw new Error("Leaflet failed to load");
    var D = window.MAP_DATA;
    if (!D) throw new Error("embedded data missing");

    // ---------- colour helpers ----------
    function hex(c) {
      return [parseInt(c.slice(1, 3), 16), parseInt(c.slice(3, 5), 16), parseInt(c.slice(5, 7), 16)];
    }
    function lerp(a, b, t) { return Math.round(a + (b - a) * t); }
    function rampColor(stops, t) {
      t = Math.max(0, Math.min(1, t));
      var seg = t * (stops.length - 1);
      var i = Math.min(stops.length - 2, Math.floor(seg));
      var f = seg - i, a = hex(stops[i]), b = hex(stops[i + 1]);
      return "rgb(" + lerp(a[0], b[0], f) + "," + lerp(a[1], b[1], f) + "," + lerp(a[2], b[2], f) + ")";
    }
    // Node scale: diverging blue<->white<->red (red = higher draw factor),
    // pure white anchored at the pooled mean.
    var BLUE = ["#2166ac", "#4393c3", "#92c5de", "#d1e5f0", "#f7f7f7"];   // min -> pool
    var RED  = ["#f7f7f7", "#fddbc7", "#f4a582", "#d6604d", "#b2182b"];   // pool -> max
    function nodeColor(v, stat) {
      var s = D.stat[stat], mid = s.pool;
      if (v <= mid) {
        var t = (s.min === mid) ? 1 : (v - s.min) / (mid - s.min);  // 0..1, low->high
        return rampColor(BLUE, t);            // min=deep blue, mid=pale blue
      }
      var u = (s.max === mid) ? 0 : (v - mid) / (s.max - mid);
      return rampColor(RED, u);               // mid=pale red, max=deep red
    }
    // Edge scale: sequential GREEN ramp -- deliberately distinct from blue/red nodes.
    var EDGE = ["#ffffe5", "#d9f0a3", "#addd8e", "#78c679", "#41ab5d", "#238443", "#005a32"];
    function edgeNorm(w) {
      var lo = D.wlo, hi = D.whi;
      return (hi === lo) ? 0.5 : Math.max(0, Math.min(1, (w - lo) / (hi - lo)));
    }
    function edgeColor(w) { return rampColor(EDGE, edgeNorm(w)); }
    function edgeWeight(w) { return 1.3 + 4.2 * edgeNorm(w); }

    // ---------- state ----------
    var stat = "mean";        // "mean" | "median"
    var minG2 = false;        // false = >=1 game, true = >=2 games
    var showAll = false;
    var dir = "away";         // "away" = focus is the away team; "home" = focus is the host
    var pinned = null;        // pinned node index or null
    var hovered = null;       // currently displayed ego index or null

    // is edge e in the active direction for focus i?
    function inDir(e, i) { return dir === "away" ? e.a === i : e.b === i; }

    // adjacency for ego networks
    var adj = [];
    for (var i = 0; i < D.nodes.length; i++) adj.push([]);
    D.edges.forEach(function (e, k) { e.k = k; adj[e.a].push(e); adj[e.b].push(e); });

    function edgeVisible(e) { return minG2 ? e.g2 : true; }

    // node index -> set of partner indices under current games + direction filter
    function neighborsOf(i) {
      var set = {};
      adj[i].forEach(function (e) {
        if (!edgeVisible(e) || !inDir(e, i)) return;
        set[e.a === i ? e.b : e.a] = true;
      });
      return set;
    }
    // nodes that have at least one visible edge under the current filter
    function activeNodes() {
      var set = {};
      D.edges.forEach(function (e) { if (edgeVisible(e)) { set[e.a] = true; set[e.b] = true; } });
      return set;
    }

    // ---------- map ----------
    var map = L.map("map", { center: [54, 14], zoom: 4, worldCopyJump: false,
                             minZoom: 3, maxZoom: 8, zoomControl: true });
    try {
      L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", {
        maxZoom: 8, opacity: 0.55,
        attribution: '&copy; OpenStreetMap contributors'
      }).addTo(map).on("tileerror", function () { /* offline: ignore */ });
    } catch (e) { /* tiles optional */ }

    map.createPane("edges");
    map.getPane("edges").style.zIndex = 450;        // above polygons (400), below markers (600)
    map.getPane("edges").style.pointerEvents = "none";

    var egoLayer = L.layerGroup().addTo(map);

    // ---------- nodes ----------
    var layerByIdx = {};       // idx -> polygon layer (or marker)
    var activeSet = activeNodes();

    function baseStyle(i) {
      var nd = D.nodes[i];
      if (minG2 && !activeSet[i]) {
        return { fillColor: "#d6d6d6", color: "#9a9a9a", weight: 1, fillOpacity: 0.45, opacity: 1 };
      }
      return { fillColor: nodeColor(nd[stat], stat), color: "#3a3a3a", weight: 1,
               fillOpacity: 0.82, opacity: 1 };
    }

    function tooltipHtml(nd) {
      return "<b>" + nd.name + "</b><br>draw factor (" + stat + "): <b>"
        + nd[stat].toFixed(2) + "</b><br>mean " + nd.mean.toFixed(2)
        + " &middot; median " + nd.median.toFixed(2)
        + "<br>away games: " + nd.n;
    }

    var geoLayer = L.geoJSON(D.geo, {
      style: function (f) { return baseStyle(f.properties.i); },
      onEachFeature: function (f, layer) {
        var i = f.properties.i;
        layerByIdx[i] = layer;
        layer.bindTooltip(tooltipHtml(D.nodes[i]), { sticky: true });
        layer.on("mouseover", function () { onHover(i); });
        layer.on("mouseout", function () { onOut(i); });
        layer.on("click", function (ev) { L.DomEvent.stop(ev); onClick(i); });
      }
    }).addTo(map);

    // point nodes (e.g. Gibraltar)
    D.nodes.forEach(function (nd) {
      if (nd.poly) return;
      var mk = L.circleMarker([nd.lat, nd.lon],
        { radius: 6, pane: "markerPane", weight: 1.5 });
      mk.setStyle(toMarkerStyle(baseStyle(nd.i)));
      mk.bindTooltip(tooltipHtml(nd), { sticky: true });
      mk.on("mouseover", function () { onHover(nd.i); });
      mk.on("mouseout", function () { onOut(nd.i); });
      mk.on("click", function (ev) { L.DomEvent.stop(ev); onClick(nd.i); });
      mk.addTo(map);
      layerByIdx[nd.i] = mk;
    });

    function toMarkerStyle(s) {
      return { radius: 6, fillColor: s.fillColor, color: s.color,
               weight: s.weight, fillOpacity: s.fillOpacity, opacity: s.opacity };
    }
    function setStyle(i, s) {
      var ly = layerByIdx[i];
      if (!ly) return;
      if (ly.setStyle) ly.setStyle(D.nodes[i].poly ? s : toMarkerStyle(s));
    }

    // ---------- edge rendering ----------
    function bezier(a, b, bend) {
      var lat1 = a[0], lng1 = a[1], lat2 = b[0], lng2 = b[1];
      var dlat = lat2 - lat1, dlng = lng2 - lng1;
      var dist = Math.sqrt(dlat * dlat + dlng * dlng) || 1e-6;
      var plat = -dlng, plng = dlat;                 // left perpendicular of a->b
      var off = bend * dist;
      var clat = (lat1 + lat2) / 2 + plat / dist * off;
      var clng = (lng1 + lng2) / 2 + plng / dist * off;
      var pts = [], N = 20;
      for (var k = 0; k <= N; k++) {
        var t = k / N, mt = 1 - t;
        pts.push([mt * mt * lat1 + 2 * mt * t * clat + t * t * lat2,
                  mt * mt * lng1 + 2 * mt * t * clng + t * t * lng2]);
      }
      return pts;
    }
    function arrowHead(pts, color) {
      var n = pts.length;
      var tip = map.latLngToLayerPoint(L.latLng(pts[n - 1]));
      var back = map.latLngToLayerPoint(L.latLng(pts[Math.max(0, n - 3)]));
      var ang = Math.atan2(tip.y - back.y, tip.x - back.x);
      var size = 10, spread = 0.45;
      var p1 = L.point(tip.x - size * Math.cos(ang - spread), tip.y - size * Math.sin(ang - spread));
      var p2 = L.point(tip.x - size * Math.cos(ang + spread), tip.y - size * Math.sin(ang + spread));
      return L.polygon([map.layerPointToLatLng(tip),
                        map.layerPointToLatLng(p1),
                        map.layerPointToLatLng(p2)],
        { pane: "edges", color: color, weight: 0, fillColor: color, fillOpacity: 0.95,
          interactive: false });
    }
    function drawEdge(e, opacity, withArrow) {
      var A = D.nodes[e.a], B = D.nodes[e.b];   // away -> host
      var pts = bezier([A.lat, A.lon], [B.lat, B.lon], 0.16);
      var col = edgeColor(e.w);
      L.polyline(pts, { pane: "edges", color: col, weight: edgeWeight(e.w),
                        opacity: opacity, interactive: false }).addTo(egoLayer);
      if (withArrow) arrowHead(pts, col).setStyle({ fillOpacity: opacity }).addTo(egoLayer);
    }

    function render() {
      egoLayer.clearLayers();
      var focus = (pinned !== null) ? pinned : hovered;
      var shown = 0;

      // No focus: reset all node styles, optionally show the full edge set (no arrows).
      if (focus === null) {
        D.nodes.forEach(function (nd) { setStyle(nd.i, baseStyle(nd.i)); });
        if (showAll) {
          D.edges.forEach(function (e) { if (edgeVisible(e)) { drawEdge(e, 0.45, false); shown++; } });
        }
        readout(null, shown);
        return;
      }

      var nb = neighborsOf(focus);
      // fade non-incident nodes; keep focus + partners coloured
      D.nodes.forEach(function (nd) {
        if (nd.i === focus || nb[nd.i]) {
          setStyle(nd.i, baseStyle(nd.i));
        } else {
          setStyle(nd.i, { fillColor: "#e8e8e8", color: "#cfcfcf", weight: 1,
                           fillOpacity: 0.12, opacity: 0.5, radius: 6 });
        }
      });
      adj[focus].forEach(function (e) {
        if (!edgeVisible(e) || !inDir(e, focus)) return;
        drawEdge(e, 0.92, true);
        shown++;
      });
      // emphasise the focus outline
      var fs = baseStyle(focus); fs = Object.assign({}, fs, { weight: 2.5, color: "#111" });
      setStyle(focus, fs);
      readout(focus, shown);
    }

    // ---------- interaction ----------
    function onHover(i) { if (pinned === null) { hovered = i; render(); } }
    function onOut(i)   { if (pinned === null) { hovered = null; render(); } }
    function onClick(i) {
      pinned = (pinned === i) ? null : i;
      hovered = null;
      render();
    }
    map.on("click", function () { if (pinned !== null) { pinned = null; render(); } });
    map.on("zoomend", function () { render(); });   // re-fit pixel-space arrowheads

    // ---------- controls ----------
    function readout(focus, n) {
      document.getElementById("edgecount").textContent = n;
      var info = document.getElementById("egoinfo");
      if (focus === null) {
        info.innerHTML = showAll ? "Showing all edges."
                                 : "Pick a country to see its draw network.";
        return;
      }
      var nm = D.nodes[focus].name;
      if (dir === "away") {
        info.innerHTML = "<b>" + nm + "</b> playing away &rarr; " + n + " host" + (n === 1 ? "" : "s");
      } else {
        info.innerHTML = n + " visitor" + (n === 1 ? "" : "s") + " playing away &rarr; <b>" + nm + "</b>";
      }
    }
    document.getElementById("statToggle").addEventListener("change", function (e) {
      stat = e.target.checked ? "median" : "mean";
      document.getElementById("statLabel").textContent = e.target.checked ? "Median" : "Mean";
      activeSet = activeNodes();
      render();
      buildNodeLegend();
    });
    document.getElementById("gamesToggle").addEventListener("change", function (e) {
      minG2 = e.target.checked;
      document.getElementById("gamesLabel").textContent = minG2 ? "≥ 2 games" : "≥ 1 game";
      activeSet = activeNodes();
      render();
    });
    document.getElementById("allToggle").addEventListener("change", function (e) {
      showAll = e.target.checked;
      render();
    });
    var dirSeg = document.getElementById("dirSeg");
    dirSeg.addEventListener("click", function (e) {
      var btn = e.target.closest ? e.target.closest("button") : null;
      if (!btn) return;
      dir = btn.getAttribute("data-dir");
      var btns = dirSeg.querySelectorAll("button");
      for (var j = 0; j < btns.length; j++) {
        if (btns[j] === btn) { btns[j].className = "on"; } else { btns[j].className = ""; }
      }
      render();
    });

    // ---------- legends ----------
    function buildNodeLegend() {
      var s = D.stat[stat];
      document.getElementById("nlNote").textContent = "white = pooled " + stat;
      var c = document.getElementById("nodeRamp");
      var grad = "linear-gradient(to right,"
        + nodeColor(s.min, stat) + "," + nodeColor(s.pool, stat) + "," + nodeColor(s.max, stat) + ")";
      c.style.background = grad;
      document.getElementById("nlMin").textContent = s.min.toFixed(2);
      document.getElementById("nlMid").textContent = s.pool.toFixed(2);
      document.getElementById("nlMax").textContent = s.max.toFixed(2);
    }
    function buildEdgeLegend() {
      var c = document.getElementById("edgeRamp");
      var stops = [];
      for (var t = 0; t <= 1.0001; t += 0.1) stops.push(rampColor(EDGE, t));
      c.style.background = "linear-gradient(to right," + stops.join(",") + ")";
      document.getElementById("elMin").textContent = D.wlo.toFixed(2);
      document.getElementById("elMax").textContent = D.whi.toFixed(2);
    }
    buildNodeLegend();
    buildEdgeLegend();

    // fit to polygons
    try { map.fitBounds(geoLayer.getBounds().pad(0.04)); } catch (e) { /* keep default view */ }
    render();
    document.getElementById("status").textContent = D.nodes.length + " associations loaded";
  } catch (err) {
    fail(err && err.message ? err.message : String(err));
  }
})();
"""


def build_html(data, leaflet_js, leaflet_css):
    blob = json.dumps(data, separators=(",", ":"), ensure_ascii=False)
    # guard the embedded blob against an accidental </script>
    blob = blob.replace("</", "<\\/")
    html = HTML_TEMPLATE.format(
        leaflet_css=leaflet_css,
        leaflet_js=leaflet_js,
        data_blob=blob,
        app_js=APP_JS,
    )
    return html


HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>UEFA Away-Draw Factors &amp; Draw Network</title>
<style>
{leaflet_css}
</style>
<style>
  html, body {{ margin: 0; height: 100%; font-family: system-ui, Segoe UI, Arial, sans-serif; }}
  #map {{ position: absolute; inset: 0; background: #aadaff; }}
  /* Remove the browser focus outline that boxes a clicked/pinned country. */
  .leaflet-container .leaflet-interactive:focus,
  .leaflet-container svg:focus,
  .leaflet-container path:focus {{ outline: none; }}
  .panel {{
    position: absolute; z-index: 1000; background: rgba(255,255,255,0.95);
    border: 1px solid #c8c8c8; border-radius: 8px; padding: 10px 12px;
    box-shadow: 0 1px 6px rgba(0,0,0,0.2); font-size: 13px; line-height: 1.45;
  }}
  #controls {{ top: 10px; left: 50px; max-width: 250px; }}
  #legend   {{ bottom: 14px; left: 10px; }}
  #controls h1 {{ font-size: 14px; margin: 0 0 6px; }}
  #controls .row {{ display: flex; align-items: center; gap: 8px; margin: 6px 0; }}
  .switch {{ position: relative; display: inline-block; width: 40px; height: 20px; flex: none; }}
  .switch input {{ opacity: 0; width: 0; height: 0; }}
  .slider {{ position: absolute; cursor: pointer; inset: 0; background: #bbb;
             transition: .2s; border-radius: 20px; }}
  .slider:before {{ position: absolute; content: ""; height: 14px; width: 14px; left: 3px;
                    bottom: 3px; background: #fff; transition: .2s; border-radius: 50%; }}
  input:checked + .slider {{ background: #4a7fb5; }}
  input:checked + .slider:before {{ transform: translateX(20px); }}
  .seg {{ display: inline-flex; border: 1px solid #4a7fb5; border-radius: 6px; overflow: hidden; }}
  .seg button {{ border: 0; background: #fff; color: #4a7fb5; padding: 3px 9px;
                 font-size: 12px; cursor: pointer; font-family: inherit; }}
  .seg button.on {{ background: #4a7fb5; color: #fff; }}
  .seg button + button {{ border-left: 1px solid #4a7fb5; }}
  .ramp {{ height: 12px; border-radius: 3px; border: 1px solid #aaa; margin: 3px 0; }}
  .ticks {{ display: flex; justify-content: space-between; font-size: 11px; color: #444; }}
  .muted {{ color: #666; font-size: 11px; }}
  #errbox {{ display: none; position: absolute; z-index: 2000; top: 10px; right: 10px;
             max-width: 320px; background: #b2182b; color: #fff; padding: 10px 12px;
             border-radius: 6px; font-size: 13px; box-shadow: 0 2px 8px rgba(0,0,0,0.3); }}
  .sec {{ margin-top: 9px; padding-top: 8px; border-top: 1px solid #e2e2e2; }}
  b.k {{ font-weight: 600; }}
</style>
</head>
<body>
<div id="map"></div>
<div id="errbox"></div>

<div id="controls" class="panel">
  <h1>UEFA Away-Draw Network</h1>
  <div class="muted" id="status">loading&hellip;</div>

  <div class="row">
    <label class="switch"><input type="checkbox" id="statToggle"><span class="slider"></span></label>
    <span>Colour by <b class="k" id="statLabel">Mean</b></span>
  </div>

  <div class="row">
    <label class="switch"><input type="checkbox" id="gamesToggle"><span class="slider"></span></label>
    <span>Pairs: <b class="k" id="gamesLabel">&ge; 1 game</b></span>
  </div>

  <div class="row">
    <span>Show:</span>
    <div class="seg" id="dirSeg">
      <button type="button" data-dir="away" class="on"
              title="The selected country playing away at others (arrows point outward)">Away games</button>
      <button type="button" data-dir="home"
              title="Other countries playing away at the selected country (arrows point inward)">Home games</button>
    </div>
  </div>

  <div class="row">
    <label class="switch"><input type="checkbox" id="allToggle"><span class="slider"></span></label>
    <span>Show all edges</span>
  </div>

  <div class="muted sec">
    Hover a country; click to pin (click empty space to clear).<br>
    <span id="egoinfo">Pick a country to see its draw network.</span><br>
    Visible edges: <b class="k" id="edgecount">0</b>
  </div>
</div>

<div id="legend" class="panel">
  <div><b class="k">Draw factor</b> (<span id="nlNote">white = pooled mean</span>)</div>
  <div class="ramp" id="nodeRamp"></div>
  <div class="ticks"><span id="nlMin"></span><span id="nlMid"></span><span id="nlMax"></span></div>
  <div class="sec"><b class="k">Edge weight</b> (pair factor)</div>
  <div class="ramp" id="edgeRamp"></div>
  <div class="ticks"><span id="elMin"></span><span id="elMax"></span></div>
  <div class="muted">thicker &amp; darker = stronger pair factor</div>
</div>

<script>
{leaflet_js}
</script>
<script>
window.MAP_DATA = {data_blob};
</script>
<script>
{app_js}
</script>
</body>
</html>
"""


def syntax_check(app_js):
    """node --check the app script (Leaflet lib is upstream, assumed valid)."""
    node = None
    for cand in ("node", "node.exe"):
        try:
            subprocess.run([cand, "--version"], capture_output=True, check=True)
            node = cand
            break
        except Exception:
            continue
    if not node:
        log("  (node not found; skipping JS syntax check)")
        return
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as fh:
        fh.write("var window={addEventListener:function(){},MAP_DATA:{}};var document={getElementById:function(){return{style:{},addEventListener:function(){}}}};var L;\n")
        fh.write(app_js)
        tmp = fh.name
    try:
        r = subprocess.run([node, "--check", tmp], capture_output=True, text=True)
        if r.returncode != 0:
            raise SystemExit("JS syntax check FAILED:\n" + r.stderr)
        log("  app JS syntax OK")
    finally:
        os.unlink(tmp)


def json_check(html):
    """Confirm the embedded data blob round-trips as JSON."""
    start = html.index("window.MAP_DATA = ") + len("window.MAP_DATA = ")
    end = html.index(";\n", start)
    blob = html[start:end].replace("<\\/", "</")
    json.loads(blob)
    log("  embedded JSON OK")


def main():
    data = build_data()

    log("Inlining Leaflet ...")
    fetch(LEAFLET_JS_URL, os.path.join(CACHE, "leaflet.js"))
    fetch(LEAFLET_CSS_URL, os.path.join(CACHE, "leaflet.css"))
    with open(os.path.join(CACHE, "leaflet.js"), encoding="utf-8") as fh:
        leaflet_js = fh.read()
    with open(os.path.join(CACHE, "leaflet.css"), encoding="utf-8") as fh:
        leaflet_css = fh.read()
    # Leaflet CSS references marker images by relative URL; we use no default markers,
    # but neutralise the url() refs so an offline browser never probes for them.
    leaflet_css = leaflet_css.replace("url(images/", "url(data:,#")

    log("Assembling HTML ...")
    html = build_html(data, leaflet_js, leaflet_css)

    log("Checking generated script blocks ...")
    syntax_check(APP_JS)
    json_check(html)

    out = os.path.join(ROOT, "away_draw_map.html")
    with open(out, "w", encoding="utf-8") as fh:
        fh.write(html)
    log("Wrote %s (%.0f KB)" % (out, os.path.getsize(out) / 1024))

    redirect = (
        "<!DOCTYPE html><html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<meta http-equiv=\"refresh\" content=\"0; url=away_draw_map.html\">"
        "<title>UEFA Away-Draw Network</title></head>"
        "<body>Redirecting to <a href=\"away_draw_map.html\">the map</a>&hellip;</body></html>\n"
    )
    with open(os.path.join(ROOT, "index.html"), "w", encoding="utf-8") as fh:
        fh.write(redirect)
    log("Wrote index.html (Pages redirect)")
    log("Done.")


if __name__ == "__main__":
    main()
