"""Fail-closed gate deciding whether generated code can be scored reliably.

Some observations (return types, input mutation, unittest outcomes) can only be
made inside the interpreter that runs the generated code. They are trustworthy
only if that code has no way to reach the reporting harness. This allowlist
admits a small language subset with no such way; anything else is unscorable.
It protects grading integrity and is NOT the sandbox (see coding_sandbox).
"""

from __future__ import annotations

import ast
import builtins
import unittest

ALLOWED_BUILTINS = frozenset((
    "abs all any bool chr dict divmod enumerate filter float frozenset int isinstance iter "
    "len list map max min next ord print range repr reversed set slice sorted str sum tuple "
    "type zip True False None ArithmeticError AssertionError Exception IndexError KeyError "
    "OverflowError TypeError ValueError ZeroDivisionError"
).split())
# None of these names leads from an allowed object or module to another module or frame.
ATTRIBUTES = frozenset((
    "add append extend insert remove pop clear copy sort reverse index count get items keys "
    "values setdefault update fromkeys isdigit isascii isdecimal isnumeric isalnum strip "
    "lstrip rstrip split join startswith endswith replace encode lower upper"
).split())
FUNCTION_ATTRIBUTES = ATTRIBUTES | frozenset(
    "ASCII match fullmatch search compile group digits ascii_digits".split()
)
TEST_ATTRIBUTES = ATTRIBUTES | frozenset((
    "TestCase main subTest fail exception args assertEqual assertNotEqual assertTrue "
    "assertFalse assertIs assertIsNot assertIsNone assertIsNotNone assertIn assertNotIn "
    "assertIsInstance assertRaises assertRaisesRegex assertAlmostEqual assertGreater "
    "assertGreaterEqual assertLess assertLessEqual assertListEqual assertDictEqual "
    "assertTupleEqual assertSetEqual assertCountEqual assertSequenceEqual"
).split())
# Names a test class must not define: overriding them could bypass the test runner.
TESTCASE_MEMBERS = frozenset(dir(unittest.TestCase)) - {"setUp", "tearDown"}
# A method named like an allowed attribute could be called unbound with a module as `self`.
RESERVED_METHODS = TESTCASE_MEMBERS | TEST_ATTRIBUTES

IMPORTS = {
    "function": ({"re", "string"}, {
        "re": {"fullmatch", "match", "search", "compile", "ASCII"},
        "string": {"digits", "ascii_digits"},
    }),
    "mutation": ({"unittest"}, {"unittest": {"TestCase", "main"}, "target": {"total"}}),
}

NODES = tuple(getattr(ast, name) for name in (
    "Module FunctionDef arguments arg Return Delete Assign AugAssign AnnAssign For While If "
    "With withitem Raise Try ExceptHandler Assert Import ImportFrom alias Expr Pass Break "
    "Continue BoolOp NamedExpr BinOp UnaryOp Lambda IfExp Dict Set ListComp SetComp DictComp "
    "GeneratorExp comprehension Compare Call FormattedValue JoinedStr Constant Attribute "
    "Subscript Starred Name List Tuple Slice keyword boolop operator unaryop cmpop "
    "expr_context"
).split())


class _Rejected(Exception):
    pass


def _binding_name(name: str) -> None:
    if name.startswith("__") or name in {"self", "load_tests"}:
        raise _Rejected(name)
    if hasattr(builtins, name) and name not in ALLOWED_BUILTINS:
        raise _Rejected(name)


def _test_classes(tree: ast.Module) -> tuple[set[int], set[str]]:
    """Validate test classes; return ids of their `self` args and self-only attributes."""
    self_args: set[int] = set()
    members: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        bases_ok = node.bases and all(
            (isinstance(b, ast.Name) and b.id == "TestCase")
            or (isinstance(b, ast.Attribute) and b.attr == "TestCase"
                and isinstance(b.value, ast.Name) and b.value.id == "unittest")
            for b in node.bases
        )
        if not bases_ok or node.keywords or node.decorator_list:
            raise _Rejected("class")
        _binding_name(node.name)
        for item in node.body:
            if isinstance(item, ast.Pass) or (
                isinstance(item, ast.Expr) and isinstance(item.value, ast.Constant)
            ):
                continue
            positional = item.args.posonlyargs + item.args.args if isinstance(item, ast.FunctionDef) else []
            if not positional or positional[0].arg != "self" or item.name in RESERVED_METHODS:
                raise _Rejected("class member")
            self_args.add(id(positional[0]))
            members.add(item.name)
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store)
            and isinstance(node.value, ast.Name) and node.value.id == "self"
        ):
            if node.attr.startswith("_") or node.attr in TESTCASE_MEMBERS:
                raise _Rejected(node.attr)
            members.add(node.attr)
    return self_args, members


