"""Strands Agent brain for the structural-biology voice agent.

This is the transport-agnostic core: a Strands `Agent` on Bedrock/Claude that
(1) reuses the proven, key-free `bio_tools` lookups as `@tool` functions, and
(2) adds **viewer-control tools that EMIT structured commands** to whatever
client is connected — the "viewer command protocol" (see web/VIEWER_PROTOCOL.md).

The agent decides to load / orient / style a structure and narrate it like a
professor; the client (web Mol*, Unity/MR, …) renders the emitted commands on
its own viewer. Decoupling lives here: the agent never talks to a specific
viewer, only emits commands.

Usage (one Agent per connection, for multi-turn memory):
    agent = build_agent(emit_viewer, callback_handler, profile=..., region=...)
    agent("Summarize PDB 1UBQ and show it")   # blocking; events arrive via the
                                              # callback_handler / emit_viewer
"""

from __future__ import annotations

import os
from typing import Callable

import boto3
from strands import Agent, tool
from strands.models import BedrockModel

import bio_tools
from system_prompt import SYSTEM_PROMPT

DEFAULT_MODEL = os.environ.get("BEDROCK_MODEL_ID", "us.anthropic.claude-sonnet-4-6")


# --- data tools: thin @tool wrappers over the existing key-free HTTP lookups ---
# Bodies are reused as-is from bio_tools (stdlib HTTP, 15s timeout, no keys).
@tool
def search_pdb(query: str, limit: int = 5) -> str:
    """Full-text search the RCSB Protein Data Bank; returns matching PDB IDs."""
    return bio_tools.search_pdb(query, limit)


@tool
def get_structure_summary(pdb_id: str) -> str:
    """Title, experimental method, resolution, and ligands for one PDB entry (4-char id like 1UBQ)."""
    return bio_tools.get_structure_summary(pdb_id)


@tool
def get_alphafold(uniprot_id: str) -> str:
    """AlphaFold predicted-structure record for a UniProt accession (e.g. P0DTC2)."""
    return bio_tools.get_alphafold(uniprot_id)


@tool
def search_chembl(query: str, limit: int = 5) -> str:
    """Search ChEMBL for compounds/drugs by name; returns ChEMBL IDs and properties."""
    return bio_tools.search_chembl(query, limit)


@tool
def search_pubmed(query: str, limit: int = 5) -> str:
    """Search PubMed for recent literature; returns titles, journals, PMIDs."""
    return bio_tools.search_pubmed(query, limit)


DATA_TOOLS = [search_pdb, get_structure_summary, get_alphafold, search_chembl, search_pubmed]

# --- viewer argument validation (returns a corrective message to the agent on
# bad input, so the agent self-corrects and a malformed command never reaches
# the client). ---
# MVS-grounded vocabularies (https://molstar.org/mol-view-spec-docs/tree-schema/)
_AXES = {"x", "y", "z"}
_REP_TYPES = {"cartoon", "backbone", "ball-and-stick", "ball_and_stick", "line",
              "spacefill", "carbohydrate", "surface", "putty"}
_SPIN_MODES = {"spin", "rock", "off"}
_SEL_KEYS = {"chain", "resi_range", "ligand", "auth_seq_id", "atom"}
# MVS static selector keywords (a selection may also be one of these strings).
_SEL_KEYWORDS = {"all", "polymer", "protein", "nucleic", "branched", "ligand", "ion", "water", "coarse"}


def _bad_selection(sel) -> str | None:
    """Return an error string if a selection spec is malformed, else None.
    A selection is either an MVS keyword string (e.g. "ligand") or an object."""
    if sel is None:
        return None
    if isinstance(sel, str):
        return (None if sel in _SEL_KEYWORDS else
                f"unknown selection keyword '{sel}'; use one of {sorted(_SEL_KEYWORDS)} "
                'or an object like {"chain":"A"}')
    if not isinstance(sel, dict) or not sel:
        return ('selection must be a keyword (e.g. "ligand") or an object like '
                '{"chain":"A"} / {"resi_range":[40,76]}')
    extra = set(sel) - _SEL_KEYS
    if extra:
        return f"unknown selection key(s) {sorted(extra)}; use {sorted(_SEL_KEYS)}"
    rr = sel.get("resi_range")
    if rr is not None and not (isinstance(rr, (list, tuple)) and len(rr) == 2):
        return "resi_range must be [start, end]"
    return None


