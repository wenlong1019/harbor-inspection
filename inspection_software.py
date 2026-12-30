"""Software labels for reports. Existing V7 reports need no migration."""
import re
import tomllib


NAMES = ("Godot", "OpenCAD Studio", "FreeCAD", "AutoCAD", "Blender", "OpenSCAD", "KiCad",
         "SolidWorks", "Fusion 360", "Unity", "Unreal Engine", "GIMP", "Inkscape", "Krita",
         "LibreOffice", "Audacity", "QGIS", "PyMOL", "ImageJ", "Fiji", "ChimeraX")
KNOWN = {name.lower().replace(" ", ""): name for name in NAMES}
SOFTWARE = re.compile(
    r"(?<![a-z0-9])(" + "|".join(n.replace(" ", r"[\s_.-]*") for n in NAMES)
    + r")(?:[0-9]+)?(?![a-z0-9])", re.I | re.ASCII)


def known_names(text):
    return {KNOWN[re.sub(r"[\s_.-]", "", m.lower())] for m in SOFTWARE.findall(text)}


def software_hint(task):
    """Read only a short explicit tool name or an unambiguous known software tag."""
    path = task.environment.get("task.toml")
    if not path or path.stat().st_size >= 2**20:
        return ""
    try:
        metadata = tomllib.loads(path.read_text(encoding="utf-8-sig")).get("metadata")
    except (OSError, ValueError, RecursionError):
        return ""
    if not isinstance(metadata, dict):
        return ""
    name = metadata.get("software")
    if isinstance(name, str) and name.isprintable() and 0 < len(name.strip()) <= 64:
        return name.strip()
    tags = metadata.get("tags")
    if isinstance(tags, list):
        matches = known_names(" ".join(t for t in tags if isinstance(t, str)))
        if len(matches) == 1:
            return matches.pop()
    return ""


def report_software(row):
    name = row.get("software")
    if name:
        return KNOWN.get(name.lower().replace(" ", ""), name)
    for key in ("display_name", "task", "description"):
        matches = known_names(row.get(key) or "")
        if matches:
            return matches.pop() if len(matches) == 1 else "未分类"
    return "未分类"
