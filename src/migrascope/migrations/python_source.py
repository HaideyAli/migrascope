"""Reading values out of Python source with Tree-sitter, without running it."""

from __future__ import annotations

import ast
import re
import warnings
from collections.abc import Iterator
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
    # What follows * or **.
    splats: tuple[Node, ...] = ()

    def get(self, position: int, name: str) -> Node | None:
        if name in self.keyword:
            return self.keyword[name]
        return self.positional[position] if position < len(self.positional) else None


def arguments(call: Node) -> Arguments:
    positional: list[Node] = []
    keyword: dict[str, Node] = {}
    splats: list[Node] = []
    node = call.child_by_field_name("arguments")
    if node is not None and node.type == "generator_expression":
        # f(x for x in y) has no argument list of its own.
        return Arguments([node], {}, False)
    for child in children(node) if node is not None else []:
        if child.type == "keyword_argument":
            name = child.child_by_field_name("name")
            value = child.child_by_field_name("value")
            if name is not None and value is not None:
                keyword[text(name)] = value
        elif child.type in ("list_splat", "dictionary_splat"):
            splats += children(child)
        else:
            positional.append(child)
    return Arguments(positional, keyword, bool(splats), tuple(splats))


@dataclass(frozen=True, slots=True)
class StringValue:
    value: str
    line: int
    # Newlines in the value line up with newlines in the source.
    follows_source: bool


_MUTATORS = {"append", "extend", "insert", "pop", "remove", "clear", "update", "sort", "reverse"}
_NEW_SCOPES = {"function_definition", "class_definition", "lambda"}
# The statements and expressions that can give a name a value, change it or take it away.
_BINDS = _NEW_SCOPES | {
    "assignment", "augmented_assignment", "call", "global_statement", "delete_statement",
    "import_statement", "import_from_statement", "for_statement", "named_expression",
    "as_pattern_target",
}  # fmt: skip
# The most common nodes, and none of them has anything of interest inside.
_LEAVES = {"identifier", "integer", "comment", "string_start", "string_content", "string_end"}


class Constants:
    """Names whose value can be read off the source.

    A name counts only if it is assigned once, directly in one of ``blocks``, and never
    rebound or mutated elsewhere. Anything less certain is left unresolved.
    """

    def __init__(self, root: Node, *blocks: Node, follow_names: bool = True) -> None:
        self._follow_names = follow_names
        self._values: dict[str, Node] = {}
        self._uncertain: set[str] = set()
        self._active: set[int] = set()
        self._blocks = {block.id for block in (root, *blocks)}
        self._scan(root)

    def _scan(self, root: Node) -> None:
        stack = [(root, False)]
        while stack:
            node, local = stack.pop()
            kind = node.type
            if kind in _LEAVES:
                continue
            if kind in _BINDS:
                self._visit(node, local)
                if kind in _NEW_SCOPES:
                    body = node.child_by_field_name("body")
                    local = body is None or body.id not in self._blocks
            for child in node.named_children:
                stack.append((child, local))

    def _visit(self, node: Node, local: bool) -> None:
        kind = node.type
        if kind in ("assignment", "augmented_assignment"):
            left = node.child_by_field_name("left")
            right = node.child_by_field_name("right")
            if left is None or right is None:
                return
            if left.type in ("subscript", "attribute"):
                self._uncertain.add(text(_base(left)))
            elif not local:
                statement = node.parent
                direct = (
                    statement is not None
                    and statement.parent is not None
                    and statement.parent.id in self._blocks
                )
                name = text(left)
                if kind == "assignment" and left.type == "identifier" and direct:
                    if name in self._values:
                        self._uncertain.add(name)
                    self._values[name] = right
                else:
                    self._uncertain.update(_identifiers(left))
        elif kind == "call":
            function = node.child_by_field_name("function")
            if function is not None and function.type == "attribute":
                method = function.child_by_field_name("attribute")
                if method is not None and text(method) in _MUTATORS:
                    self._uncertain.add(text(_base(function)))
        elif kind in ("global_statement", "delete_statement"):
            self._uncertain.update(_identifiers(node))
        elif local:
            return
        elif kind in ("import_statement", "import_from_statement"):
            for child in node.children_by_field_name("name"):
                alias = child.child_by_field_name("alias")
                self._uncertain.add(text(alias or child).split(".")[0])
        elif kind in ("for_statement", "named_expression"):
            target = node.child_by_field_name("left") or node.child_by_field_name("name")
            if target is not None:
                self._uncertain.update(_identifiers(target))
        elif kind == "as_pattern_target":
            self._uncertain.update(_identifiers(node))
        elif kind in ("function_definition", "class_definition"):
            name_node = node.child_by_field_name("name")
            if name_node is not None:
                self._uncertain.add(text(name_node))

    def value(self, name: str) -> Node | None:
        if name in self._uncertain or not self._follow_names:
            return None
        return self._values.get(name)

    def resolve(self, node: Node) -> Node:
        seen: set[str] = set()
        while True:
            if node.type == "parenthesized_expression" and len(children(node)) == 1:
                node = children(node)[0]
            elif node.type == "identifier" and text(node) not in seen:
                seen.add(text(node))
                target = self.value(text(node))
                if target is None:
                    return node
                node = target
            else:
                return node

    def string(self, node: Node | None) -> StringValue | None:
        """The string a node evaluates to, or None if that needs running code."""
        if node is None:
            return None
        node = self.resolve(node)
        if node.type == "string":
            return _literal(node)
        # A name defined in terms of itself would otherwise recurse forever.
        if node.id in self._active:
            return None
        self._active.add(node.id)
        try:
            if node.type == "concatenated_string":
                return self._join(children(node), node)
            if node.type == "binary_operator":
                operator = node.child_by_field_name("operator")
                left = node.child_by_field_name("left")
                right = node.child_by_field_name("right")
                if operator is not None and text(operator) == "+" and left and right:
                    return self._join([left, right], node)
            return None
        finally:
            self._active.discard(node.id)

    def _join(self, parts: list[Node], whole: Node) -> StringValue | None:
        values = []
        for part in parts:
            value = self.string(part)
            if value is None:
                return None
            values.append(value.value)
        return StringValue("".join(values), line(whole), False)

    def boolean(self, node: Node | None) -> bool | None:
        if node is None:
            return None
        return {"true": True, "false": False}.get(self.resolve(node).type)