def _bad_vec3(v, name: str) -> str | None:
    if not (isinstance(v, (list, tuple)) and len(v) == 3):
        return f"{name} must be [x, y, z]"
    return None


def _viewer_tools(emit: Callable[[str, dict], None]) -> list:
    """Build viewer-control tools bound to one connection's emit(command, args).

    Each tool pushes a viewer command to the connected client and returns a
    short ack to the agent (fire-and-forget; the agent narrates assuming the
    client rendered it). `selection` is a small spec the client maps to a viewer
    query, e.g. {"chain": "A"}, {"resi_range": [40, 76]}, {"ligand": "HEM"}.
    """

    @tool
    def viewer_load_structure(pdb_id: str, assembly: str | None = None) -> str:
        """Load a structure into the molecular viewer by PDB id (e.g. 1UBQ). Call this BEFORE describing a specific structure. By default loads the deposited model (asymmetric unit); pass assembly (e.g. "1", or "first") to load the biological assembly instead."""
        pdb_id = pdb_id.strip().upper()
        if not (4 <= len(pdb_id) <= 8 and pdb_id.isalnum()):
            return f"'{pdb_id}' is not a valid PDB id (4 alphanumeric chars, e.g. 1UBQ)."
        return emit("load_structure", {"pdb_id": pdb_id, "assembly": assembly})

    @tool
    def viewer_set_camera(target: list, position: list, up: list | None = None) -> str:
        """Set the exact camera. target = [x,y,z] point the camera looks at; position = [x,y,z] camera location; up = [x,y,z] screen-up (default [0,1,0]). Use viewer_focus for simple framing; use this for a specific viewpoint."""
        err = _bad_vec3(target, "target") or _bad_vec3(position, "position") or (up and _bad_vec3(up, "up"))
        if err:
            return f"Bad camera: {err}"
        return emit("set_camera", {"target": target, "position": position, "up": up or [0, 1, 0]})

    @tool
    def viewer_rotate(axis: str, degrees: float) -> str:
        """Rotate the whole structure about its center. axis is "x", "y", or "z"; degrees is the rotation angle (e.g. 90)."""
        if axis.lower() not in _AXES:
            return f"axis must be x, y, or z (got '{axis}')."
        return emit("rotate", {"axis": axis.lower(), "degrees": degrees})

    @tool
    def viewer_spin(mode: str, speed: float | None = None) -> str:
        """Continuously animate the view. mode is "spin" (rotate), "rock" (oscillate), or "off". speed is optional (rotations/sec for spin, oscillations/sec for rock)."""
        if mode.lower() not in _SPIN_MODES:
            return f"mode must be spin, rock, or off (got '{mode}')."
        args: dict = {"mode": mode.lower()}
        if speed is not None:
            args["speed"] = speed
        return emit("spin", args)

    @tool
    def viewer_set_background(color: str) -> str:
        """Set the viewer background color. color is a name (e.g. "black", "white") or hex (e.g. "#101820")."""
        return emit("set_background", {"color": color})

    @tool
    def viewer_clip(axis: str | None = None, offset: float = 0.0, invert: bool = False,
                    off: bool = False) -> str:
        """Slice the structure with a clipping plane to reveal the interior. axis is "x", "y", or "z" (plane normal); offset shifts the plane along that axis (angstroms from center); invert flips which side is cut. Pass off=true to remove clipping."""
        if off or not axis:
            return emit("clip", {"off": True})
        if axis.lower() not in _AXES:
            return f"clip axis must be x, y, or z (got '{axis}')."
        return emit("clip", {"axis": axis.lower(), "offset": offset, "invert": invert})

    @tool
    def viewer_set_representation(type: str, selection: dict | None = None,
                                  color: str | None = None) -> str:
        """Set how the structure (or a selection) is drawn. type is one of: cartoon, backbone, ball-and-stick, line, spacefill, carbohydrate, surface, putty. selection narrows to part of the structure — either a keyword ("ligand", "protein", "nucleic", "water", "ion", "polymer") or an object like {"chain":"A"} / {"resi_range":[40,76]} / {"ligand":"HEM"}; optional color is a color name/hex."""
        if type.lower() not in _REP_TYPES:
            return f"representation type must be one of {sorted(_REP_TYPES)} (got '{type}')."
        if (err := _bad_selection(selection)):
            return f"Bad selection: {err}"
        args: dict = {"type": type}
        if selection:
            args["selection"] = selection
        if color:
            args["color"] = color
        return emit("set_representation", args)

    @tool
    def viewer_set_color(scheme: str | None = None, color: str | None = None,
                         selection: dict | None = None) -> str:
        """Color the structure or a selection. Provide a named color/hex, or a scheme: chain, element, hydrophobicity, secondary-structure, b-factor, residue. selection can be a keyword ("ligand", "protein", "water", ...) or an object like {"chain":"A"}."""
        if not scheme and not color:
            return "provide a color or a scheme."
        if (err := _bad_selection(selection)):
            return f"Bad selection: {err}"
        args: dict = {}
        if scheme:
            args["scheme"] = scheme
        if color:
            args["color"] = color
        if selection:
            args["selection"] = selection
        return emit("set_color", args)

    @tool
    def viewer_focus(selection: dict | None = None) -> str:
        """Move the camera to frame the whole structure, or zoom to a selection (a ligand, chain, or residue range)."""
        if (err := _bad_selection(selection)):
            return f"Bad selection: {err}"
        return emit("focus", {"selection": selection} if selection else {})

    @tool
    def viewer_highlight(selection: dict, color: str | None = None) -> str:
        """Highlight a selection (residues, ligand, chain) so the user can see what you are talking about."""
        if (err := _bad_selection(selection)):
            return f"Bad selection: {err}"
        args: dict = {"selection": selection}
        if color:
            args["color"] = color
        return emit("highlight", args)

    @tool
    def viewer_emphasize(selection: dict, color: str | None = None) -> str:
        """Make a part GLOW to point at what you're talking about RIGHT NOW, WITHOUT moving the camera (unlike viewer_highlight/viewer_focus, which reframe). Use it like a finger: as you name a feature, emphasize it; emphasizing something new moves the glow there. selection is a keyword ("ligand") or object like {"chain":"A"} / {"ligand":"HEM"} / {"resi_range":[40,76]}."""
        if (err := _bad_selection(selection)):
            return f"Bad selection: {err}"
        args: dict = {"selection": selection}
        if color:
            args["color"] = color
        return emit("emphasize", args)

    @tool
    def viewer_reset() -> str:
        """Clear highlights and return to the default view of the structure."""
        return emit("reset", {})

    @tool
    def viewer_measure_distance(a: dict, b: dict) -> str:
        """Draw a distance measurement between two points. a and b are selections — e.g. {"auth_seq_id": 50} or {"chain":"A","auth_seq_id":50,"atom":"CA"}; the distance label is drawn between their centers."""
        for sel in (a, b):
            if (err := _bad_selection(sel)):
                return f"Bad selection: {err}"
        return emit("measure_distance", {"a": a, "b": b})

    @tool
    def viewer_measure_angle(a: dict, b: dict, c: dict) -> str:
        """Draw the angle at point b formed by a–b–c. a, b, c are selections (residues/atoms)."""
        for sel in (a, b, c):
            if (err := _bad_selection(sel)):
                return f"Bad selection: {err}"
        return emit("measure_angle", {"a": a, "b": b, "c": c})

    @tool
    def viewer_label(text: str, selection: dict) -> str:
        """Place a text label on a selection (residue, ligand, or chain) to point it out by name."""
        if (err := _bad_selection(selection)):
            return f"Bad selection: {err}"
        return emit("label", {"text": text, "selection": selection})

    @tool
    def viewer_show_symmetry(show: bool = True) -> str:
        """Show (or hide, with show=false) the assembly's SYMMETRY AXES and cage — the rotation axes of a symmetric complex (e.g. the 5-, 3-, and 2-fold axes of an icosahedral virus capsid, or the 7-fold axis of a ring like GroEL). This loads the biological assembly automatically. It ONLY works for deposited PDB structures that have RCSB symmetry data (viruses, capsids, oligomers); it will silently do nothing for a single chain or an AlphaFold model. Use it when the user asks about symmetry, capsid architecture, or "show the symmetry axes"."""
        return emit("show_symmetry", {"show": bool(show)})

    @tool
    def viewer_export(format: str = "glb") -> str:
        """Export the CURRENT 3D view as a downloadable model file the user can save or open in other 3D software. format is one of "glb" (glTF binary, default — best for most uses), "stl" (3D printing), "obj", or "usdz" (Apple AR). Whatever is on screen right now is what gets exported, so set up the view first. Use when the user asks to download, save, export, or 3D-print the structure/model."""
        fmt = (format or "glb").lower()
        if fmt not in ("glb", "stl", "obj", "usdz"):
            return f"format must be glb, stl, obj, or usdz (got '{format}')."
        return emit("export_geometry", {"format": fmt})

    @tool
    def viewer_animate(keyframes: list) -> str:
        """Play a cinematic MVS tour: the camera (and colors) glide smoothly between keyframes. Use this for "take me on a tour", "orbit around it", or "fly to the active site, then pull back". keyframes is an ORDERED list; each keyframe is an object with any of: focus (a selection to frame — a keyword like "all"/"ligand" or an object like {"ligand":"HEM"} / {"chain":"A"}), camera ({"target":[x,y,z],"position":[x,y,z]}), color ({"scheme":"b-factor"} or {"color":"red"}), representation ({"type":"surface"}), background (a color), rotate ({"axis":"y","degrees":180}), duration_ms (how long to hold this keyframe; default 1500), transition_ms (how long to glide INTO it; default 1000). Load a structure first. Example: [{"focus":"all","duration_ms":800},{"focus":{"ligand":"HEM"},"transition_ms":1500},{"rotate":{"axis":"y","degrees":180},"transition_ms":2500}]."""
        if not isinstance(keyframes, list) or not keyframes:
            return "viewer_animate needs a non-empty list of keyframes."
        for kf in keyframes:
            if not isinstance(kf, dict):
                return "each keyframe must be an object (with focus/camera/color/rotate/etc.)."
            if kf.get("focus") and (err := _bad_selection(kf["focus"])):
                return f"Bad focus selection in a keyframe: {err}"
        return emit("animate", {"keyframes": keyframes})

    return [viewer_load_structure, viewer_set_representation, viewer_set_color,
            viewer_focus, viewer_highlight, viewer_emphasize, viewer_reset,
            viewer_set_camera, viewer_rotate, viewer_spin, viewer_set_background,
            viewer_clip, viewer_measure_distance, viewer_measure_angle, viewer_label,
            viewer_show_symmetry, viewer_export, viewer_animate]