def _plain_main_funcs(tree: ast.Module) -> set[int]:
    """Ids of `main` references that are called with at most a literal verbosity.

    Any other argument (loader, module, runner, argv, test names) reaches the harness.
    """
    return {
        id(node.func)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and not node.args and all(
            keyword.arg == "verbosity" and isinstance(keyword.value, ast.Constant)
            and type(keyword.value.value) is int
            for keyword in node.keywords
        )
    }


def _check(tree: ast.Module, kind: str) -> None:
    testing = kind == "mutation"
    modules, from_imports = IMPORTS[kind]
    attributes = TEST_ATTRIBUTES if testing else FUNCTION_ATTRIBUTES
    self_args, members = _test_classes(tree) if testing else (set(), set())
    plain_main = _plain_main_funcs(tree)
    for node in ast.walk(tree):
        if testing and id(node) not in plain_main and (
            (isinstance(node, ast.Name) and node.id == "main")
            or (isinstance(node, ast.Attribute) and node.attr == "main")
        ):
            raise _Rejected("main")
        if isinstance(node, ast.ClassDef):
            if not testing:
                raise _Rejected("class")
        elif not isinstance(node, NODES):
            raise _Rejected(type(node).__name__)
        if isinstance(node, ast.Name):
            if node.id == "self" and testing:
                if not isinstance(node.ctx, ast.Load):
                    raise _Rejected("self rebound")
            elif node.id == "__name__" and isinstance(node.ctx, ast.Load):
                pass
            elif isinstance(node.ctx, ast.Load):
                if node.id.startswith("__") or (
                    hasattr(builtins, node.id) and node.id not in ALLOWED_BUILTINS
                ):
                    raise _Rejected(node.id)
            else:
                _binding_name(node.id)
        elif isinstance(node, ast.Attribute):
            on_self = testing and isinstance(node.value, ast.Name) and node.value.id == "self"
            if not (node.attr in attributes or (on_self and node.attr in members)):
                raise _Rejected(node.attr)
            if not isinstance(node.ctx, ast.Load) and not on_self:
                raise _Rejected("attribute write")
        elif isinstance(node, ast.FunctionDef):
            if node.decorator_list:
                raise _Rejected("decorator")
            _binding_name(node.name)
        elif isinstance(node, ast.arg):
            if id(node) not in self_args:
                _binding_name(node.arg)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            _binding_name(node.name)
        elif isinstance(node, ast.keyword) and node.arg and node.arg.startswith("__"):
            raise _Rejected(node.arg)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name not in modules:
                    raise _Rejected(alias.name)
                _binding_name(alias.asname or alias.name)
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                renamed_main = alias.name == "main" and alias.asname not in (None, "main")
                if renamed_main or node.level or alias.name not in from_imports.get(node.module or "", ()):
                    raise _Rejected(alias.name)
                _binding_name(alias.asname or alias.name)


def verify_source(source: str, kind: str) -> str | None:
    """Return None if scorable, else "SYNTAX_ERROR" or "UNVERIFIABLE_SOURCE"."""
    kind = "mutation" if kind == "mutation" else "function"
    try:
        tree = ast.parse(source)
        compile(tree, "<generated>", "exec")
    except (SyntaxError, ValueError):
        return "SYNTAX_ERROR"
    except (RecursionError, MemoryError):
        return "UNVERIFIABLE_SOURCE"
    try:
        _check(tree, kind)
    except (_Rejected, RecursionError):
        return "UNVERIFIABLE_SOURCE"
    return None
