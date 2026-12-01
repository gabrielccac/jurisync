"""``print`` only in command-line entry points: library code logs (``logging``), it never writes to stdout.

A stdio MCP server speaks JSON-RPC on stdout, so a stray ``print`` on a tool's path would corrupt the protocol (and
could leak a client's data into a terminal). The rule: ``print`` lives in a function named ``main``, in the module's
``if __name__ == "__main__":`` block, or in a CLI function listed below with the reason.
"""

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "src" / "jurisync"
# Command-line functions that are not called ``main``: (file, function) -> why ``print`` is fine there.
CLI_FUNCTIONS = {
    ("core/a3.py", "_pin_set"): "subcommand of the a3 CLI, called only from main()",
    ("core/a3.py", "_choose"): "subcommand of the a3 CLI, called only from main()",
    ("core/a3.py", "_check"): "subcommand of the a3 CLI, called only from main()",
    ("core/mcp.py", "serve"): "CLI entry of every server; prints the HTTP address to stderr, never in stdio mode",
    ("hosted/cli.py", "serve"): "jurisync-hosted serve; prints the address to stderr",
}


def _is_main_guard(node):
    """``if __name__ == "__main__":`` exactly; only its body runs as a script (the ``else`` runs on import)."""
    test = node.test if isinstance(node, ast.If) else None
    return (
        isinstance(test, ast.Compare)
        and isinstance(test.left, ast.Name)
        and test.left.id == "__name__"
        and len(test.ops) == 1
        and isinstance(test.ops[0], ast.Eq)
        and len(test.comparators) == 1
        and isinstance(test.comparators[0], ast.Constant)
        and test.comparators[0].value == "__main__"
    )


def _is_print(func):
    """``print(...)`` or ``builtins.print(...)``."""
    if isinstance(func, ast.Name):
        return func.id == "print"
    return (
        isinstance(func, ast.Attribute)
        and func.attr == "print"
        and isinstance(func.value, ast.Name)
        and func.value.id == "builtins"
    )


def _library_prints(path, relative):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found = []

    def visit(node, allowed, top=False):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            # Decorators, defaults and annotations run when the module is imported; only the body is the CLI.
            for child in [*node.decorator_list, node.args, *([node.returns] if node.returns else [])]:
                visit(child, allowed)
            # ``main`` and the listed CLI functions count only at module level: a method or nested function of the same
            # name is ordinary library code.
            cli = allowed or (top and (node.name == "main" or (relative, node.name) in CLI_FUNCTIONS))
            for child in node.body:
                visit(child, cli)
            return
        if top and _is_main_guard(node):  # only the module-level guard: inside a function __name__ is any name
            visit(node.test, allowed)
            for child in node.body:
                visit(child, True)
            for child in node.orelse:
                visit(child, allowed)
            return
        if isinstance(node, ast.Call) and _is_print(node.func) and not allowed:
            found.append(f"{relative}:{node.lineno}")
        for child in ast.iter_child_nodes(node):
            visit(child, allowed, top=isinstance(node, ast.Module))

    visit(tree, False)
    return found


def test_print_only_in_command_line_entry_points():
    found = []
    for path in sorted(SRC.rglob("*.py")):
        relative = path.relative_to(SRC).as_posix()
        found += _library_prints(path, relative)
    assert found == [], "library code logs with logging, not print: " + ", ".join(found)


def test_listed_cli_functions_exist():
    for relative, name in CLI_FUNCTIONS:
        tree = ast.parse((SRC / relative).read_text(encoding="utf-8"))
        assert any(isinstance(node, ast.FunctionDef) and node.name == name for node in ast.walk(tree)), (relative, name)


def test_the_main_guard_allows_only_its_body(tmp_path):
    lines = [
        'if __name__ == "__main__":',
        '    print("ok")',
        "else:",
        '    print("on import")',
        'if __name__ != "__main__":',
        '    print("also on import")',
    ]
    module = tmp_path / "m.py"
    module.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert _library_prints(module, "m.py") == ["m.py:4", "m.py:6"]


def test_import_time_code_of_a_cli_function_is_library_code(tmp_path):
    lines = [
        "def main(arg=print('default')):",
        "    print('ok')",
        "def helper(__name__='__main__'):",
        "    if __name__ == '__main__':",
        "        print('not a module guard')",
    ]
    module = tmp_path / "m.py"
    module.write_text(chr(10).join(lines) + chr(10), encoding="utf-8")
    assert _library_prints(module, "m.py") == ["m.py:1", "m.py:5"]


def test_only_a_module_level_main_is_a_command_line(tmp_path):
    lines = [
        "class Tool:",
        "    def main(self):",
        "        print('method')",
        "def main():",
        "    print('ok')",
    ]
    module = tmp_path / "m.py"
    module.write_text(chr(10).join(lines) + chr(10), encoding="utf-8")
    assert _library_prints(module, "m.py") == ["m.py:3"]


def test_a_listed_cli_name_counts_only_at_module_level(tmp_path):
    lines = [
        "import builtins",
        "class Lib:",
        "    def _check(self):",
        "        print('method')",
        "def _check():",
        "    print('cli')",
        "builtins.print('import')",
    ]
    module = tmp_path / "core" / "a3.py"
    module.parent.mkdir()
    module.write_text(chr(10).join(lines) + chr(10), encoding="utf-8")
    assert _library_prints(module, "core/a3.py") == ["core/a3.py:4", "core/a3.py:7"]