def _app_tools(emit: Callable[[str, dict], str]) -> list:
    """Build embodied-agent / app-control tools bound to one connection's
    emit(action, args). These let the agent ACT inside a host app — typically a
    Unity/MR scene where the agent has an avatar — by emitting app actions the
    client maps onto its own avatar and scene. Decoupling is identical to the
    viewer protocol: the agent never knows the specific app; it emits generic
    actions and the client renders them (see web/APP_PROTOCOL.md).

    Validation is intentionally PERMISSIVE: target/gesture/event names are free
    strings the host app maps to its own anchors and animations — only the app
    knows what exists, so we never reject an unknown name here (the app ignores
    what it can't map). `app_event` is the escape hatch for anything app-specific.
    """

    @tool
    def avatar_goto(target: str | None = None, position: list | None = None,
                    speed: float | None = None) -> str:
        """Move your avatar to a place. Give EITHER target (a named spot the app knows, e.g. "the user", "display", "whiteboard") OR position ([x, y, z] world coordinates). Optional speed in meters/sec. Use when the user asks you to come over, move somewhere, or stand by something."""
        if not target and position is None:
            return "avatar_goto needs a named target or a position [x, y, z]."
        if position is not None and (err := _bad_vec3(position, "position")):
            return f"Bad position: {err}"
        args: dict = {}
        if target:
            args["target"] = target
        if position is not None:
            args["position"] = position
        if speed is not None:
            args["speed"] = speed
        return emit("avatar_goto", args)

    @tool
    def avatar_look_at(target: str | None = None, position: list | None = None) -> str:
        """Turn your avatar's gaze toward something — make eye contact or direct attention. Give EITHER target (e.g. "the user", "display") OR position ([x, y, z]). Use before you point at or explain something."""
        if not target and position is None:
            return "avatar_look_at needs a named target or a position [x, y, z]."
        if position is not None and (err := _bad_vec3(position, "position")):
            return f"Bad position: {err}"
        args: dict = {}
        if target:
            args["target"] = target
        if position is not None:
            args["position"] = position
        return emit("avatar_look_at", args)

    @tool
    def avatar_gesture(name: str, target: str | None = None) -> str:
        """Play a gesture/emote on your avatar to add life to the conversation. name is the gesture, e.g. "wave", "nod", "shrug", "think", "beckon", "celebrate" (the app maps it to an animation). Optional target if the gesture is directed at something. Use sparingly."""
        if not name or not name.strip():
            return "avatar_gesture needs a gesture name (e.g. 'wave')."
        args: dict = {"name": name.strip()}
        if target:
            args["target"] = target
        return emit("avatar_gesture", args)

    @tool
    def avatar_point_at(target: str | None = None, position: list | None = None) -> str:
        """Point your avatar's hand at something so the user can see what "this" refers to. Give EITHER target (a named thing) OR position ([x, y, z]). Pair this with deictic speech ("look at this part here")."""
        if not target and position is None:
            return "avatar_point_at needs a named target or a position [x, y, z]."
        if position is not None and (err := _bad_vec3(position, "position")):
            return f"Bad position: {err}"
        args: dict = {}
        if target:
            args["target"] = target
        if position is not None:
            args["position"] = position
        return emit("avatar_point_at", args)

    @tool
    def app_event(name: str, params: dict | None = None) -> str:
        """Trigger a named action inside the host app that the other tools don't cover — the app decides what each name does (e.g. "open_panel", "next_slide", "spawn_model", "play_sound"). name is the event; params is an optional object of arguments. Only use names the user or app has told you about; if you're unsure what actions exist, ask rather than guessing."""
        if not name or not name.strip():
            return "app_event needs an event name."
        return emit("app_event", {"name": name.strip(), "params": params or {}})

    return [avatar_goto, avatar_look_at, avatar_gesture, avatar_point_at, app_event]


