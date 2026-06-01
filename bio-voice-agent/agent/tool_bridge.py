"""Provider-agnostic tool bridge for the voice agent.

This is the single source of truth that lets a *speech* model (Amazon Nova 2
Sonic, via agent/sonic.py) drive the same surfaces the Strands/Claude brain
already drives over WebSocket:

  - the Mol* viewer  (the VIEWER PROTOCOL — see web/VIEWER_PROTOCOL.md)
  - Blender, via blender-mcp (optional)

It exposes two things:

  - tool *specs* in Amazon Bedrock `toolSpec` shape (name/description/inputSchema)
    so Nova Sonic's `toolConfiguration` can advertise them, and
  - a `ToolBridge.dispatch(name, input)` that EXECUTES a known tool (emitting a
    viewer command or calling a blender-mcp tool) or, for anything unknown or
    unsafe, **logs the request and returns a "not executed" result** instead of
    guessing. Nothing here is Nova-specific; a different voice/LLM backend can
    reuse the same specs + dispatcher.

The viewer vocabulary intentionally mirrors agent_core._viewer_tools so the two
brains stay in sync. Viewer emits here are **fire-and-forget** (no blocking ACK
round-trip): the realtime speech path must not stall up to 8 s waiting on the
client, so dispatch returns immediately with "sent to the viewer".
"""

from __future__ import annotations

import json
import logging
from typing import Any, Callable

log = logging.getLogger("tool_bridge")

# Keep these aligned with agent_core.py and web/viewer.js.
SEL_KEYWORDS = ["all", "polymer", "protein", "nucleic", "branched",
                "ligand", "ion", "water", "coarse"]
REP_TYPES = ["cartoon", "backbone", "ball-and-stick", "line",
             "spacefill", "carbohydrate", "surface", "putty"]
COLOR_SCHEMES = ["chain", "element", "hydrophobicity",
                 "secondary-structure", "b-factor", "residue"]

# A selection is modeled as a flat object (simpler for a speech model than a
# string|object union). dispatch() normalizes it to the VIEWER PROTOCOL's
# selection spec (a keyword string, or {chain|ligand|atom|auth_seq_id|resi_range}).
_SELECTION_SCHEMA = {
    "type": "object",
    "description": ("What part of the structure to act on. Use 'keyword' for a "
                    "whole class, or chain/residue/ligand/atom for a specific part. "
                    "Omit entirely to mean the whole structure."),
    "properties": {
        "keyword": {"type": "string", "enum": SEL_KEYWORDS,
                    "description": "A whole class of atoms."},
        "chain": {"type": "string", "description": "Chain id, e.g. 'A'."},
        "ligand": {"type": "string", "description": "Ligand 3-letter code, e.g. 'HEM'."},
        "residue": {"type": "integer", "description": "A single residue number."},
        "resi_start": {"type": "integer", "description": "First residue of a range."},
        "resi_end": {"type": "integer", "description": "Last residue of a range."},
        "atom": {"type": "string", "description": "Atom name, e.g. 'CA'."},
    },
}


def _norm_selection(sel: dict | None) -> Any:
    """Flat tool-call selection object -> VIEWER PROTOCOL selection spec."""
    if not sel:
        return None
    if isinstance(sel, str):
        return sel if sel in SEL_KEYWORDS else None
    if sel.get("keyword") and len(sel) == 1:
        return sel["keyword"]
    out: dict = {}
    if sel.get("chain"):
        out["chain"] = sel["chain"]
    if sel.get("ligand"):
        out["ligand"] = sel["ligand"]
    if sel.get("atom"):
        out["atom"] = sel["atom"]
    if sel.get("residue") is not None:
        out["auth_seq_id"] = sel["residue"]
    if sel.get("resi_start") is not None and sel.get("resi_end") is not None:
        out["resi_range"] = [sel["resi_start"], sel["resi_end"]]
    if not out and sel.get("keyword"):
        return sel["keyword"]
    return out or None


