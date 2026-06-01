# Viewer command protocol

The agent service is **decoupled from any viewer**. As the agent reasons, it
emits viewer commands over its API; each client renders them on its own viewer
(the bundled web page uses Mol\*; a Unity/MR app or another 3D viewer implements
the same handlers). This file is the contract.

## Transport

Over the WebSocket `/chat`, interleaved with `token`/`audio` events:

```json
{ "type": "viewer", "command": "<name>", "args": { ... } }
```

The one-shot `POST /agent/once` returns the same commands as an ordered list:

```json
{ "text": "...", "viewer_commands": [ { "command": "...", "args": { ... } }, ... ] }
```

Commands are **fire-and-forget** and arrive in causal order (e.g. `load_structure`
before `focus`). A client should apply them in order and may ignore commands it
does not support.

## Commands

| command | args | meaning |
|---|---|---|
| `load_structure` | `{ "pdb_id": "1UBQ", "assembly"?: "1"\|"first" }` | Load a structure; `assembly` loads the biological assembly instead of the deposited model. |
| `set_representation` | `{ "type": "cartoon\|surface\|ball-and-stick\|spacefill", "selection"?: <sel>, "color"?: "<name>" }` | Set how the structure (or a selection) is drawn. |
| `set_color` | `{ "scheme"?: "chain-id\|hydrophobicity\|secondary-structure\|b-factor", "color"?: "<name>", "selection"?: <sel> }` | Recolor the structure or a selection. |
| `focus` | `{ "selection"?: <sel> }` | Frame the whole structure, or zoom to a selection. |
| `highlight` | `{ "selection": <sel>, "color"?: "<name>" }` | Call out residues/ligand/chain being discussed. |
| `emphasize` | `{ "selection": <sel>, "color"?: "<name>" }` or `{ "clear": true }` | Make a selection GLOW (emissive overlay) WITHOUT moving the camera; a new `emphasize` moves the glow there. On `/chat` these are generated from inline `[emph:…]` narration markup and ride the matching audio clip so the glow tracks the spoken words (see below). |
| `set_camera` | `{ "target": [x,y,z], "position": [x,y,z], "up"?: [x,y,z] }` | Set an exact camera viewpoint (MVS `camera`). Supersedes `focus`. |
| `rotate` | `{ "axis": "x\|y\|z", "degrees": <n> }` | Rotate the structure about its centroid (MVS `transform`); accumulates. |
| `spin` | `{ "mode": "spin\|rock\|off", "speed"?: <n> }` | Runtime camera animation (Mol\* `canvas3d` trackball). Not MVS. |
| `set_background` | `{ "color": "<name>\|#hex" }` | Canvas background (MVS `canvas.background_color`). |
| `clip` | `{ "axis": "x\|y\|z", "offset"?: <n>, "invert"?: <bool> }` or `{ "off": true }` | Slice with a clipping plane to reveal the interior (MVS representation `clip`). |
| `measure_distance` | `{ "a": <sel>, "b": <sel> }` | Draw a distance measurement between two selections (MVS `primitives().distance`; positions = selection centroids). |
| `measure_angle` | `{ "a": <sel>, "b": <sel>, "c": <sel> }` | Draw the angle a–b–c (MVS `primitives().angle`). |
| `label` | `{ "selection": <sel>, "text": "..." }` | Place a text label on a selection (MVS `component().label`). |
| `animate` | `{ "keyframes": [ <keyframe>, ... ] }` | Play a cinematic tour: a multi-snapshot MVS story where the camera (and interpolatable properties) glide between keyframes (MVS `MVSData.createMultistate`). |
| `export_geometry` | `{ "format"?: "glb"\|"stl"\|"obj"\|"usdz" }` | Download the **current view** as a model file (default `glb`). **Imperative** (not MVS): uses molstar's `GeometryControls.exportGeometry()` and triggers a browser download of the returned blob. Requires a build that exposes `molstar.GeometryControls` (the vendored molstar-proto build does). |
| `show_symmetry` | `{ "show"?: true\|false }` | Show/hide the assembly **symmetry axes + cage** (rotation axes of a symmetric complex — e.g. an icosahedral capsid's 5/3/2-fold axes). Loads the biological assembly; **imperative** (not MVS): applies the `preset-structure-representation-assembly-symmetry` preset and is re-applied after each rebuild. Only works for deposited PDB entries with RCSB symmetry data (viruses/capsids/oligomers). |
| `reset` | `{}` | Clear everything and return to the default view. |

### Animation keyframe (`<keyframe>`)

Each keyframe is a **partial override** of the current scene; the structure stays
put while the camera/colors move. Mol\* interpolates between consecutive
snapshots over `transition_ms`, holding each for `duration_ms`.

```json
{ "focus": <sel>,                       // frame this selection (or whole structure)
  "camera": { "target": [x,y,z], "position": [x,y,z], "up"?: [x,y,z] },
  "color": { "scheme": "b-factor" } | { "color": "red" },
  "representation": { "type": "surface" },
  "background": "<name>|#hex",
  "rotate": { "axis": "x|y|z", "degrees": 180 },
  "duration_ms": 1500,                   // hold time at this keyframe (default 1500)
  "transition_ms": 1000 }                // glide-in time (default 1000)
```

Grounded in the MolViewSpec animation model:
https://molstar.org/mol-view-stories/docs/molviewspec/animations.html

Notes: `set_camera`/`focus` are mutually exclusive (last wins). `rotate` accumulates
across calls. `spin` is a viewer runtime setting (re-applied after each scene load),
so clients without it can ignore it. All of these map to MVS builder nodes except
`spin` (Mol\* canvas3d).

### Inline emphasis markup (`/chat` narration)

On the streaming `/chat` transport the agent points at things **while it talks**
by wrapping a phrase in `[emph:SELECTOR] … [/emph]` inside its spoken reply. The
server strips the tags from both the displayed text and the TTS audio, and turns
each opening tag into an `emphasize` command **attached to the audio clip that
carries the wrapped phrase** (the `emph` field on the `audio` event). The client
applies it when that clip starts playing, so the glow lands on the words as they
are spoken. The glow persists until the next emphasis or a `load_structure`/
`reset`. `SELECTOR` is a keyword (`ligand`) or a compact `key=value`:
`chain=A`, `ligand=HEM`, `resi=49`, `resi=40-76`, `atom=CA`. (Not emitted on
`/sonic`, where the model speaks its own text and would read the brackets aloud.)

### Selection spec (`<sel>`)

Either an **MVS static keyword** — `all`, `polymer`, `protein`, `nucleic`,
`branched`, `ligand`, `ion`, `water`, `coarse` — or a small object the client
maps to its own loci query:

```json
"ligand"                        // a keyword (whole class)
{ "chain": "A" }
{ "resi_range": [40, 76] }
{ "ligand": "HEM" }
{ "auth_seq_id": 64 }
{ "atom": "CA" }
```

**Representation `type`** (per MVS): `cartoon`, `backbone`, `ball-and-stick`,
`line`, `spacefill`, `carbohydrate`, `surface`, `putty`.

**Color `scheme`** (mapped to Mol\* themes): `chain`, `element`, `hydrophobicity`,
`secondary-structure`, `b-factor`, `residue` — or a named/hex `color`.

Grounded in the MolViewSpec tree schema: https://molstar.org/mol-view-spec-docs/tree-schema/

## Implementing a new client (e.g. Unity)

1. Open the WebSocket, send `{ "type": "user_text", "text": "..." }`.
2. On `{ "type": "viewer", ... }`, dispatch on `command` to your renderer.
3. Map the selection spec to your engine's residue/chain selection.
4. (Optional) render `token` text and play `audio` (base64, `mime`-typed) clips.

The web reference implementation is `web/viewer.js` (`handleViewerCommand`).
