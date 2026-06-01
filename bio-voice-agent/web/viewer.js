// Mol* side panel — renders the agent's viewer commands via MolViewSpec (MVS).
//
// Loaded from the vendored Mol* build at /static/vendor/molstar.js (a molstar
// v5 / molstar-proto build; swapped off the CDN). It exposes the MVS builder +
// loader (PluginExtensions.mvs + viewer.loadMvsData). MVS takes the project's
// {label_asym_id, auth_seq_id, ...} selectors and does select -> represent ->
// color -> camera -> transform -> clip declaratively. We keep a scene model and
// rebuild an MVS snapshot per command (MVS is declarative: a load replaces the
// scene). Spin/rock isn't MVS (it's a runtime canvas3d setting) so it's applied
// to the plugin directly and re-applied after each MVS load.

let viewer = null;     // molstar Viewer wrapper
let mvs = null;        // molstar.PluginExtensions.mvs
const setViewerStatus = (s) => { const el = document.getElementById("vstatus"); if (el) el.textContent = s; };

const scene = {
  pdbId: null,
  assembly: null,        // null = deposited model; else biological assembly id ("first"/"1"/…)
  baseRep: "cartoon",
  baseColor: null,       // {color} or {scheme}
  colorLayers: [],       // [{selector, color?, scheme?}] recolor PARTS of the base rep (multilayer theme)
  extras: [],            // [{selector, type, color}] extra representations on a selection
  focusSel: undefined,   // selection to frame (undefined = none yet)
  camera: null,          // {target, position, up} — takes precedence over focus
  background: null,      // color name/hex
  rotation: null,        // 3x3 column-major matrix (accumulated)
  clip: null,            // {axis, offset, invert}
  animate: null,         // {mode:"spin"|"rock", speed}
  measurements: [],      // [{type:"distance",a,b} | {type:"angle",a,b,c}]
  labels: [],            // [{selector, text}]
  emphasis: null,        // {selector,color?} currently "pointed at" (emissive glow); replaces prior
  symmetry: false,       // show assembly symmetry axes/cage (imperative, re-applied after each rebuild)
};

// Emissive glow level for the "emphasize" overlay (0..1). Mirrors the MVS color
// custom-channel pattern: representation params are set via .custom().
const EMPHASIS_EMISSIVE = 0.85;

async function initViewer() {
  viewer = await molstar.Viewer.create("viewer", {
    layoutIsExpanded: false, layoutShowControls: false,
    layoutShowSequence: true, viewportShowExpand: true, pdbProvider: "rcsb",
  });
  mvs = molstar.PluginExtensions.mvs;
  setViewerStatus("viewer ready");
}

// Agent selection spec -> MVS ComponentExpression selector.
const SEL_KEYWORDS = new Set(["all","polymer","protein","nucleic","branched","ligand","ion","water","coarse"]);
function toMvsSelector(sel) {
  if (!sel) return "all";
  if (typeof sel === "string") return SEL_KEYWORDS.has(sel) ? sel : "all";   // MVS static keyword
  const s = {};
  if (sel.chain) s.auth_asym_id = sel.chain;
  if (sel.ligand) s.label_comp_id = sel.ligand;
  if (sel.atom) s.label_atom_id = sel.atom;
  if (sel.auth_seq_id != null) s.auth_seq_id = sel.auth_seq_id;
  if (Array.isArray(sel.resi_range)) { s.beg_auth_seq_id = sel.resi_range[0]; s.end_auth_seq_id = sel.resi_range[1]; }
  return Object.keys(s).length ? s : "all";
}

const REP_MAP = { "ball-and-stick": "ball_and_stick", "ball_and_stick": "ball_and_stick",
                  cartoon: "cartoon", surface: "surface", spacefill: "spacefill", line: "line",
                  backbone: "backbone", carbohydrate: "carbohydrate", putty: "putty" };
const normRep = (t) => REP_MAP[t] || "cartoon";

const SCHEME_MAP = { chain: "chain-id", "chain-id": "chain-id", element: "element-symbol",
  "element-symbol": "element-symbol", hydrophobicity: "hydrophobicity",
  "secondary-structure": "secondary-structure", sstruc: "secondary-structure",
  bfactor: "uncertainty", "b-factor": "uncertainty", residue: "residue-name",
  "residue-name": "residue-name", "molecule-type": "molecule-type" };