def _spec(name: str, description: str, properties: dict, required: list[str] | None = None) -> dict:
    """Build one Bedrock toolSpec. inputSchema.json must be a JSON *string*."""
    schema = {"type": "object", "properties": properties, "required": required or []}
    return {"toolSpec": {"name": name, "description": description,
                         "inputSchema": {"json": json.dumps(schema)}}}


def viewer_tool_specs() -> list[dict]:
    """The Mol* viewer vocabulary as Bedrock toolSpecs (mirrors VIEWER PROTOCOL)."""
    sel = _SELECTION_SCHEMA
    return [
        _spec("load_structure",
              "Load a protein/structure into the molecular viewer by its PDB id. Do this first.",
              {"pdb_id": {"type": "string", "description": "4-character PDB id, e.g. '1UBQ'."},
               "assembly": {"type": "string",
                            "description": "Optional: 'first' to load the biological assembly instead of the deposited model."}},
              ["pdb_id"]),
        _spec("set_representation",
              "Set how the structure (or a selection) is drawn.",
              {"type": {"type": "string", "enum": REP_TYPES},
               "selection": sel,
               "color": {"type": "string", "description": "Optional named color, e.g. 'orange'."}},
              ["type"]),
        _spec("set_color",
              "Recolor the structure or a selection, by a scheme or a named color.",
              {"scheme": {"type": "string", "enum": COLOR_SCHEMES},
               "color": {"type": "string", "description": "A named or #hex color."},
               "selection": sel}),
        _spec("focus", "Frame the whole structure, or zoom the camera to a selection.",
              {"selection": sel}),
        _spec("highlight", "Call out residues/ligand/chain being discussed (shown as ball-and-stick).",
              {"selection": sel, "color": {"type": "string"}}, ["selection"]),
        _spec("emphasize",
              "Make a part GLOW to point at what you're naming right now, WITHOUT moving the camera. "
              "Use like a finger: emphasizing something new moves the glow there.",
              {"selection": sel, "color": {"type": "string"}}, ["selection"]),
        _spec("rotate", "Rotate the structure about an axis by a number of degrees.",
              {"axis": {"type": "string", "enum": ["x", "y", "z"]},
               "degrees": {"type": "number"}}, ["axis", "degrees"]),
        _spec("spin", "Continuous cinematic motion: spin, rock, or off.",
              {"mode": {"type": "string", "enum": ["spin", "rock", "off"]},
               "speed": {"type": "number"}}, ["mode"]),
        _spec("set_background", "Set the viewer background color.",
              {"color": {"type": "string", "description": "Named color or #hex."}}, ["color"]),
        _spec("clip", "Slice the structure with a clipping plane to reveal the interior; or turn clipping off.",
              {"axis": {"type": "string", "enum": ["x", "y", "z"]},
               "offset": {"type": "number"},
               "invert": {"type": "boolean"},
               "off": {"type": "boolean", "description": "true to clear the clip."}}),
        _spec("measure_distance", "Draw a distance measurement between two selections.",
              {"a": sel, "b": sel}, ["a", "b"]),
        _spec("measure_angle", "Draw the angle a-b-c between three selections.",
              {"a": sel, "b": sel, "c": sel}, ["a", "b", "c"]),
        _spec("label", "Place a text label on a selection.",
              {"text": {"type": "string"}, "selection": sel}, ["text", "selection"]),
        _spec("export_geometry",
              "Export the current 3D view as a downloadable model file (glb=glTF binary default, stl, obj, usdz). "
              "Whatever is on screen is exported. Use for download / save / 3D-print / export.",
              {"format": {"type": "string", "enum": ["glb", "stl", "obj", "usdz"]}}),
        _spec("show_symmetry",
              "Show (or hide with show=false) the assembly's symmetry axes + cage (e.g. an icosahedral "
              "virus capsid's 5/3/2-fold axes, or GroEL's 7-fold). Loads the biological assembly; only "
              "works for deposited PDB entries with RCSB symmetry data (viruses/capsids/oligomers).",
              {"show": {"type": "boolean"}}),
        _spec("animate",
              "Play a cinematic tour: the camera (and colors) glide smoothly between keyframes. "
              "Use for 'take me on a tour', 'orbit around it', 'fly to the active site then pull back'.",
              {"keyframes": {"type": "array", "description": "Ordered keyframes to glide between.",
                             "items": {"type": "object", "properties": {
                                 "focus": sel,
                                 "color": {"type": "object", "properties": {
                                     "scheme": {"type": "string", "enum": COLOR_SCHEMES},
                                     "color": {"type": "string"}}},
                                 "representation": {"type": "object", "properties": {
                                     "type": {"type": "string", "enum": REP_TYPES}}},
                                 "background": {"type": "string"},
                                 "rotate": {"type": "object", "properties": {
                                     "axis": {"type": "string", "enum": ["x", "y", "z"]},
                                     "degrees": {"type": "number"}}},
                                 "duration_ms": {"type": "integer", "description": "hold time (default 1500)"},
                                 "transition_ms": {"type": "integer", "description": "glide-in time (default 1000)"}}}}},
              ["keyframes"]),
        _spec("focus_camera_reset", "Reset the viewer: clear everything and return to the default view.", {}),
    ]


