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
    return (
        isinstance(node, ast.If)
        and isinstance(node.test, ast.Compare)
        and isinstance(node.test.left, ast.Name)
        and node.test.left.id == "__name__"
    )


def _library_prints(path, relative):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found = []

    def visit(node, allowed):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            allowed = allowed or node.name == "main" or (relative, node.name) in CLI_FUNCTIONS
        elif _is_main_guard(node):
            allowed = True
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "print" and not allowed:
            found.append(f"{relative}:{node.lineno}")
        for child in ast.iter_child_nodes(node):
            visit(child, allowed)

    visit(tree, False)
    return found


def test_print_only_in_command_line_entry_points():
    found = []
    for path in sorted(SRC.rglob("*.py")):
        relative = path.relative_to(SRC).as_posix()
        if path.name == "__main__.py":
            continue
        found += _library_prints(path, relative)
    assert found == [], "library code logs with logging, not print: " + ", ".join(found)


def test_listed_cli_functions_exist():
    for relative, name in CLI_FUNCTIONS:
        tree = ast.parse((SRC / relative).read_text(encoding="utf-8"))
        assert any(isinstance(node, ast.FunctionDef) and node.name == name for node in ast.walk(tree)), (relative, name)