function applyColor(rep, { color, scheme, selector } = {}) {
  // A color node with a `selector` recolors only that part of the rep; multiple
  // such nodes on one representation compose into a multilayer color theme
  // (base color/scheme first, then per-selection overrides). Without a selector
  // it colors the whole representation.
  const sel = selector !== undefined ? { selector: toMvsSelector(selector) } : {};
  if (scheme) rep.color({ ...sel, custom: { molstar_color_theme_name: SCHEME_MAP[scheme] || scheme } });
  else if (color) rep.color({ ...sel, color });
}

// axis + degrees -> 3x3 rotation matrix, flattened column-major (MVS format).
function rotMatrix(axis, deg) {
  const r = (deg * Math.PI) / 180, c = Math.cos(r), s = Math.sin(r);
  if (axis === "x") return [1, 0, 0, 0, c, s, 0, -s, c];
  if (axis === "y") return [c, 0, -s, 0, 1, 0, s, 0, c];
  return [c, s, 0, -s, c, 0, 0, 0, 1]; // z
}
// 3x3 * 3x3, column-major (applies A after B).
function matmul3(A, B) {
  const o = new Array(9).fill(0);
  for (let col = 0; col < 3; col++)
    for (let row = 0; row < 3; row++)
      o[col * 3 + row] = A[row] * B[col * 3] + A[3 + row] * B[col * 3 + 1] + A[6 + row] * B[col * 3 + 2];
  return o;
}

function clipParams(c) {
  const n = c.axis === "x" ? [1, 0, 0] : c.axis === "y" ? [0, 1, 0] : [0, 0, 1];
  return { type: "plane", normal: n, point: [n[0] * c.offset, n[1] * c.offset, n[2] * c.offset],
           variant: "pixel", invert: !!c.invert };
}

// Re-apply the runtime spin/rock (canvas3d), since loadMvsData resets canvas props.
function applyAnimate() {
  if (!viewer) return;
  const a = scene.animate;
  const name = a ? a.mode : "off";
  // spin/rock REQUIRE an axis (Vec3, camera space) — without it the trackball
  // tick dereferences axis[0] on undefined and throws. Default [0,-1,0] (Y).
  const AXIS = [0, -1, 0];
  const params = name === "spin" ? { speed: a.speed != null ? a.speed : 0.3, axis: AXIS }
    : name === "rock" ? { speed: a.speed != null ? a.speed : 0.5, angle: 15, axis: AXIS } : {};
  try { viewer.plugin.canvas3d?.setProps({ trackball: { animate: { name, params } } }); }
  catch (e) { console.warn("animate failed", e); }
}