def app_tool_specs() -> list[dict]:
    """Embodied-agent / app-control vocabulary as Bedrock toolSpecs.

    Lets the speech model ACT inside a host app (e.g. a Unity/MR scene where it
    has an avatar): move, gaze, gesture, point, and a generic app_event escape
    hatch. Mirrors agent_core._app_tools and web/APP_PROTOCOL.md. Names/targets
    are free strings the host app maps to its own anchors and animations."""
    target = {"type": "string",
              "description": "A named place/thing the app knows, e.g. 'the user', 'display', 'whiteboard'."}
    position = {"type": "array", "items": {"type": "number"},
                "description": "Explicit [x, y, z] world position (use INSTEAD of target)."}
    return [
        _spec("avatar_goto",
              "Move your avatar to a place. Use when asked to come over, move, or stand by something.",
              {"target": target, "position": position,
               "speed": {"type": "number", "description": "optional move speed (m/s)"}}),
        _spec("avatar_look_at",
              "Turn your avatar's gaze toward something — make eye contact or direct attention.",
              {"target": target, "position": position}),
        _spec("avatar_gesture",
              "Play a gesture/emote on your avatar (wave, nod, shrug, think, beckon, celebrate, ...). "
              "The app maps the name to an animation.",
              {"name": {"type": "string", "description": "gesture name"}, "target": target},
              ["name"]),
        _spec("avatar_point_at",
              "Point your avatar's hand at something so the user sees what 'this' means. Pair with deictic speech.",
              {"target": target, "position": position}),
        _spec("app_event",
              "Trigger a named in-app action the other tools don't cover; the app decides what each name does. "
              "Use only names you've been told about.",
              {"name": {"type": "string", "description": "the app event name"},
               "params": {"type": "object", "description": "optional arguments for the event"}},
              ["name"]),
    ]


def blender_tool_specs(mcp_tools: list) -> list[dict]:
    """Derive Bedrock toolSpecs from connected blender-mcp Strands tools.

    Best-effort: reads name/description/inputSchema off each MCP tool spec. Names
    are prefixed 'blender_' so dispatch can route them. Returns [] on any issue."""
    specs: list[dict] = []
    for t in mcp_tools or []:
        try:
            ts = getattr(t, "tool_spec", None) or {}
            name = ts.get("name") or getattr(t, "tool_name", None)
            if not name:
                continue
            desc = ts.get("description", f"Blender tool {name}.")
            schema = (ts.get("inputSchema") or {}).get("json")
            if isinstance(schema, dict):
                schema = json.dumps(schema)
            if not schema:
                schema = json.dumps({"type": "object", "properties": {}})
            specs.append({"toolSpec": {"name": f"blender_{name}", "description": desc,
                                       "inputSchema": {"json": schema}}})
        except Exception:  # noqa: BLE001 — a malformed MCP tool just gets skipped
            log.warning("could not derive toolSpec for a blender-mcp tool", exc_info=True)
    return specs


