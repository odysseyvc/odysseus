"""Every name the program uses is given a meaning somewhere in the same file.

A name used on a line that only runs with every part switched on was once never imported; the tests did not reach the
line, and the program stopped at its start on the server. This reads every file and needs no part switched on."""
import ast
import builtins
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent / "odysseus"


def _undefined(path: pathlib.Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    bound, used = set(dir(builtins)) | {"__file__", "__name__", "__doc__", "__package__", "__spec__", "__class__"}, []
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            if isinstance(node.ctx, ast.Load):
                used.append((node.id, node.lineno))
            else:
                bound.add(node.id)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound.add(node.name)
        elif isinstance(node, ast.arg):
            bound.add(node.arg)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            if any(a.name == "*" for a in node.names):
                return []
            bound.update((a.asname or a.name).split(".")[0] for a in node.names)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            bound.add(node.name)
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            bound.update(node.names)
        elif isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name:
            bound.add(node.name)
        elif isinstance(node, ast.MatchMapping) and node.rest:
            bound.add(node.rest)
        elif isinstance(node, ast.TypeAlias):
            bound.add(node.name.id)
        elif isinstance(node, (ast.TypeVar, ast.ParamSpec, ast.TypeVarTuple)):
            bound.add(node.name)
    return sorted({f"{path.relative_to(ROOT.parent).as_posix()}:{line} {name}" for name, line in used if name not in bound})


def test_every_name_used_is_defined_in_its_file():
    missing = [m for p in sorted(ROOT.rglob("*.py")) for m in _undefined(p)]
    assert not missing, "used but never defined or imported:\n" + "\n".join(missing)