// Build one scene's MVS tree into builder `b` (one snapshot). Shared by the
// single-state rebuild() and the multi-snapshot story player so a keyframe is
// just a scene object. `s` is a scene-shaped object.
function buildSceneInto(b, s) {
  if (s.background) b.canvas({ background_color: s.background });

  const parsed = b.download({ url: `https://files.rcsb.org/download/${s.pdbId}.cif` }).parse({ format: "mmcif" });
  let structure;
  if (s.assembly) {
    const aid = (s.assembly === "first" || s.assembly === true) ? null : String(s.assembly);
    structure = parsed.assemblyStructure(aid ? { assembly_id: aid } : {});
  } else {
    structure = parsed.modelStructure({});
  }
  if (s.rotation) structure.transform({ rotation: s.rotation, rotation_center: "centroid" });

  const baseRep = structure.component({ selector: "polymer" }).representation({ type: s.baseRep });
  if (s.baseColor) applyColor(baseRep, s.baseColor);
  // Recolor selected parts of the base rep (e.g. "color chain A yellow"): added
  // as color LAYERS on the same representation, not overlapping extra reps.
  for (const cl of (s.colorLayers || [])) {
    applyColor(baseRep, { color: cl.color, scheme: cl.scheme, selector: cl.selector });
  }
  if (s.clip) baseRep.clip(clipParams(s.clip));

  for (const e of s.extras) {
    const rep = structure.component({ selector: toMvsSelector(e.selector) }).representation({ type: normRep(e.type) });
    if (e.color) applyColor(rep, { color: e.color });
  }

  // MVS primitives: distance/angle measurements + text labels (positions accept
  // selectors -> resolved to the selection's centroid).
  if (s.measurements && s.measurements.length) {
    const prims = structure.primitives();
    for (const m of s.measurements) {
      if (m.type === "angle") prims.angle({ a: toMvsSelector(m.a), b: toMvsSelector(m.b), c: toMvsSelector(m.c) });
      else prims.distance({ start: toMvsSelector(m.a), end: toMvsSelector(m.b) });
    }
  }
  for (const l of (s.labels || [])) {
    structure.component({ selector: toMvsSelector(l.selector) }).label({ text: l.text });
  }

  // "Emphasize" overlay: a glowing copy of the named selection so the agent can
  // point at what it's currently talking about. Drawn as ball-and-stick for
  // small things (ligand/atom/single residue) so they pop, else as the base rep,
  // with an emissive boost. Crucially we DON'T touch focus/camera here, so adding
  // it is an additive MVS delta (no reframe, no re-fetch — molstar reconciles).
  if (s.emphasis && s.emphasis.selector !== undefined) {
    const sel = s.emphasis.selector;
    const small = typeof sel === "string"
      ? (sel === "ligand" || sel === "ion" || sel === "water")
      : !!(sel && (sel.ligand || sel.atom || sel.auth_seq_id != null));
    // Emissive lives on the representation NODE's custom (the MVS loader merges
    // custom.molstar_representation_params into the rep's type params). There's no
    // .custom() method — pass it inline; representation() spreads extra keys onto
    // the node. (color/opacity are separate child nodes, added via .color().)
    const er = structure.component({ selector: toMvsSelector(sel) })
      .representation({
        type: small ? "ball_and_stick" : s.baseRep,
        custom: { molstar_representation_params: { emissive: EMPHASIS_EMISSIVE } },
      });
    if (s.emphasis.color) er.color({ color: s.emphasis.color });
  }

  if (s.camera) {
    b.camera({ target: s.camera.target, position: s.camera.position, up: s.camera.up || [0, 1, 0] });
  } else if (s.focusSel !== undefined) {
    // toMvsSelector(null) -> "all", i.e. frame the whole structure.
    structure.component({ selector: toMvsSelector(s.focusSel) }).focus({});
  }
  return structure;
}

// Assembly-symmetry axes/cage. This is an IMPERATIVE plugin feature (not MVS),
// so loadMvsData wipes it — we re-apply after every rebuild (like spin/rock).
// Works only for biological assemblies with RCSB symmetry data (viruses /
// capsids / oligomers); silently no-ops otherwise. The preset auto-fetches the
// symmetry data and draws the rotation axes + symmetry cage.
const SYMMETRY_PRESET = "preset-structure-representation-assembly-symmetry";
async function applySymmetry() {
  if (!viewer || !scene.symmetry) return;
  try {
    const cur = viewer.plugin.managers.structure.hierarchy.current;
    const st = cur && cur.structures && cur.structures[0];
    if (!st || !st.cell) return;
    await viewer.plugin.builders.structure.representation.applyPreset(st.cell, SYMMETRY_PRESET);
  } catch (e) { console.warn("symmetry axes failed", e); }
}

// Export the CURRENT 3D view as a downloadable model file. Uses molstar's
// geo-export (GeometryControls), which must be exposed on the global by the
// build (our vendored molstar-proto build does). Captures whatever is on screen
// — it's a one-shot action, not scene state, so nothing to persist/rebuild.
const _EXPORT_FORMATS = new Set(["glb", "stl", "obj", "usdz"]);
async function exportGeometry(format) {
  if (!viewer) throw new Error("viewer not ready");
  if (typeof molstar.GeometryControls !== "function") {
    throw new Error("this molstar build doesn't expose GeometryControls — rebuild with the geo-export export");
  }
  const fmt = _EXPORT_FORMATS.has(format) ? format : "glb";
  const gc = new molstar.GeometryControls(viewer.plugin);
  try { gc.behaviors.params.next({ ...gc.behaviors.params.value, format: fmt }); } catch (e) { /* glb default */ }
  const { blob, filename } = await gc.exportGeometry();   // {blob, filename} incl. extension
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url; a.download = filename; a.style.display = "none";
  document.body.appendChild(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 5000);
  setViewerStatus("exported " + filename);
  return filename;
}