# Viewer tool name -> (viewer command, builder mapping the tool input to args).
_VIEWER_ROUTES: dict[str, Callable[[dict], tuple[str, dict]]] = {
    "load_structure": lambda a: ("load_structure", {"pdb_id": (a.get("pdb_id") or "").upper(),
                                                     "assembly": a.get("assembly")}),
    "set_representation": lambda a: ("set_representation",
                                     {"type": a.get("type"), "selection": _norm_selection(a.get("selection")),
                                      "color": a.get("color")}),
    "set_color": lambda a: ("set_color", {"scheme": a.get("scheme"), "color": a.get("color"),
                                          "selection": _norm_selection(a.get("selection"))}),
    "focus": lambda a: ("focus", {"selection": _norm_selection(a.get("selection"))}),
    "highlight": lambda a: ("highlight", {"selection": _norm_selection(a.get("selection")),
                                          "color": a.get("color")}),
    "emphasize": lambda a: ("emphasize", {"selection": _norm_selection(a.get("selection")),
                                          "color": a.get("color")}),
    "rotate": lambda a: ("rotate", {"axis": (a.get("axis") or "y").lower(), "degrees": a.get("degrees", 0)}),
    "spin": lambda a: ("spin", {"mode": a.get("mode"), "speed": a.get("speed")}),
    "set_background": lambda a: ("set_background", {"color": a.get("color")}),
    "clip": lambda a: ("clip", {"off": True} if a.get("off") else
                       {"axis": (a.get("axis") or "z").lower(), "offset": a.get("offset", 0),
                        "invert": bool(a.get("invert"))}),
    "measure_distance": lambda a: ("measure_distance", {"a": _norm_selection(a.get("a")),
                                                        "b": _norm_selection(a.get("b"))}),
    "measure_angle": lambda a: ("measure_angle", {"a": _norm_selection(a.get("a")),
                                                  "b": _norm_selection(a.get("b")),
                                                  "c": _norm_selection(a.get("c"))}),
    "label": lambda a: ("label", {"text": a.get("text"), "selection": _norm_selection(a.get("selection"))}),
    "show_symmetry": lambda a: ("show_symmetry", {"show": a.get("show", True)}),
    "export_geometry": lambda a: ("export_geometry", {"format": (a.get("format") or "glb").lower()}),
    "animate": lambda a: ("animate", {"keyframes": [
        {**kf, **({"focus": _norm_selection(kf["focus"])} if "focus" in kf else {})}
        for kf in (a.get("keyframes") or [])]}),
    "focus_camera_reset": lambda a: ("reset", {}),
}


# App-action name -> (app action, builder). Drops None-valued args so the client
# only sees what the model actually set (target XOR position, etc.).
def _compact(d: dict) -> dict:
    return {k: v for k, v in d.items() if v is not None}


_APP_ROUTES: dict[str, Callable[[dict], tuple[str, dict]]] = {
    "avatar_goto": lambda a: ("avatar_goto", _compact(
        {"target": a.get("target"), "position": a.get("position"), "speed": a.get("speed")})),
    "avatar_look_at": lambda a: ("avatar_look_at", _compact(
        {"target": a.get("target"), "position": a.get("position")})),
    "avatar_gesture": lambda a: ("avatar_gesture", _compact(
        {"name": a.get("name"), "target": a.get("target")})),
    "avatar_point_at": lambda a: ("avatar_point_at", _compact(
        {"target": a.get("target"), "position": a.get("position")})),
    "app_event": lambda a: ("app_event", {"name": a.get("name"), "params": a.get("params") or {}}),
}


