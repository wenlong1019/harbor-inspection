"""Standalone, read-only MCP server. Paths are looked up in a fixed manifest."""
import json
from pathlib import Path
import sys

TOOL = {
    "name": "read_material",
    # Non-interactive MCP clients need to know this only reads the local catalog.
    "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
    "description": ("Read numbered evidence lines. Use source exactly as in the catalog. "
                    "start is 1-based. Optional search is a literal substring. "
                    "Use offset to continue a long line from a 0-based character offset. "
                    "Set width=300 to skim many matches or steps without paging through long lines."),
    "inputSchema": {"type": "object", "properties": {
        "source": {"type": "string"}, "start": {"type": "integer"},
        "width": {"type": "integer", "minimum": 0}, "lines": {"type": "integer"}, "search": {"type": "string"},
        "offset": {"type": "integer"}}, "required": ["source"], "additionalProperties": False}
}


def read(root, catalog, source, start=1, lines=100, search="", offset=0, limit=12000, width=0):
    doc = catalog.get(source)
    if not doc or not doc.get("file"):
        raise ValueError("未知或不可读的材料")
    if min(start, lines) < 1 or min(offset, width) < 0:
        raise ValueError("行号须为正，偏移和预览宽度不得为负")
    output = []
    used = 0
    with (root / doc["file"]).open(encoding="utf-8") as stream:
        for number, raw in enumerate(stream, 1):
            if number < start or (search and search.casefold() not in raw.casefold()):
                continue
            value = raw.rstrip("\n")
            if search and not offset:
                context = min(300, width // 4) if width else 300
                offset = max(value.casefold().find(search.casefold()) - context, 0)
            size = min(width or limit, max(0, limit - used))
            part = value[offset:offset + size]
            output.append(f"{number}|{part}")
            used += len(part) + 10
            if offset + len(part) < len(value):
                if not width:
                    output.append(f"[继续 start={number} offset={offset + len(part)}]")
                    break
                output[-1] += " [行内节选]"
                used += 10
            offset = 0
            if len(output) >= lines or used >= limit:
                if number < doc["lines"]:
                    output.append(f"[继续 start={number + 1}]")
                break
    return "\n".join(output) or "[未匹配]"


def serve(root):
    catalog = json.loads((root / "catalog.json").read_text())
    for line in sys.stdin:
        request = json.loads(line)
        if "id" not in request:
            continue
        response = {"jsonrpc": "2.0", "id": request["id"]}
        method, params = request.get("method"), request.get("params", {})
        if method == "initialize":
            result = {"protocolVersion": params["protocolVersion"], "capabilities": {"tools": {}},
                      "serverInfo": {"name": "inspection", "version": "1.0"}}
        elif method == "tools/list":
            result = {"tools": [TOOL]}
        elif method == "tools/call" and params.get("name") == TOOL["name"]:
            try:
                args = params["arguments"]
                if set(args) - TOOL["inputSchema"]["properties"].keys():
                    raise ValueError("不支持的参数")
                content = read(root, catalog, **args)
                result = {"content": [{"type": "text", "text": content}]}
            except (TypeError, ValueError, KeyError) as error:
                result = {"isError": True, "content": [{"type": "text", "text": str(error)}]}
        elif method == "ping":
            result = {}
        else:
            response["error"] = {"code": -32601, "message": "Unknown method"}
        if "error" not in response:
            response["result"] = result
        print(json.dumps(response, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    serve(Path(__file__).resolve().parent)
