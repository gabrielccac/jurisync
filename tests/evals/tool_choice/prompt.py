"""Print the eval prompt: what a client's model sees at connect (instructions and tools/list of a fictional office on
/tribunais) and the tasks, asking for one tool call per task as JSON. See README.md."""

import argparse
import json
from pathlib import Path

from tests.hosted import surface

TASKS = Path(__file__).with_name("tasks.json")
ASK = """You are the assistant of a Brazilian law office, connected to the MCP server below. Today is {today}.
For each request of the lawyer, choose the ONE tool call you would make first, with its arguments. Give only the
arguments you would really send (leave out the ones you would leave at their default). When no tool of this server can
serve the request, answer with "tool": null and say why in "reason". Use only what is written below; do not read any
other file and do not ask questions.

Answer with a JSON list only, one object per request, in order:
[{{"id": "t01", "tool": "<tool name or null>", "arguments": {{...}}, "reason": "<short, only when tool is null>"}}]
"""


def build(instructions=True):
    spec = json.loads(TASKS.read_text(encoding="utf-8"))
    tools, text = surface.tribunais(spec["profile"])
    parts = [ASK.format(today=spec["today"])]
    if instructions and text:
        parts.append("## Server instructions (from initialize)\n\n" + text)
    listed = "\n".join(json.dumps(tool, ensure_ascii=False, separators=(",", ":")) for tool in tools)
    parts.append(f"## tools/list ({len(tools)} tools, one JSON object per line)\n\n{listed}")
    parts.append("## Requests\n\n" + "\n".join(f"{task['id']}: {task['ask']}" for task in spec["tasks"]))
    return "\n\n".join(parts) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--no-instructions", action="store_true", help="a client that does not show them to the model")
    parser.add_argument("--out", required=True, help="file to write the prompt to (UTF-8)")
    args = parser.parse_args()
    Path(args.out).write_text(build(not args.no_instructions), encoding="utf-8")


if __name__ == "__main__":
    main()