@dataclass(frozen=True, slots=True)
class Template:
    """A string built from literals and values that may not be known."""

    value: str
    # (offset in value, source line, whether newlines in the value follow the source)
    pieces: tuple[tuple[int, int, bool], ...]
    dynamic: bool

    def line_of(self, offset: int) -> int:
        start, source_line, follows = self.pieces[0]
        for piece in self.pieces:
            if piece[0] > offset:
                break
            start, source_line, follows = piece
        return source_line + (self.value.count("\n", start, offset) if follows else 0)


# Reads as an identifier in SQL, so the text around an unknown value still parses.
PLACEHOLDER = "dynamic__value"


def template(constants: Constants, node: Node, *, braces: bool = False) -> Template | None:
    """The text of a string expression, with unknown parts replaced by PLACEHOLDER.

    ``braces`` treats ``{}`` in plain strings as a placeholder, for text passed to format().
    """
    pieces: list[tuple[int, int, bool]] = []
    parts: list[str] = []
    dynamic = False
    length = 0

    percent = False

    def add(value: str, source_line: int, follows: bool) -> None:
        nonlocal length, dynamic
        if percent and _PERCENT.search(value):
            value = _PERCENT.sub(PLACEHOLDER, value)
            dynamic = True
        pieces.append((length, source_line, follows))
        parts.append(value)
        length += len(value)

    def visit(current: Node, depth: int) -> bool:
        nonlocal dynamic, percent
        current = constants.resolve(current)
        if depth > 30:
            return False
        if current.type == "string":
            literal = constants.string(current)
            if literal is not None:
                value = literal.value
                if braces and "{" in value:
                    value = re.sub(r"\{[^{}\n]*\}", PLACEHOLDER, value)
                    dynamic = True
                add(value, literal.line, literal.follows_source)
                return True
            if not any(c.type == "interpolation" for c in current.named_children):
                return False
            for child in current.named_children:
                if child.type == "string_content":
                    add(text(child).replace("{{", "{").replace("}}", "}"), line(child), True)
                elif child.type == "interpolation":
                    inner = child.child_by_field_name("expression")
                    known = constants.string(inner)
                    dynamic = dynamic or known is None
                    add(known.value if known else PLACEHOLDER, line(child), False)
            return True
        if current.type == "concatenated_string":
            return all([visit(child, depth + 1) for child in children(current)])
        if current.type == "binary_operator":
            operator = current.child_by_field_name("operator")
            left = current.child_by_field_name("left")
            right = current.child_by_field_name("right")
            if operator is None or left is None or right is None:
                return False
            if text(operator) == "%":
                outer, percent = percent, True
                known_left = visit(left, depth + 1)
                percent = outer
                return known_left
            if text(operator) == "+":
                start = length
                if not visit(left, depth + 1):
                    if length != start or not _has_string(right):
                        return False
                    dynamic = True
                    add(PLACEHOLDER, line(left), False)
                if not visit(right, depth + 1):
                    dynamic = True
                    add(PLACEHOLDER, line(right), False)
                return True
        return False

    if not visit(node, 0) or not pieces:
        return None
    return Template("".join(parts), tuple(pieces), dynamic)


# What the % operator fills in. A query parameter looks the same but is passed separately.
_PERCENT = re.compile(r"%(?:\(\w+\))?[sdri]")


def _has_string(node: Node) -> bool:
    return any(n.type == "string" for n in walk(node))


def _base(node: Node) -> Node:
    """The leftmost name in a chain such as ``name[0].attribute``."""
    while node.type in ("subscript", "attribute"):
        inner = node.child_by_field_name("value") or node.child_by_field_name("object")
        if inner is None:
            break
        node = inner
    return node


def _identifiers(node: Node) -> set[str]:
    return {text(n) for n in walk(node) if n.type == "identifier"}


def walk(node: Node) -> Iterator[Node]:
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(reversed(current.named_children))


# One line, no prefix and no escapes, so the value is what stands between the quotes.
_PLAIN = re.compile(r"'[^'\\\r\n\0]*'|\"[^\"\\\r\n\0]*\"")


def _literal(node: Node) -> StringValue | None:
    if any(child.type == "interpolation" for child in node.named_children):
        return None
    source = text(node)
    if _PLAIN.fullmatch(source):
        return StringValue(source[1:-1], line(node), True)
    try:
        with warnings.catch_warnings():
            # Warnings quote the source, which must not leak from held-out repositories.
            warnings.simplefilter("ignore")
            value = ast.literal_eval(source)
    except (SyntaxError, ValueError):
        return None
    if not isinstance(value, str):
        return None
    first = line(node)
    breaks = source.count("\n")
    if re.match(r"[A-Za-z]*(?:\"{3}|'{3})\\\r?\n", source):
        # An escaped line break right after the quotes: the text starts one line down.
        first, breaks = first + 1, breaks - 1
    return StringValue(value, first, value.count("\n") == breaks)