async function rebuild() {
  if (!viewer || !mvs || !scene.pdbId) return;
  const b = mvs.MVSData.createBuilder();
  buildSceneInto(b, scene);
  await viewer.loadMvsData(mvs.MVSData.toMVSJ(b.getState()), "mvsj");
  applyAnimate();         // MVS load resets canvas3d, so re-apply spin/rock
  await applySymmetry();  // imperative; wiped by loadMvsData, so re-add if on
}

// Apply a keyframe (partial overrides) on top of the current scene, returning a
// fresh scene object for one snapshot. The structure (pdb/assembly/extras/
// measurements/labels) is inherited so it stays put while camera/color/etc.
// interpolate between snapshots.
function mergeKeyframe(base, kf) {
  const s = Object.assign({}, base);
  if (kf.focus !== undefined) { s.focusSel = kf.focus; s.camera = null; }
  if (kf.camera) { s.camera = kf.camera; }
  if (kf.color) { s.baseColor = kf.color.scheme ? { scheme: kf.color.scheme } : { color: kf.color.color || kf.color }; }
  if (kf.representation) { s.baseRep = normRep(kf.representation.type || kf.representation); }
  if (kf.background !== undefined) { s.background = kf.background; }
  if (kf.rotate) {
    const r = rotMatrix(kf.rotate.axis, kf.rotate.degrees);
    s.rotation = matmul3(r, base.rotation || [1, 0, 0, 0, 1, 0, 0, 0, 1]);
  }
  return s;
}

// Multi-snapshot MVS "story": Mol* interpolates the camera (and interpolatable
// representation properties) between consecutive snapshots over transition_ms,
// lingering linger_ms at each. This is MVS-native animation (not canvas3d spin).
async function playStory(keyframes) {
  if (!viewer || !mvs || !scene.pdbId || !Array.isArray(keyframes) || !keyframes.length) {
    throw new Error("animate needs a loaded structure and a non-empty keyframes list");
  }
  const snapshots = keyframes.map((kf, i) => {
    const b = mvs.MVSData.createBuilder();
    buildSceneInto(b, mergeKeyframe(scene, kf));
    return b.getState({
      key: "kf" + i,
      linger_duration_ms: kf.duration_ms != null ? kf.duration_ms : 1500,
      transition_duration_ms: kf.transition_ms != null ? kf.transition_ms : 1000,
    });
  });
  const multi = mvs.MVSData.createMultistate(snapshots, {
    title: "tour", description: "agent-driven camera/property tour",
  });
  await viewer.loadMvsData(mvs.MVSData.toMVSJ(multi), "mvsj");
}

