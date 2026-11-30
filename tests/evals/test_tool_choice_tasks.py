"""The tool-choice eval (tests/evals/tool_choice) stays in step with the real tools/list: every task names a listed
tool, checks arguments that tool takes and asks for a portal of the fictional office; the grader tells right from wrong."""

import json
import unittest

from tests.evals.tool_choice import grade, prompt
from tests.hosted import surface


class ToolChoiceTasksTest(unittest.TestCase):
    def setUp(self):
        self.spec = json.loads(grade.TASKS.read_text(encoding="utf-8"))
        tools, _ = surface.tribunais(self.spec["profile"])
        self.tools = {tool["name"]: tool for tool in tools}

    def test_tasks_match_the_listed_tools(self):
        self.assertTrue(10 <= len(self.spec["tasks"]) <= 15)
        for task in self.spec["tasks"]:
            with self.subTest(task=task["id"]):
                if task["tool"] is None:
                    self.assertFalse(task["args"])
                    continue
                properties = self.tools[task["tool"]]["inputSchema"]["properties"]
                self.assertLessEqual(set(task["args"]), set(properties))
                portal = task["args"].get("portal", {})
                key = portal.get("equals") or portal.get("absent_or")
                if key:
                    self.assertIn(key, surface.PROFILES[self.spec["profile"]])

    def test_the_grader_tells_right_from_wrong(self):
        task = {"tool": "x_list", "args": {"portal": {"equals": "a-1g"}, "queue": {"absent": True}}}
        self.assertEqual(grade.grade(task, {"tool": "x_list", "arguments": {"portal": "a-1g"}})[:2], (True, True))
        self.assertEqual(grade.grade(task, {"tool": "x_list", "arguments": {"portal": "a-2g"}})[:2], (True, False))
        self.assertEqual(
            grade.grade(task, {"tool": "x_list", "arguments": {"portal": "a-1g", "queue": "q"}})[:2], (True, False)
        )
        self.assertEqual(grade.grade(task, {"tool": "x_get", "arguments": {"portal": "a-1g"}})[:2], (False, False))
        self.assertEqual(grade.grade({"tool": None, "args": {}}, {"tool": None})[:2], (True, True))
        self.assertEqual(grade.grade(task, None)[:2], (False, False))

    def test_the_prompt_carries_instructions_tools_and_every_request(self):
        text = prompt.build()
        self.assertIn("## Server instructions", text)
        self.assertNotIn("## Server instructions", prompt.build(instructions=False))
        for task in self.spec["tasks"]:
            self.assertIn(f"{task['id']}: ", text)
        for name in self.tools:
            self.assertIn(f'"name":"{name}"', text)
