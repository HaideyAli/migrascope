"""Reading values out of Python source with Tree-sitter, without running it."""

from __future__ import annotations

import ast
from dataclasses import dataclass

import tree_sitter_python
from tree_sitter import Language, Node, Parser

_LANGUAGE = Language(tree_sitter_python.language())


def parse_python(source: bytes) -> Node:
    return Parser(_LANGUAGE).parse(source).root_node


def text(node: Node) -> str:
    return (node.text or b"").decode("utf-8", errors="replace")


def line(node: Node) -> int:
    return node.start_point[0] + 1


def children(node: Node) -> list[Node]:
    return [c for c in node.named_children if c.type != "comment"]


def callee(call: Node) -> tuple[str | None, bool]:
    """Last component of the called name, and whether it was written bare."""
    function = call.child_by_field_name("function")
    if function is None:
        return None, False
    if function.type == "identifier":
        return text(function), True
    if function.type == "attribute":
        attribute = function.child_by_field_name("attribute")
        return (text(attribute) if attribute else None), False
    return None, False


@dataclass(frozen=True, slots=True)
class Arguments:
    positional: list[Node]
    keyword: dict[str, Node]
    # *args or **kwargs is present, so a missing argument may still be supplied.
    has_splat: bool

    def get(self, position: int, name: str) -> Node | None:
        if name in self.keyword:
            return self.keyword[name]
        return self.positional[position] if position < len(self.positional) else None


def arguments(call: Node) -> Arguments:
    positional: list[Node] = []
    keyword: dict[str, Node] = {}
    has_splat = False
    node = call.child_by_field_name("arguments")
    for child in children(node) if node is not None else []:
        if child.type == "keyword_argument":
            name = child.child_by_field_name("name")
            value = child.child_by_field_name("value")
            if name is not None and value is not None:
                keyword[text(name)] = value
        elif child.type in ("list_splat", "dictionary_splat"):
            has_splat = True
        else:
            positional.append(child)
    return Arguments(positional, keyword, has_splat)


@dataclass(frozen=True, slots=True)
class StringValue:
    value: str
    line: int
    # Newlines in the value line up with newlines in the source.
    follows_source: bool


class Constants:
    """Names assigned exactly once at module or class level."""

    def __init__(self, *blocks: Node) -> None:
        self._values: dict[str, Node | None] = {}
        for block in blocks:
            for statement in children(block):
                if statement.type != "expression_statement":
                    continue
                for expression in children(statement):
                    left = expression.child_by_field_name("left")
                    if left is None or left.type != "identifier":
                        continue
                    name = text(left)
                    right = expression.child_by_field_name("right")
                    single = expression.type == "assignment" and name not in self._values
                    self._values[name] = right if single else None

    def resolve(self, node: Node) -> Node:
        seen: set[str] = set()
        while True:
            if node.type == "parenthesized_expression" and len(children(node)) == 1:
                node = children(node)[0]
            elif node.type == "identifier" and text(node) not in seen:
                seen.add(text(node))
                target = self._values.get(text(node))
                if target is None:
                    return node
                node = target
            else:
                return node

    def string(self, node: Node | None, depth: int = 0) -> StringValue | None:
        """The string a node evaluates to, or None if that needs running code."""
        if node is None or depth > 50:
            return None
        node = self.resolve(node)
        if node.type == "string":
            return _literal(node)
        if node.type == "concatenated_string":
            return self._join(children(node), node, depth)
        if node.type == "binary_operator":
            operator = node.child_by_field_name("operator")
            left = node.child_by_field_name("left")
            right = node.child_by_field_name("right")
            if operator is not None and text(operator) == "+" and left and right:
                return self._join([left, right], node, depth)
        return None

    def _join(self, parts: list[Node], whole: Node, depth: int) -> StringValue | None:
        values = [self.string(part, depth + 1) for part in parts]
        if any(v is None for v in values):
            return None
        return StringValue("".join(v.value for v in values if v), line(whole), False)


def _literal(node: Node) -> StringValue | None:
    if any(child.type == "interpolation" for child in node.named_children):
        return None
    source = text(node)
    try:
        value = ast.literal_eval(source)
    except (SyntaxError, ValueError):
        return None
    if not isinstance(value, str):
        return None
    follows = value.count("\n") == source.count("\n")
    return StringValue(value, line(node), follows)


def boolean(node: Node | None) -> bool | None:
    if node is None:
        return None
    return {"true": True, "false": False}.get(node.type)