def build_agent(emit_viewer: Callable[[str, dict], None], callback_handler=None, *,
                emit_app: Callable[[str, dict], str] | None = None,
                profile: str | None = None, region: str = "us-west-2",
                model_id: str = DEFAULT_MODEL, messages: list | None = None,
                extra_tools: list | None = None, system_suffix: str | None = None) -> Agent:
    """Construct an agent: data tools + viewer tools bound to emit_viewer.

    `emit_app(action, args)`, when provided, adds embodied-agent / app-control
    tools (avatar movement, gaze, gesture, pointing, and a generic app_event) so
    the agent can ACT inside a host app (e.g. a Unity/MR scene) — see _app_tools
    and web/APP_PROTOCOL.md. Omit it for clients that only render the viewer.

    `extra_tools` adds tools from connected MCP servers (e.g. blender-mcp) so the
    agent can drive other software directly. Opened/managed by the caller.

    `callback_handler(**kwargs)` is invoked by Strands for each streamed event
    (text chunk under "data", tool use under "current_tool_use"); pass one that
    forwards to your transport. `emit_viewer(command, args)` is called by the
    viewer tools as the agent decides to drive the viewer.

    Pass `messages` to seed prior conversation history. Use a FRESH agent per
    turn (Strands' Agent isn't reentrant — a barge-in leaves the interrupted
    turn's call still running on its own instance), committing the history of
    completed turns forward.
    """
    session = boto3.Session(profile_name=profile, region_name=region)
    # Prompt caching: the system prompt + tool specs are identical every turn, so
    # caching them cuts time-to-first-token (and cost). Cache hits persist across
    # the per-turn fresh agents within Bedrock's cache TTL.
    model = BedrockModel(boto_session=session, model_id=model_id, streaming=True,
                         cache_prompt="default", cache_tools="default")
    tools = DATA_TOOLS + _viewer_tools(emit_viewer) + (extra_tools or [])
    if emit_app is not None:
        tools += _app_tools(emit_app)
    # `system_suffix` lets a transport append channel-specific guidance (e.g. the
    # /chat inline-emphasis markup) WITHOUT leaking it to others (Nova S2S on
    # /sonic would read the bracket markup aloud).
    sys_prompt = SYSTEM_PROMPT + ("\n\n" + system_suffix if system_suffix else "")
    return Agent(model=model, tools=tools, system_prompt=sys_prompt,
                 callback_handler=callback_handler, messages=messages or [])