async function handleViewerCommand(command, args = {}, id = null) {
  if (!viewer) {
    console.warn("viewer not ready for", command);
    if (window.onViewerResult) window.onViewerResult(command, false, "viewer not ready", id);
    return;
  }
  try {
    switch (command) {
      case "load_structure":
        scene.pdbId = (args.pdb_id || "").toUpperCase();
        scene.assembly = args.assembly || null;
        scene.baseRep = "cartoon"; scene.baseColor = null; scene.extras = []; scene.colorLayers = [];
        scene.focusSel = null; scene.camera = null; scene.rotation = null; scene.clip = null;
        scene.measurements = []; scene.labels = []; scene.emphasis = null;
        setViewerStatus("showing " + scene.pdbId + (scene.assembly ? " (assembly)" : ""));
        await rebuild();
        break;
      case "set_representation":
        if (args.selection) scene.extras.push({ selector: args.selection, type: args.type, color: args.color });
        else { scene.baseRep = normRep(args.type); if (args.color) scene.baseColor = { color: args.color }; }
        await rebuild();
        break;
      case "set_color": {
        const col = args.scheme ? { scheme: args.scheme } : { color: args.color };
        if (args.selection) {
          // Recolor just this part: a color layer on the base rep (keeps scheme,
          // unlike the old path which dropped it and drew a hidden overlay rep).
          scene.colorLayers.push({ selector: args.selection, color: args.color, scheme: args.scheme });
        } else {
          scene.baseColor = col;
        }
        await rebuild();
        break;
      }
      case "highlight":
        scene.extras.push({ selector: args.selection, type: "ball-and-stick", color: args.color || "orange" });
        scene.focusSel = args.selection; scene.camera = null;
        await rebuild();
        break;
      case "focus":
        scene.focusSel = args.selection || null; scene.camera = null;  // focus supersedes explicit camera
        await rebuild();
        break;
      case "emphasize":
        // Glow the named part WITHOUT moving the camera (additive MVS delta).
        // Replaces any prior emphasis -> a spotlight that follows the narration.
        // {clear:true} or no selection turns it off.
        scene.emphasis = (args.clear || (!args.selection && args.selection !== "all"))
          ? null : { selector: args.selection, color: args.color };
        await rebuild();
        break;
      case "show_symmetry":
        // Show/hide assembly symmetry axes + cage. Symmetry is defined per
        // biological assembly, so make sure one is loaded when turning it on.
        scene.symmetry = !(args.off === true || args.show === false);
        if (scene.symmetry && !scene.assembly) scene.assembly = "1";
        await rebuild();
        break;
      case "export_geometry":
        // One-shot: download the current view as glb/stl/obj/usdz (default glb).
        await exportGeometry((args.format || "glb").toLowerCase());
        break;
      case "set_camera":
        scene.camera = { target: args.target, position: args.position, up: args.up };
        await rebuild();
        break;
      case "rotate":
        scene.rotation = matmul3(rotMatrix(args.axis, args.degrees), scene.rotation || [1, 0, 0, 0, 1, 0, 0, 0, 1]);
        await rebuild();
        break;
      case "set_background":
        scene.background = args.color;
        await rebuild();
        break;
      case "clip":
        scene.clip = args.off ? null : { axis: args.axis, offset: args.offset || 0, invert: args.invert };
        await rebuild();
        break;
      case "spin":
        scene.animate = (args.mode === "off" || !args.mode) ? null : { mode: args.mode, speed: args.speed };
        applyAnimate();   // runtime only — no MVS rebuild needed
        setViewerStatus("animation: " + (args.mode || "off"));
        break;
      case "measure_distance":
        scene.measurements.push({ type: "distance", a: args.a, b: args.b });
        await rebuild();
        break;
      case "measure_angle":
        scene.measurements.push({ type: "angle", a: args.a, b: args.b, c: args.c });
        await rebuild();
        break;
      case "label":
        scene.labels.push({ selector: args.selection, text: args.text });
        await rebuild();
        break;
      case "animate":
        // MVS multi-snapshot tour: camera (+ interpolatable props) move between
        // keyframes. Each keyframe is a partial override of the current scene.
        await playStory(args.keyframes);
        setViewerStatus("playing tour (" + (args.keyframes ? args.keyframes.length : 0) + " keyframes)");
        break;
      case "reset":
        scene.baseRep = "cartoon"; scene.baseColor = null; scene.extras = []; scene.colorLayers = [];
        scene.focusSel = null; scene.camera = null; scene.rotation = null; scene.clip = null;
        scene.background = null; scene.assembly = null; scene.animate = null; scene.symmetry = false;
        scene.measurements = []; scene.labels = []; scene.emphasis = null;
        await rebuild();
        setViewerStatus("reset");
        break;
      default:
        throw new Error("unknown viewer command: " + command);
    }
    if (window.onViewerResult) window.onViewerResult(command, true, null, id);   // ack ok
  } catch (e) {
    console.error("viewer command failed:", command, args, e);
    setViewerStatus("viewer error on " + command + " (see console)");
    if (window.onViewerResult) window.onViewerResult(command, false, String((e && e.message) || e), id);
  }
}

window.handleViewerCommand = handleViewerCommand;
window.addEventListener("DOMContentLoaded", initViewer);
