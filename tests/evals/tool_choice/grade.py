"""Grade answer files of the tool-choice eval against tasks.json: the tool, then every checked argument. See README.md."""

import json
import re
import sys
from pathlib import Path

TASKS = Path(__file__).with_name("tasks.json")


def argument_ok(check, arguments, name):
    present = name in arguments and arguments[name] is not None
    value = arguments.get(name)
    if "absent" in check:
        return not present
    if "absent_or" in check:
        return not present or value == check["absent_or"]
    if "equals" in check:
        return value == check["equals"]
    if "equals_ci" in check:
        return isinstance(value, str) and value.lower() == check["equals_ci"].lower()
    if "contains" in check:
        return isinstance(value, str) and check["contains"].lower() in value.lower()
    raise ValueError(f"unknown check {check}")


def grade(task, answer):
    """``(tool right, tool and arguments right, what was wrong)``."""
    answer = answer or {}
    if answer.get("tool") != task["tool"]:
        return False, False, f"tool {answer.get('tool')!r}, expected {task['tool']!r}"
    arguments = answer.get("arguments") or {}
    wrong = [name for name, check in task["args"].items() if not argument_ok(check, arguments, name)]
    return True, not wrong, ", ".join(f"{name}={arguments.get(name)!r}" for name in wrong)


def read_answers(path):
    text = Path(path).read_text(encoding="utf-8")
    found = re.search(r"\[.*\]", text, re.S)  # tolerate a code fence around the list
    return {item["id"]: item for item in json.loads(found.group(0) if found else text)}


def main(paths):
    tasks = json.loads(TASKS.read_text(encoding="utf-8"))["tasks"]
    for path in paths:
        answers = read_answers(path)
        results = [(task["id"], *grade(task, answers.get(task["id"]))) for task in tasks]
        tools = sum(1 for _, tool, _, _ in results if tool)
        full = sum(1 for _, _, both, _ in results if both)
        print(f"{path}: tool {tools}/{len(tasks)}, tool+arguments {full}/{len(tasks)}")
        for name, _, both, wrong in results:
            if not both:
                print(f"  {name}: {wrong}")


if __name__ == "__main__":
    main(sys.argv[1:])