class ToolBridge:
    """Executes a model's tool calls against the viewer / app / Blender, or logs them.

    emit_viewer(command, args): fire-and-forget viewer emit (no ACK wait).
    emit_app(action, args): fire-and-forget app/avatar action emit (no ACK wait).
    blender_dispatch(mcp_name, input) -> str|dict: run a blender-mcp tool, or None.
    on_log(record): optional sink so a client can SEE every requested action.
    """

    def __init__(self, emit_viewer: Callable[[str, dict], None],
                 blender_dispatch: Callable[[str, dict], Any] | None = None,
                 on_log: Callable[[dict], None] | None = None,
                 emit_app: Callable[[str, dict], None] | None = None):
        self._emit = emit_viewer
        self._emit_app = emit_app
        self._blender = blender_dispatch
        self._on_log = on_log

    def _log(self, name: str, tool_input: dict, status: str, detail: str = "") -> None:
        rec = {"tool": name, "input": tool_input, "status": status, "detail": detail}
        log.info("tool-call %s", rec)
        if self._on_log:
            try:
                self._on_log(rec)
            except Exception:  # noqa: BLE001 — logging must never break dispatch
                pass

    def dispatch(self, name: str, tool_input: dict) -> dict:
        """Run a tool call. Returns a JSON-serializable result dict that becomes
        the model's toolResult. Unknown/unsupported calls are logged, not run."""
        tool_input = tool_input or {}

        if name in _VIEWER_ROUTES:
            try:
                command, args = _VIEWER_ROUTES[name](tool_input)
                self._emit(command, args)
                self._log(name, tool_input, "sent", f"viewer:{command}")
                return {"status": "ok",
                        "message": f"Sent '{command}' to the viewer. It updates asynchronously; "
                                   "describe it as in progress, don't claim it's certainly rendered."}
            except Exception as exc:  # noqa: BLE001
                self._log(name, tool_input, "error", repr(exc))
                return {"status": "error", "message": f"Could not apply {name}: {exc}"}

        if name in _APP_ROUTES:
            if not self._emit_app:
                self._log(name, tool_input, "unsupported", "no app channel")
                return {"status": "unsupported",
                        "message": "No app is connected to act in right now; the action was logged but not run."}
            try:
                action, args = _APP_ROUTES[name](tool_input)
                self._emit_app(action, args)
                self._log(name, tool_input, "sent", f"app:{action}")
                return {"status": "ok",
                        "message": f"Sent '{action}' to the app. It happens asynchronously; "
                                   "describe it as in progress, don't claim it certainly finished."}
            except Exception as exc:  # noqa: BLE001
                self._log(name, tool_input, "error", repr(exc))
                return {"status": "error", "message": f"Could not perform {name}: {exc}"}

        if name.startswith("blender_"):
            if not self._blender:
                self._log(name, tool_input, "unsupported", "blender-mcp not connected")
                return {"status": "unsupported",
                        "message": "Blender is not connected right now; the action was logged but not run."}
            try:
                result = self._blender(name[len("blender_"):], tool_input)
                self._log(name, tool_input, "sent", "blender")
                return {"status": "ok", "message": "Ran in Blender.", "result": str(result)[:2000]}
            except Exception as exc:  # noqa: BLE001
                self._log(name, tool_input, "error", repr(exc))
                return {"status": "error", "message": f"Blender call failed: {exc}"}

        # Unknown / unsafe / not-yet-implemented (e.g. a future vision tool):
        # log it and tell the model honestly that it did not run.
        self._log(name, tool_input, "logged_only", "unknown tool")
        return {"status": "unsupported",
                "message": f"'{name}' is not a supported action; it was logged but not executed."}
