"""Database references in Python code.

One pass over each file does two jobs at once: it works out what expressions evaluate to, and
records a reference wherever a model, field or SQL string is used. Every node is visited once,
so nothing is reported twice.

Inference is deliberately shallow. It follows assignments, annotations, loops, ``self`` and
return values. Anything else becomes a LOW confidence reference or an Unresolved record.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import PurePosixPath
from typing import Literal

from tree_sitter import Node

from migrascope.core.types import (
    ANY_TABLE,
    Access,
    Confidence,
    Location,
    Reference,
    ReferenceKind,
    Unresolved,
    Use,
)
from migrascope.migrations.python_source import (
    PLACEHOLDER,
    Arguments,
    arguments,
    children,
    line,
    parse_python,
    template,
    text,
    walk,
)
from migrascope.scanners.python.models import ModelField, ModelIndex, ModelInfo, ModelKey
from migrascope.scanners.python.project import (
    Module,
    Project,
    Symbol,
    base_nodes,
    class_members,
    imported_names,
)
from migrascope.scanners.python.types import (
    UNKNOWN,
    Bound,
    Certainty,
    Instance,
    Many,
    ModelClass,
    Named,
    Object,
    Pair,
    Query,
    Row,
    Type,
    Types,
    items,
    many,
    row_of,
    stored,
    union,
)
from migrascope.scanners.sql import scan_sql
from migrascope.scanners.watch import Reads, Watched
from migrascope.schema.state import Database

_RETURNS_QUERY = {
    "all", "filter", "exclude", "order_by", "select_related", "prefetch_related", "annotate",
    "alias", "distinct", "only", "defer", "using", "select_for_update", "reverse", "none",
    "extra", "union", "intersection", "difference", "get_queryset", "complex_filter", "db_manager",
}  # fmt: skip
_RETURNS_INSTANCE = {
    "get", "first", "last", "earliest", "latest", "create", "aget", "afirst", "alast", "acreate",
    "raw_get", "aearliest", "alatest",
}  # fmt: skip
_RETURNS_PAIR = {"get_or_create", "update_or_create", "aget_or_create", "aupdate_or_create"}
# Methods that send a query built earlier, and those of an instance that need its table.
_RUNS_QUERY = {
    "get", "first", "last", "earliest", "latest", "count", "exists", "delete", "update",
    "aggregate", "aget", "afirst", "alast", "acount", "aexists", "adelete", "aupdate",
}  # fmt: skip
_TOUCHES_ROW = {"save", "asave", "delete", "adelete", "refresh_from_db", "arefresh_from_db"}
_RETURNS_NOTHING_USEFUL = {
    "count", "exists", "delete", "update", "aggregate", "acount", "aexists", "adelete", "aupdate",
    "bulk_update", "explain", "set", "add", "remove", "clear", "aset", "aadd", "aremove",
}  # fmt: skip
# Keyword arguments are lookups that read.
_CREATES = {
    "create", "acreate", "get_or_create", "aget_or_create", "update_or_create",
    "aupdate_or_create",
}  # fmt: skip
_LOOKUP_METHODS = {
    "filter", "exclude", "get", "aget", "complex_filter", "get_or_create", "update_or_create",
    "aget_or_create", "aupdate_or_create",
}  # fmt: skip
_WRITE_METHODS = {"create", "acreate", "update", "aupdate"}
# Positional strings name fields.
_NAME_METHODS = {
    "values", "values_list", "order_by", "only", "defer", "select_related", "prefetch_related",
    "distinct", "dates", "datetimes", "earliest", "latest", "aearliest", "alatest",
}  # fmt: skip
_NAME_KEYWORDS = {
    "update_fields", "fields", "unique_fields", "field_name", "defaults", "create_defaults",
}  # fmt: skip
_EXPRESSIONS = {
    "Window", "Func", "ExtractMonth", "ExtractDay", "ExtractWeek", "ExtractHour", "TruncSecond",
    "TruncMinute", "TruncQuarter", "TruncTime", "RowNumber", "Rank", "NthValue", "Sign", "Left",
    "Right", "LPad", "RPad", "StrIndex", "Reverse", "Repeat", "MD5", "SHA256", "SearchRank",
    "F", "Count", "Sum", "Avg", "Max", "Min", "StdDev", "Variance", "ArrayAgg", "StringAgg",
    "JSONBAgg", "BoolAnd", "BoolOr", "BitAnd", "BitOr", "Coalesce", "Concat", "Lower", "Upper",
    "Length", "Cast", "Greatest", "Least", "Extract", "Trunc", "TruncDate", "TruncDay",
    "TruncHour", "TruncMonth", "TruncWeek", "TruncYear", "ExtractYear", "Substr", "Trim",
    "Replace", "NullIf", "Abs", "Round", "Floor", "Ceil", "OuterRef", "SearchVector", "Prefetch",
    "FilteredRelation", "KeyTextTransform", "KeyTransform", "OrderBy", "Collate", "Lag", "Lead",
    "FirstValue", "LastValue", "TrigramSimilarity", "Index", "GinIndex", "GistIndex", "BTreeIndex",
    "BrinIndex", "HashIndex", "UniqueConstraint", "CheckConstraint", "ExclusionConstraint",
}  # fmt: skip
# Of those, only the first positional string is a field name.
_FIRST_ONLY = {
    "Cast",
    "Replace",
    "Extract",
    "KeyTextTransform",
    "KeyTransform",
    "Substr",
    "Prefetch",
}
_META_NAMES = {
    "fields", "exclude", "ordering", "unique_together", "index_together", "order_with_respect_to",
    "get_latest_by", "indexes", "constraints", "extra_kwargs", "widgets", "labels", "help_texts",
    "error_messages", "field_classes", "only_fields", "exclude_fields", "read_only_fields",
    "filter_fields", "localized_fields",
}  # fmt: skip
_OPTION_NAMES = {
    "list_display", "list_display_links", "list_filter", "list_editable", "list_select_related",
    "search_fields", "ordering", "readonly_fields", "raw_id_fields", "autocomplete_fields",
    "date_hierarchy", "filter_horizontal", "filter_vertical", "radio_fields", "fields", "exclude",
    "fieldsets", "prepopulated_fields", "sortable_by", "show_facets", "filterset_fields",
    "ordering_fields", "lookup_field", "slug_field", "fk_name", "filter_fields",
}  # fmt: skip
_EXECUTE = {
    "execute",
    "executemany",
    "execute_values",
    "execute_batch",
    "raw",
    "RawSQL",
    "aexecute",
    "copy_expert",
}
_SQL_TEXT = re.compile(
    r"\s*(?:--[^\n]*\n\s*)*(?:SELECT\s.*?\bFROM\b|UPDATE\s+\S+(?:\s+\S+){0,2}\s+SET\b|INSERT\s+INTO\b"
    r"|DELETE\s+FROM\b|WITH\s+(?:RECURSIVE\s+)?\w+.*?\bAS\s*\("
    r"|(?:CREATE|ALTER|DROP)\s+(?:UNIQUE\s+)?(?:TABLE|INDEX|VIEW)\b|TRUNCATE\s)",
    re.IGNORECASE | re.DOTALL,
)
# A string without any of these cannot match, whatever its placeholders and escapes stand for.
_MAY_BE_SQL = re.compile(
    rb"[\\{]|SELECT|UPDATE|INSERT|DELETE|WITH|CREATE|ALTER|DROP|TRUNCATE", re.IGNORECASE
)
_LIST_ANNOTATIONS = {
    "list", "List", "set", "Set", "frozenset", "FrozenSet", "Sequence", "Iterable", "Iterator",
    "Collection", "AbstractSet", "MutableSequence", "Generator", "AsyncIterator", "AsyncIterable",
    "deque", "ValuesView", "KeysView",
}  # fmt: skip
_QUERY_ANNOTATIONS = {"QuerySet", "BaseQuerySet", "Manager", "BaseManager", "RelatedManager"}
_WRAPPERS = {
    "Optional", "Annotated", "ClassVar", "Final", "Required", "NotRequired", "Awaitable",
    "Coroutine", "Promise", "Union",
}  # fmt: skip
_COPIES = {
    "list",
    "set",
    "sorted",
    "tuple",
    "reversed",
    "frozenset",
    "iter",
    "filter_none",
    "deepcopy",
    "copy",
}
_BUILTINS = {"int", "str", "bool", "float", "bytes", "dict", "list", "set", "tuple", "None"}
_ONLY_READS = {
    "len", "list", "tuple", "set", "dict", "sorted", "print", "str", "repr", "bool", "any", "all",
    "enumerate", "zip", "isinstance", "min", "max", "iter", "reversed",
}  # fmt: skip
_LITERALS = {"list", "tuple", "set", "dictionary", "string", "concatenated_string"}
_DEPTH = 12
_CONFIDENCE = (Confidence.LOW, Confidence.MEDIUM, Confidence.HIGH)
_RANK = {confidence: rank for rank, confidence in enumerate(Confidence)}
_FIXTURE = re.compile(
    rb"^@(?:pytest\.|pytest_asyncio\.)?fixture\b[^\n]*\n(?:[^\n]*\n){0,8}?(?:async )?def (\w+)\(",
    re.MULTILINE,
)


@dataclass(slots=True)
class FileScan:
    references: list[Reference] = field(default_factory=list)
    unresolved: list[Unresolved] = field(default_factory=list)
    uses: list[Use] = field(default_factory=list)


# Compared by identity: comparing results would take longer than working them out.
@dataclass(frozen=True, slots=True, eq=False)
class _Answer:
    result: Types
    # How many levels deeper the search went.
    height: int
    # Questions still open when this was answered, which it therefore left out.
    cuts: frozenset[object]
    # For an answer that ran into recursion: every question it went through.
    through: frozenset[object]
    # What it was based on, when that is being recorded.
    reads: Reads | None


@dataclass(slots=True)
class _Frame:
    deepest: int
    cuts: set[object] = field(default_factory=set)
    through: set[object] = field(default_factory=set)


class PythonScanner:
    """Scans files of one project. Results for a file do not depend on scan order."""

    def __init__(self, project: Project, index: ModelIndex, database: Database) -> None:
        self.project = project
        self.index = index
        self.database = database
        self.features = project.features
        self._answers: dict[object, _Answer] = {}
        self._partial: dict[tuple[object, int], _Answer] = {}
        self._running: set[object] = set()
        self._frames: list[_Frame] = []
        self.recorder = project.recorder
        fixtures: dict[str, list[str]] = {}
        for path, source in sorted(project.files.items()):
            if path.endswith(".py") and b"fixture" in source:
                for found in _FIXTURE.finditer(source):
                    fixtures.setdefault(found[1].decode(), []).append(path)
        self.fixtures = Watched("fixture", self.recorder, fixtures)
        # Files whose fixtures a test in this folder can use, nearest first.
        self._conftests: dict[str, list[str]] = {}
        # Whether a fixture yields its value, by file and name.
        self._yields: dict[tuple[str, str], bool] = {}
        self._admin: dict[str, tuple[dict[str, Types], Reads | None]] = {}
        snake: dict[str, set[ModelKey]] = {}
        for model in index.models.values():
            if not model.abstract:
                snake.setdefault(snake_case(model.name), set()).add(model.key)
        self.hints = Watched("hint", self.recorder, snake)

    def scan(self, path: str) -> FileScan:
        visitor = _Visitor(self, self.project.module(path))
        visitor.block(visitor.module.root)
        return visitor.result()

    def forget(self) -> None:
        """Free what was learned from other files, which only saves time."""
        self._answers.clear()
        self._partial.clear()
        self._admin.clear()
        self.project.forget()

    # Answers that need code elsewhere, worked out silently and remembered.

    def hint(self, name: str) -> Types:
        """Guess a model from a variable name. Only a name that fits one model counts."""
        if not self.features.types:
            return UNKNOWN
        name = name.lstrip("_").rstrip("0123456789_")
        if name in ("user", "requestor", "request_user") and self.index.user_model is not None:
            return (Instance(self.index.user_model, Certainty.GUESS),)
        for candidate, plural in ((name, False), *((s, True) for s in _singular(name))):
            found = self.hints.get(candidate, set())
            if len(found) == 1:
                guess = Instance(next(iter(found)), Certainty.GUESS)
                return (Many((guess,)),) if plural else (guess,)
        return UNKNOWN

    def remember(self, key: object, depth: int, compute: Callable[[], Types]) -> Types:
        """Answer ``key`` once, stopping at recursion and at a depth limit.

        A result must be the same whether or not something was asked before, or a file would
        scan differently depending on its neighbors. So a stored answer is used only where
        working it out again would give the same thing: it fits within the depth limit from
        here, and none of the questions it went through is one we are in the middle of.
        """
        known = self._answers.get(key)
        if known is None:
            partial = self._partial.get((key, depth))
            if partial is not None and partial.cuts <= self._running:
                known = partial
        if (
            known is not None
            and depth + known.height <= _DEPTH
            and self._running.isdisjoint(known.through)
        ):
            self._note(depth + known.height, known.cuts, known.through)
            self.recorder.reuse(known.reads)
            return known.result
        if key in self._running:
            self._note(depth, {key}, {key})
            return UNKNOWN
        if depth > _DEPTH:
            self._note(depth, set(), set())
            return UNKNOWN
        frame = _Frame(depth)
        self._frames.append(frame)
        self._running.add(key)
        try:
            result, reads = self._recorded(compute)
        finally:
            self._running.discard(key)
            self._frames.pop()
        frame.cuts.discard(key)
        if frame.through:
            frame.through.add(key)
        answer = _Answer(
            result, frame.deepest - depth, frozenset(frame.cuts), frozenset(frame.through), reads
        )
        if frame.cuts or frame.deepest > _DEPTH:
            # Only valid at this depth, inside the current question.
            self._partial[key, depth] = answer
        else:
            self._answers[key] = answer
        self._note(frame.deepest, frame.cuts, frame.through)
        if not self._running:
            self._partial.clear()
        return result

    def _recorded[T](self, compute: Callable[[], T]) -> tuple[T, Reads | None]:
        """Do some work whose result is kept, along with what it was based on."""
        outer = self.recorder.current
        if outer is None:
            return compute(), None
        reads = self.recorder.current = Reads()
        try:
            return compute(), reads
        finally:
            self.recorder.current = outer
            outer.answers.add(reads)

    def _note(self, deepest: int, cuts: Iterable[object], through: Iterable[object]) -> None:
        if self._frames:
            frame = self._frames[-1]
            frame.deepest = max(frame.deepest, deepest)
            frame.cuts.update(cuts)
            frame.through.update(through)

    def returns(self, symbol: Symbol, owner: Type | None, depth: int) -> Types:
        """What calling a project function gives back."""
        if not self.features.types:
            return UNKNOWN
        key = ("returns", symbol.key, _identity(owner))
        return self.remember(key, depth, lambda: self._find_returns(symbol, owner, depth))

    def _find_returns(self, symbol: Symbol, owner: Type | None, depth: int) -> Types:
        assert symbol.module is not None and symbol.node is not None
        visitor = _Visitor(self, symbol.module, silent=True, depth=depth + 1)
        annotation = symbol.node.child_by_field_name("return_type")
        result = visitor.annotation(annotation) if annotation is not None else UNKNOWN
        if not result and (annotation is None or owner is not None):
            result = visitor.run_function(symbol.node, owner)
        return result

    def fixture(self, name: str, module: Module, depth: int) -> Types:
        """What pytest passes to a test argument called ``name``."""
        paths = self.fixtures.get(name)
        if not paths:
            return UNKNOWN
        folder = module.path.rpartition("/")[0]
        if folder not in self._conftests:
            above = PurePosixPath(folder)
            self._conftests[folder] = [str(f / "conftest.py") for f in (above, *above.parents)]
        near = [module.path, *self._conftests[folder]]
        shared = [p for p in paths if not PurePosixPath(p).name.startswith("test")]
        chosen = next((p for p in near if p in paths), shared[0] if len(shared) == 1 else None)
        if chosen is None:
            return UNKNOWN
        source_module = self.project.module(chosen)
        node = source_module.definitions.get(name)
        if node is None or node.type != "function_definition":
            return UNKNOWN
        result = self.returns(
            Symbol(f"{source_module.name}.{name}", source_module, node), None, depth
        )
        # A fixture hands over what it yields, not the generator.
        key = chosen, name
        if key not in self._yields:
            self._yields[key] = any(n.type == "yield" for n in walk(node))
        return stored(items(result)) if self._yields[key] else result

    def member(self, symbol: Symbol, name: str, depth: int) -> Types:
        """An attribute of an instance of a project class."""
        key = ("member", symbol.key, name)
        return self.remember(key, depth, lambda: self._find_member(symbol, name, depth))

    def _find_member(self, symbol: Symbol, name: str, depth: int) -> Types:
        for current in self.index._chain(symbol)[0]:
            assert current.module is not None and current.node is not None
            visitor = _Visitor(self, current.module, silent=True, depth=depth + 1)
            node = self.project.members(current).get(name)
            if node is not None and node.type == "function_definition":
                found = Symbol(f"{current.name}.{name}", current.module, node)
                if _is_property(node):
                    return self.returns(found, Object(symbol), depth + 1)
                return (Bound(found, Object(symbol)),)
            if node is not None:
                return visitor.assigned(node)
            start = self.project.members(current).get("__init__")
            if start is None or start.type != "function_definition":
                continue
            result = visitor.instance_attribute(start, name, Object(symbol))
            if result:
                return result
        return UNKNOWN

    def registered(self, module: Module) -> dict[str, Types]:
        """Admin classes registered with ``admin.site.register(Model, Admin)``."""
        if module.path not in self._admin:
            self._admin[module.path] = self._recorded(lambda: self._find_registered(module))
        found, reads = self._admin[module.path]
        self.recorder.reuse(reads)
        return found

    def _find_registered(self, module: Module) -> dict[str, Types]:
        found: dict[str, Types] = {}
        if b".register(" in self.project.files[module.path]:
            visitor = _Visitor(self, module, silent=True)
            for node in walk(module.root):
                if node.type != "call" or not text(node).startswith("admin.site.register("):
                    continue
                args = arguments(node)
                admin = args.get(1, "admin_class")
                if args.positional and admin is not None:
                    found[text(admin)] = visitor.visit(args.positional[0])
        return found


@dataclass(slots=True)
class _Class:
    """The class whose body or methods are being read."""

    node: Node
    symbol: Symbol | None
    # The type of ``self``.
    instance: Types = UNKNOWN
    # The model a form, serializer, admin or view is about.
    subject: Types = UNKNOWN


class _Visitor:
    def __init__(
        self,
        scanner: PythonScanner,
        module: Module,
        *,
        silent: bool = False,
        depth: int = 0,
    ) -> None:
        self.scanner = scanner
        self.project = scanner.project
        self.index = scanner.index
        self.module = module
        self.project.read(module)
        self.silent = silent
        self.depth = depth
        self.scopes: list[dict[str, Types]] = [{}]
        self.classes: list[_Class] = []
        self.symbols: list[str] = []
        # Models that bare field names refer to, innermost last.
        self.context: list[list[tuple[ModelKey, Certainty, frozenset[str]]]] = []
        self.returned: list[Types] = []
        self.branch = 0
        # Where to report a name that is written in another file than the code using it.
        self.place: Location | None = None
        # Lists and dictionaries being read, in case one contains itself.
        self._following: set[int] = set()
        self._references: dict[object, Reference] = {}
        self._unresolved: dict[object, Unresolved] = {}
        self._uses: dict[Use, None] = {}

    def result(self) -> FileScan:
        def place(item: Reference | Unresolved) -> tuple[int, str]:
            return item.location.line, repr(item)

        return FileScan(
            sorted(self._references.values(), key=place),
            sorted(self._unresolved.values(), key=place),
            list(self._uses),
        )

    # Silent helpers used by the scanner

    def run_function(self, node: Node, owner: Type | None) -> Types:
        body = node.child_by_field_name("body")
        if body is None or body.end_byte - body.start_byte > 6000:
            return UNKNOWN
        self._enter_function(node, (owner,) if owner is not None else UNKNOWN)
        self.block(body)
        return stored(union(*self.returned))

    def instance_attribute(self, start: Node, name: str, owner: Type) -> Types:
        self._enter_function(start, (owner,))
        for node in walk(start):
            if node.type != "assignment":
                continue
            left = node.child_by_field_name("left")
            if left is not None and text(left) == f"self.{name}":
                return self.assigned(node)
        return UNKNOWN

    def assigned(self, node: Node) -> Types:
        annotation = node.child_by_field_name("type")
        if annotation is not None:
            result = self.annotation(annotation)
            if result:
                return result
        value = node.child_by_field_name("right")
        return stored(self.visit(value)) if value is not None else UNKNOWN

    # Recording

    def _refer(
        self,
        node: Node,
        model: ModelInfo,
        item: ModelField | None,
        access: Access,
        certainty: Certainty,
        resolution: str,
        kind: ReferenceKind = ReferenceKind.ORM,
    ) -> None:
        if self.silent:
            return
        if item is None and model.abstract:
            # An abstract model has no table, and its children do not depend on each other.
            return
        if item is not None and item.parts:
            for part in item.parts:
                found = self.index.field(model.key, part)
                if found is not None and not found[1].parts:
                    self._refer(
                        node, *found, access, certainty, f"{resolution}, through {item.name}", kind
                    )
        for owner in self.index.concrete(model.key):
            if item is not None and owner is not model:
                # A child table does not hold what its parent table already has.
                own = owner.fields.get(item.name)
                if own is None:
                    continue
                item = own
            guessed = owner.assumed or (item is not None and item.assumed)
            confidence = _CONFIDENCE[Certainty.GUESS if guessed else certainty]
            self._record(
                Reference(
                    location=self.place or Location(self.module.path, line(node)),
                    table=owner.table,
                    column=item.column if item is not None else None,
                    access=access,
                    kind=kind,
                    confidence=confidence,
                    resolution=resolution,
                    symbol=".".join(self.symbols) or None if self.place is None else None,
                    model=f"{owner.key[0]}.{owner.name}",
                    field=item.name if item is not None else None,
                    expressions=_expressions(node) if self.place is None else (),
                )
            )

    def _record(self, reference: Reference) -> None:
        """Keep the most confident reference when one line names the same thing twice."""
        key = (
            reference.location,
            reference.table,
            reference.column,
            reference.field,
            reference.access,
            reference.kind,
        )
        known = self._references.get(key)
        inserts = reference.inserts or (known.inserts if known is not None else None)
        if known is not None and known.inserts != inserts:
            known = self._references[key] = replace(known, inserts=inserts)
        reference = replace(reference, inserts=inserts)
        if known is None or _RANK[reference.confidence] < _RANK[known.confidence]:
            self._references[key] = reference

    def _cannot(self, node: Node, reason: str, operation: str | None = None) -> None:
        if self.silent:
            return
        location = Location(self.module.path, line(node))
        self._unresolved[location, reason] = Unresolved(
            location=location, reason=reason, operation=operation
        )

    # Scopes

    def _bind(self, name: str, types: Types) -> None:
        types = stored(types) if self.scanner.features.types else UNKNOWN
        scope = self.scopes[-1]
        # Either branch of an if may have run, so both possibilities stay open.
        scope[name] = union(scope[name], types) if self.branch and scope.get(name) else types

    def _lookup(self, name: str) -> Types | None:
        for scope in reversed(self.scopes):
            if name in scope:
                return scope[name]
        return None

    def _named(self, symbol: Symbol | None) -> Types:
        if symbol is None:
            return UNKNOWN
        if symbol.node is None:
            removed = self.index.removed_class(symbol.name)
            if removed is not None:
                return (ModelClass(removed.key),)
            if not self.scanner.features.imports:
                named = self.index.named(symbol.name.rpartition(".")[2])
                return (ModelClass(named.key, Certainty.INFERRED),) if named else (Named(symbol),)
        if symbol.is_class:
            model = self.index.by_class.get(symbol.key)
            return (ModelClass(model.key),) if model is not None else (Named(symbol),)
        if symbol.node is not None and symbol.node.type == "assignment":
            return self._module_value(symbol)
        return (Named(symbol),)

    def _removed(self, dotted: str) -> Types:
        """A model that its module no longer defines."""
        model = self.index.removed_class(dotted)
        return (ModelClass(model.key),) if model is not None else UNKNOWN

    def _resolve(self, name: str) -> Types:
        symbol = self.project.resolve(self.module, name)
        if symbol is not None or not self.index.removed:
            return self._named(symbol)
        owner, _, last = name.rpartition(".")
        if owner:
            module = self.project.resolve(self.module, owner)
            sources = [module.name] if module is not None and module.node is None else []
        else:
            sources = self.module.stars
        for source in sources:
            if removed := self._removed(f"{source}.{last}"):
                return removed
        return UNKNOWN

    def _module_value(self, symbol: Symbol) -> Types:
        assert symbol.module is not None and symbol.node is not None
        visitor = _Visitor(self.scanner, symbol.module, silent=True, depth=self.depth + 1)
        node = symbol.node
        return self.scanner.remember(
            ("value", symbol.key), self.depth, lambda: visitor.assigned(node)
        )

    # Statements

    def block(self, node: Node) -> None:
        for child in children(node):
            self.visit(child)

    def visit(self, node: Node | None) -> Types:
        if node is None:
            return UNKNOWN
        handler = _VISITORS.get(node.type)
        if handler is not None:
            return handler(self, node)
        for child in node.named_children:
            self.visit(child)
        return UNKNOWN

    def _import(self, node: Node) -> Types:
        for local, target in imported_names(node, self.module.package):
            if local is None:
                continue
            symbol = self.project._absolute(target, set())
            types = self._named(symbol)
            if len(self.scopes) > 1:
                self.scopes[-1][local] = types
            for found in types:
                if isinstance(found, ModelClass):
                    place = next(
                        (n for n in node.children_by_field_name("name") if local in _words(n)), node
                    )
                    self._model_reference(place, found, "imported model")
        return UNKNOWN

    def _model_reference(self, node: Node, found: ModelClass, resolution: str) -> None:
        if _names_exception(node):
            resolution = "exception class"
        self._refer(
            node, self.index.models[found.model], None, Access.READ, found.certainty, resolution
        )

    def _function(self, node: Node) -> Types:
        name = node.child_by_field_name("name")
        body = node.child_by_field_name("body")
        parameters = node.child_by_field_name("parameters")
        if parameters is not None:
            for child in children(parameters):
                self.visit(child.child_by_field_name("value"))
                self._visit_annotation(child.child_by_field_name("type"))
                if child.type == "typed_parameter":
                    self._visit_annotation(child.child_by_field_name("type"))
        self._visit_annotation(node.child_by_field_name("return_type"))
        owner = UNKNOWN
        if (self.classes and self.classes[-1].node.child_by_field_name("body") == node.parent) or (
            self.classes and node.parent is not None and node.parent.type == "decorated_definition"
        ):
            owner = self.classes[-1].instance
        saved = self.scopes, self.returned, self.branch, self.context
        self.scopes = [*self.scopes, {}]
        self.returned, self.branch, self.context = [], 0, []
        self.symbols.append(text(name) if name is not None else "?")
        self._enter_function(node, owner, push=False)
        if body is not None:
            self.block(body)
        self.symbols.pop()
        self.scopes, self.returned, self.branch, self.context = saved
        if name is not None and _is_nested(node):
            label = ".".join([self.module.name, *self.symbols, text(name)])
            symbol = Symbol(label, self.module, node)
            self.scopes[-1][text(name)] = (Named(symbol),)
        return UNKNOWN

    def _enter_function(self, node: Node, owner: Types, *, push: bool = True) -> None:
        """Bind parameters: ``self``, then annotated ones, then guesses from names."""
        if push:
            self.scopes.append({})
        scope = self.scopes[-1]
        parameters = node.child_by_field_name("parameters")
        first = bool(owner)
        subject = self.classes[-1].subject if self.classes else UNKNOWN
        if not self.scanner.features.types:
            owner = subject = UNKNOWN
        for child in children(parameters) if parameters is not None else []:
            name_node = child.child_by_field_name("name") or (
                child if child.type == "identifier" else next(iter(child.named_children), None)
            )
            if name_node is None or name_node.type != "identifier":
                continue
            name = text(name_node)
            if first and name == "cls":
                scope[name] = tuple(
                    ModelClass(t.model)
                    if isinstance(t, Instance)
                    else Named(t.symbol)
                    if isinstance(t, Object)
                    else t
                    for t in owner
                )
                first = False
                continue
            if first and name == "self":
                scope[name] = owner
                first = False
                continue
            first = False
            annotation = child.child_by_field_name("type")
            types = self.annotation(annotation) if annotation is not None else UNKNOWN
            if not types and annotation is None:
                if name in ("obj", "root", "instance", "_root") and subject:
                    types = tuple(Instance(t.model) for t in subject if isinstance(t, ModelClass))
                else:
                    if _gets_fixtures(node, name_node):
                        types = self.scanner.fixture(name, self.module, self.depth)
                    types = types or self.scanner.hint(name)
            scope[name] = types

    def _class(self, node: Node) -> Types:
        name = node.child_by_field_name("name")
        body = node.child_by_field_name("body")
        for base in base_nodes(node):
            self.visit(base)
        if name is None or body is None:
            return UNKNOWN
        label = text(name)
        symbol = Symbol(f"{self.module.name}.{'.'.join([*self.symbols, label])}", self.module, node)
        model = self.index.by_class.get(symbol.key)
        current = _Class(node, symbol)
        if label == "Meta" and self.classes:
            current = replace(self.classes[-1], node=node)
        elif model is not None:
            current.instance = (Instance(model.key, Certainty.EXACT),)
            current.subject = (ModelClass(model.key),)
            self._refer(
                name,
                model,
                None,
                Access.DEFINE,
                Certainty.EXACT,
                "model class",
                ReferenceKind.MODEL,
            )
        else:
            used_by = self.index.query_classes.get(symbol.key)
            if used_by:
                current.instance = tuple(Query(key) for key in sorted(used_by)[:4])
            else:
                current.instance = (Object(symbol),)
            current.subject = self._subject(node, label)
        self.classes.append(current)
        self.symbols.append(label)
        saved = self.scopes, self.branch
        self.scopes, self.branch = [*self.scopes, {}], 0
        for statement in children(body):
            if statement.type == "expression_statement":
                for expression in children(statement):
                    self._class_assignment(expression, current, model, is_meta=label == "Meta")
            else:
                self.visit(statement)
        self.scopes, self.branch = saved
        self.symbols.pop()
        self.classes.pop()
        return UNKNOWN

    def _subject(self, node: Node, label: str, *, inherit: bool = True) -> Types:
        members = class_members(node)
        meta = members.get("Meta")
        places = [members]
        if meta is not None and meta.type == "class_definition":
            places.append(class_members(meta))
        for names in places:
            for option in ("model", "queryset"):
                chosen = names.get(option)
                if chosen is not None and chosen.type == "assignment":
                    found = self._quiet(chosen.child_by_field_name("right"))
                    classes = tuple(
                        ModelClass(t.model) for t in found if isinstance(t, ModelClass | Query)
                    )
                    if classes:
                        return classes
        parent = node.parent
        if parent is not None and parent.type == "decorated_definition":
            for decorator in parent.named_children:
                if decorator.type == "decorator" and "register(" in text(decorator):
                    call = next((c for c in decorator.named_children if c.type == "call"), None)
                    if call is not None:
                        return union(*(self._quiet(n) for n in arguments(call).positional))
        registered = self.scanner.registered(self.module).get(label, UNKNOWN)
        found = tuple(t for t in registered if isinstance(t, ModelClass))
        if found or not inherit:
            return found
        # A form or serializer keeps the model of the one it extends.
        name = ".".join([self.module.name, *self.symbols, label])
        for base in self.index._chain(Symbol(name, self.module, node))[0][1:]:
            if base.module is None or base.node is None or base.key in self.index.by_class:
                continue
            visitor = _Visitor(self.scanner, base.module, silent=True, depth=self.depth + 1)
            found = visitor._subject(base.node, base.name.rpartition(".")[2], inherit=False)
            if found:
                return found
        return UNKNOWN

    def _quiet(self, node: Node | None) -> Types:
        saved, self.silent = self.silent, True
        try:
            return self.visit(node)
        finally:
            self.silent = saved

    def _class_assignment(
        self, node: Node, current: _Class, model: ModelInfo | None, *, is_meta: bool
    ) -> None:
        left = node.child_by_field_name("left")
        value = node.child_by_field_name("right")
        if node.type != "assignment" or left is None or left.type != "identifier":
            self.visit(node)
            return
        name = text(left)
        self._visit_annotation(node.child_by_field_name("type"))
        subjects = [t for t in current.subject if isinstance(t, ModelClass)]
        if model is not None and value is not None and value.type == "call":
            item = model.fields.get(name)
            if item is not None and item.line == line(node) and item.file == self.module.path:
                self._refer(
                    left, model, item, Access.DEFINE, Certainty.EXACT, "field definition",
                    ReferenceKind.MODEL,
                )  # fmt: skip
                self._field_definition(value, model, item)
                return
        names_fields = name in (_META_NAMES if is_meta else _OPTION_NAMES)
        if subjects and names_fields and value is not None:
            with self._about(subjects):
                for listed in _fieldset_fields(value) if name == "fieldsets" else [value]:
                    self._field_names(listed, "class option")
                self.visit(value)
            return
        if subjects and model is None and not is_meta and value is not None:
            # Forms, serializers and GraphQL types bind a declared attribute to the same field.
            for subject in subjects:
                found = self.index.field(subject.model, name)
                if found is not None:
                    self._refer(
                        left, *found, Access.READ, Certainty.INFERRED, "declared for the model"
                    )
        if subjects and value is not None and value.type == "call":
            source = arguments(value).keyword.get("source")
            if source is not None:
                with self._about(subjects):
                    self._field_names(source, "source argument")
        if model is not None and not is_meta and value is not None:
            self._field_table(value, model)
        types = self.visit(value)
        self.scopes[-1][name] = types

    def _field_table(self, value: Node, model: ModelInfo) -> None:
        """A dictionary on a model whose keys are its own fields, such as one of their types.

        Code loops over such a table and reads each field by name.
        """
        if value.type == "dictionary":
            keys = [pair.child_by_field_name("key") for pair in children(value)]
        elif value.type == "call" and text(value).startswith("dict("):
            named = arguments(value).keyword.values()
            keys = [v.parent.child_by_field_name("name") if v.parent else None for v in named]
        else:
            return
        found = []
        for key in keys:
            known = self.module.constants.string(key) if key is not None else None
            name = known.value if known is not None else text(key) if key is not None else ""
            item = self.index.field(model.key, name)
            if key is not None and item is not None:
                found.append((key, item))
        if len(found) < 3 or len(found) * 4 < len(keys) * 3:
            return
        for key, item in found:
            self._refer(key, *item, Access.READ, Certainty.INFERRED, "key of a table of fields")

    def _field_definition(self, call: Node, model: ModelInfo, item: ModelField) -> None:
        args = arguments(call)
        target = args.get(0, "to")
        if item.target_model is not None and target is not None and target.type == "string":
            self._refer(
                target, self.index.models[item.target_model], None, Access.READ, Certainty.EXACT,
                "relation target", ReferenceKind.MODEL,
            )  # fmt: skip
        with self._about([ModelClass(model.key)]):
            for key, value in args.keyword.items():
                if key.endswith("_field") or key == "through_fields":
                    self._field_names(value, "field option")
            self.block(call.child_by_field_name("arguments") or call)

    def _assignment(self, node: Node) -> Types:
        left = node.child_by_field_name("left")
        annotation = node.child_by_field_name("type")
        self._visit_annotation(annotation)
        types = self.visit(node.child_by_field_name("right"))
        if annotation is not None:
            types = self.annotation(annotation) or types
        if left is not None:
            self._assign(left, types)
        return types

    def _assign(self, target: Node, types: Types) -> None:
        if target.type == "identifier":
            self._bind(text(target), types or self.scanner.hint(text(target)))
        elif target.type in ("pattern_list", "tuple_pattern", "list_pattern", "tuple"):
            parts = children(target)
            pair = next((t for t in types if isinstance(t, Pair)), None)
            for position, part in enumerate(parts):
                if pair is not None and position < len(pair.items):
                    self._assign(part, pair.items[position])
                else:
                    self._assign(part, items(types))
        elif target.type == "attribute":
            self._attribute(target, access=Access.WRITE)
        else:
            self.visit(target)

    def _augmented(self, node: Node) -> Types:
        self.visit(node.child_by_field_name("right"))
        left = node.child_by_field_name("left")
        if left is not None and left.type == "attribute":
            self._attribute(left, access=Access.WRITE)
        elif left is not None and left.type != "identifier":
            self.visit(left)
        return UNKNOWN

    def _for(self, node: Node) -> Types:
        iterable = self.visit(node.child_by_field_name("right"))
        left = node.child_by_field_name("left")
        if left is not None:
            self._assign(left, items(iterable))
        for key in ("body", "alternative"):
            child = node.child_by_field_name(key)
            if child is not None:
                self._branch(child)
        return UNKNOWN

    def _branch(self, node: Node) -> None:
        self.branch += 1
        self.visit(node)
        self.branch -= 1

    def _if(self, node: Node) -> Types:
        condition = node.child_by_field_name("condition")
        self.visit(condition)
        # Undone after the branch, so narrowing does not leak past it.
        narrowed = self._narrow(condition)
        saved = {name: self._lookup(name) for name in narrowed}
        consequence = node.child_by_field_name("consequence")
        self.scopes[-1].update(narrowed)
        if consequence is not None:
            self._branch(consequence)
        for name, types in saved.items():
            if types is not None and self.scopes[-1].get(name) == narrowed[name]:
                self.scopes[-1][name] = types
        for child in node.children_by_field_name("alternative"):
            self._branch(child)
        return UNKNOWN

    def _narrow(self, condition: Node | None) -> dict[str, Types]:
        """isinstance(x, Model) settles what x is."""
        if condition is None or condition.type != "call":
            return {}
        args = arguments(condition).positional
        if not text(condition).startswith("isinstance(") or len(args) != 2:
            return {}
        found = tuple(Instance(t.model) for t in self._quiet(args[1]) if isinstance(t, ModelClass))
        return {text(args[0]): found} if found and args[0].type == "identifier" else {}

    def _with(self, node: Node) -> Types:
        for item in children(node):
            if item.type == "with_clause":
                for clause in children(item):
                    value = clause.child_by_field_name("value")
                    if value is not None and value.type == "as_pattern":
                        parts = children(value)
                        types = self.visit(parts[0])
                        for target in parts[1:]:
                            for name in children(target) or [target]:
                                self._assign(name, types)
                    else:
                        self.visit(value)
            else:
                self.visit(item)
        return UNKNOWN

    def _return(self, node: Node) -> Types:
        for child in children(node):
            self.returned.append(self.visit(child))
        return UNKNOWN

    def _yield(self, node: Node) -> Types:
        for child in children(node):
            self.returned.append(many(self.visit(child)))
        return UNKNOWN

    # Expressions

    def _identifier(self, node: Node) -> Types:
        name = text(node)
        types = self._lookup(name)
        if types is None:
            types = self._resolve(name)
        for found in types:
            if isinstance(found, ModelClass) and name != "cls":
                self._model_reference(node, found, "model class")
        self._mention(node, types)
        return types

    def _plausible(self, owners: Types, name: str) -> Types:
        """Drop types guessed from a variable name when the model has nothing called ``name``.

        A parameter called ``order`` need not be an Order, and must not hide other uses.
        """
        return tuple(
            t
            for t in owners
            if not (
                isinstance(t, Instance)
                and t.certainty is Certainty.GUESS
                and name in self.index.field_names
                and self.index.field(t.model, name) is None
                and self.index.reverse(t.model, name, lookup=False) is None
                and self.index.member(self.index.models[t.model], name) is None
            )
        )

    @staticmethod
    def _as_query(owners: Types, name: str) -> Types:
        """Only a queryset has filter(), so a collection it is called on must be one."""
        if name not in _LOOKUP_METHODS - {"get"} | _NAME_METHODS | {"annotate", "alias"}:
            return owners
        return tuple(
            Query(inner.model, inner.certainty) if isinstance(inner, Instance) else owner
            for owner in owners
            for inner in (owner.item if isinstance(owner, Many) and owner.item else (owner,))
            if isinstance(owner, Many) or inner is owner
        )

    def _mention(self, node: Node, types: Types) -> None:
        if self.silent:
            return
        for found in types:
            symbol = found.symbol if isinstance(found, Named | Bound) else None
            if symbol is None or symbol.module is None or symbol.node is None:
                continue
            target = symbol.name.removeprefix(f"{symbol.module.name}.")
            use = Use(
                location=Location(self.module.path, line(node)),
                symbol=".".join(self.symbols) or None,
                target_file=symbol.module.path,
                target=target,
            )
            self._uses[use] = None

    def _attribute(self, node: Node, access: Access = Access.READ) -> Types:
        owner_node = node.child_by_field_name("object")
        name_node = node.child_by_field_name("attribute")
        if owner_node is None or name_node is None:
            return UNKNOWN
        name = text(name_node)
        owners = self._plausible(self.visit(owner_node), name)
        found = [self._member_of(owner, name, name_node, access) for owner in owners]
        result = union(*found)
        if not owners:
            result = self._unknown_attribute(owner_node, name, name_node, access)
        for item in result:
            if isinstance(item, ModelClass) and not isinstance(
                next(iter(owners), None), Instance | Query
            ):
                self._model_reference(name_node, item, "model class")
        return result

    def _member_of(self, owner: Type, name: str, node: Node, access: Access) -> Types:
        found = self._find_member(owner, name, node, access)
        self._mention(node, found)
        return found

    def _find_member(self, owner: Type, name: str, node: Node, access: Access) -> Types:
        if isinstance(owner, Instance):
            return self._instance_member(owner, name, node, access)
        if isinstance(owner, ModelClass):
            return self._class_member(owner, name, node)
        if isinstance(owner, Query):
            if name == "model":
                return (ModelClass(owner.model),)
            method = self._query_method(owner, name)
            return (Bound(method, owner),) if method is not None else UNKNOWN
        if isinstance(owner, Object):
            if not owner.symbol.is_class:
                return UNKNOWN
            return self.scanner.member(owner.symbol, name, self.depth)
        if isinstance(owner, Named):
            if owner.symbol.is_function:
                return UNKNOWN
            found = self.project.attribute(owner.symbol, name)
            if found is None and owner.symbol.node is None:
                return self._removed(f"{owner.symbol.name}.{name}")
            return self._named(found)
        return UNKNOWN

    def _replaced(self, owner: ModelKey, name: str, item: ModelField) -> bool:
        """Whether a removed field lives on as a property or method with the same name."""
        return item.removed and self.index.member(self.index.models[owner], name) is not None

    def _instance_member(self, owner: Instance, name: str, node: Node, access: Access) -> Types:
        found = self.index.field(owner.model, name)
        if found is not None and self._replaced(owner.model, name, found[1]):
            found = None
        if found is not None:
            model, item = found
            self._refer(node, model, item, access, owner.certainty, _how(owner, "attribute"))
            if item.target_model is None or (name.endswith("_id") and name != item.name):
                return UNKNOWN
            if item.many_to_many:
                return (Query(item.target_model, owner.certainty),)
            return (Instance(item.target_model, owner.certainty),)
        reverse = self.index.reverse(owner.model, name, lookup=False)
        if reverse is not None:
            key, item = reverse
            self._refer(
                node, self.index.models[key], item, Access.READ, owner.certainty,
                _how(owner, "reverse accessor"),
            )  # fmt: skip
            if item.one_to_one:
                return (Instance(key, owner.certainty),)
            return (Query(key, owner.certainty),)
        model = self.index.models[owner.model]
        display = re.fullmatch(r"get_(\w+)_display|get_(?:next|previous)_by_(\w+)", name)
        if display is not None:
            base = self.index.field(owner.model, display[1] or display[2])
            if base is not None:
                self._refer(
                    node, *base, Access.READ, owner.certainty, _how(owner, "generated method")
                )
            return UNKNOWN
        if name in model.managers:
            return (Query(owner.model, owner.certainty),)
        member = self.index.member(model, name)
        if member is None or member.node is None:
            return UNKNOWN
        if member.is_function:
            if _is_property(member.node):
                return self.scanner.returns(member, owner, self.depth)
            return (Bound(member, owner),)
        return self._module_value(member)

    def _class_member(self, owner: ModelClass, name: str, node: Node) -> Types:
        model = self.index.models[owner.model]
        if name in model.managers:
            return (Query(owner.model, owner.certainty),)
        found = self.index.field(owner.model, name)
        if found is not None and not self._replaced(owner.model, name, found[1]):
            # Model.field is the descriptor, and exists only while the field does.
            self._refer(node, *found, Access.READ, owner.certainty, "field on the model class")
            return UNKNOWN
        reverse = self.index.reverse(owner.model, name, lookup=False)
        if reverse is not None:
            self._refer(
                node, self.index.models[reverse[0]], reverse[1], Access.READ, owner.certainty,
                "reverse accessor on the model class",
            )  # fmt: skip
            return UNKNOWN
        member = self.index.member(model, name)
        if member is None:
            return UNKNOWN
        if member.is_function:
            return (Bound(member, owner),)
        return self._named(member) if member.is_class else self._module_value(member)

    def _query_method(self, owner: Query, name: str) -> Symbol | None:
        """A method the project adds to this model's manager or queryset."""
        if name in _RETURNS_QUERY | _RETURNS_INSTANCE | _RETURNS_PAIR | _RETURNS_NOTHING_USEFUL:
            return None
        for key in self.index.query_classes_of.get(owner.model, ()):
            module = self.project.module(key[0])
            for class_name, node in module.definitions.items():
                if node.start_byte == key[1] and node.type == "class_definition":
                    method = class_members(node).get(name)
                    if method is not None and method.type == "function_definition":
                        return Symbol(f"{module.name}.{class_name}.{name}", module, method)
        return None

    def _unknown_attribute(self, owner: Node, name: str, node: Node, access: Access) -> Types:
        """An attribute of something with no known type."""
        last = owner.child_by_field_name("attribute") if owner.type == "attribute" else owner
        guess = self.scanner.hint(text(last)) if last is not None else UNKNOWN
        guessed = [t for t in guess if isinstance(t, Instance)]
        for candidate in guessed:
            if self.index.field(candidate.model, name) or self.index.reverse(
                candidate.model, name, lookup=False
            ):
                return self._instance_member(candidate, name, node, access)
        is_call = (
            node.parent is not None
            and node.parent.parent is not None
            and (
                node.parent.parent.type == "call"
                and node.parent.parent.child_by_field_name("function") == node.parent
            )
        )
        display = re.fullmatch(r"get_(\w+)_display", name)
        if display is not None:
            name, is_call = display[1], False
        if not is_call:
            self._unknown_field(node, name, access, "attribute with a field's name")
        return UNKNOWN

    def _unknown_field(self, node: Node, name: str, access: Access, what: str) -> None:
        """A field's name used on something whose model is not known."""
        if name in self.index.field_names and not self.silent:
            field_name = name
            if name.endswith("_id") and not self._is_field(name):
                field_name = name[:-3]
            self._record(
                Reference(
                    location=Location(self.module.path, line(node)),
                    table=ANY_TABLE,
                    column=None,
                    access=access,
                    kind=ReferenceKind.ORM,
                    confidence=Confidence.LOW,
                    resolution=f"{what} on a value of unknown type",
                    symbol=".".join(self.symbols) or None,
                    field=field_name,
                )
            )

    def _is_foreign(self, node: Node) -> bool:
        """Whether a chain such as ``Thing.objects`` starts at a class or module that is known
        not to be a model of this project."""
        while node.type == "attribute":
            inner = node.child_by_field_name("object")
            if inner is None:
                return False
            node = inner
        return node.type == "identifier" and any(isinstance(t, Named) for t in self._quiet(node))

    def _unknown_query(self, node: Node, name: str, args: Arguments) -> None:
        """A query method called on something whose model is not known."""
        access = Access.WRITE if name in _WRITE_METHODS else Access.READ
        found: list[tuple[Node, str]] = []
        if name in _LOOKUP_METHODS | _WRITE_METHODS:
            for key, value in args.keyword.items():
                label = value.parent.child_by_field_name("name") if value.parent else None
                found.append((label or node, key))
        if name in _NAME_METHODS:
            for argument in args.positional:
                known = self.module.constants.string(argument)
                if known is not None:
                    found.append((argument, known.value))
        for source in args.splats:
            value = self._follow(source)
            pairs = children(value) if value.type == "dictionary" else []
            keys = [pair.child_by_field_name("key") for pair in pairs]
            for key_node in (*keys, *self._added_to(source)[0]):
                known = self.module.constants.string(key_node)
                if key_node is not None and known is not None:
                    found.append((key_node, known.value))
        for place, path in found:
            for part in path.lstrip("-+").split("__"):
                self._unknown_field(place, part, access, f"{name}() with a field's name")

    def _is_field(self, name: str) -> bool:
        return name in self.index.declared_names

    def _subscript(self, node: Node) -> Types:
        owners = self.visit(node.child_by_field_name("value"))
        keys = node.children_by_field_name("subscript")
        for key in keys:
            self.visit(key)
        result: list[Types] = []
        for owner in owners:
            if isinstance(owner, Row) and keys:
                self._row_key([owner], keys[0])
            elif isinstance(owner, Query) and any(key.type == "slice" for key in keys):
                result.append((owner,))
            elif isinstance(owner, Pair) and keys and keys[0].type == "integer":
                position = int(text(keys[0])) if text(keys[0]).isdigit() else len(owner.items)
                if position < len(owner.items):
                    result.append(owner.items[position])
            elif isinstance(owner, Many) and any(key.type == "slice" for key in keys):
                result.append((owner,))
            else:
                result.append(items((owner,)))
        return union(*result)

    def _row_key(self, rows: list[Row], key: Node) -> None:
        value = self.module.constants.string(key)
        for row in rows if value is not None else ():
            assert value is not None
            if self.index.field(row.model, value.value.split("__")[0]):
                self.context.append([(row.model, row.certainty, frozenset())])
                self._lookup_path(key, value.value, Access.READ, "key of a values() row")
                self.context.pop()

    def _meta_field(self, owner: Node, args: Arguments) -> None:
        """Model._meta.get_field("name")"""
        model = owner.child_by_field_name("object") if owner.type == "attribute" else None
        if model is None or not text(owner).endswith("._meta") or not args.positional:
            return
        known = self.module.constants.string(args.positional[0])
        if known is None:
            return
        for found in self._quiet(model):
            if isinstance(found, ModelClass | Instance):
                self.context.append([(found.model, found.certainty, frozenset())])
                self._lookup_path(args.positional[0], known.value, Access.READ, "_meta.get_field()")
                self.context.pop()

    def _conditional(self, node: Node) -> Types:
        parts = [self.visit(child) for child in children(node)]
        return union(parts[0], parts[2]) if len(parts) == 3 else UNKNOWN

    def _boolean(self, node: Node) -> Types:
        left = self.visit(node.child_by_field_name("left"))
        right = self.visit(node.child_by_field_name("right"))
        return union(left, right)

    def _binary(self, node: Node) -> Types:
        if self._sql_string(node):
            return UNKNOWN
        left = self.visit(node.child_by_field_name("left"))
        right = self.visit(node.child_by_field_name("right"))
        # Querysets combine with | and &, lists with +.
        return union(
            *(tuple(t for t in side if isinstance(t, Query | Many)) for side in (left, right))
        )

    def _walrus(self, node: Node) -> Types:
        types = self.visit(node.child_by_field_name("value"))
        name = node.child_by_field_name("name")
        if name is not None:
            self._bind(text(name), types or self.scanner.hint(text(name)))
        return types

    def _collection(self, node: Node) -> Types:
        return many(union(*(self.visit(child) for child in children(node))))

    def _tuple(self, node: Node) -> Types:
        parts = tuple(self.visit(child) for child in children(node))
        return (Pair(parts),) if any(parts) else UNKNOWN

    def _dictionary(self, node: Node) -> Types:
        found = []
        for child in children(node):
            if child.type == "pair":
                self.visit(child.child_by_field_name("key"))
                found.append(self.visit(child.child_by_field_name("value")))
            else:
                self.visit(child)
        return many(union(*found))

    def _comprehension(self, node: Node) -> Types:
        saved = self.scopes, self.branch
        self.scopes, self.branch = [*self.scopes, {}], 0
        body = node.child_by_field_name("body")
        for clause in children(node):
            if clause.type == "for_in_clause":
                iterable = self.visit(clause.child_by_field_name("right"))
                left = clause.child_by_field_name("left")
                if left is not None:
                    self._assign(left, items(iterable))
            elif clause.type == "if_clause":
                self.block(clause)
        if body is not None and body.type == "pair":
            self.visit(body.child_by_field_name("key"))
            result = self.visit(body.child_by_field_name("value"))
        else:
            result = self.visit(body)
        self.scopes, self.branch = saved
        return many(result)

    def _lambda(self, node: Node) -> Types:
        self.scopes.append({})
        parameters = node.child_by_field_name("parameters")
        for child in children(parameters) if parameters is not None else []:
            if child.type == "identifier":
                self.scopes[-1][text(child)] = self.scanner.hint(text(child))
        self.visit(node.child_by_field_name("body"))
        self.scopes.pop()
        return UNKNOWN

    def _pass_through(self, node: Node) -> Types:
        parts = [self.visit(child) for child in children(node)]
        return parts[0] if len(parts) == 1 else UNKNOWN

    def _string(self, node: Node) -> Types:
        if not self._sql_string(node):
            for child in node.named_children:
                if child.type == "interpolation":
                    self.visit(child.child_by_field_name("expression"))
        return UNKNOWN

    # Calls

    def _call(self, node: Node) -> Types:
        function = node.child_by_field_name("function")
        if function is None:
            return UNKNOWN
        args = arguments(node)
        name_node = (
            function.child_by_field_name("attribute") if function.type == "attribute" else function
        )
        name = text(name_node) if name_node is not None else ""

        if name in _EXECUTE and self._execute(node, args, name):
            return UNKNOWN
        if function.type == "attribute":
            owner_node = function.child_by_field_name("object")
            if name == "format" and owner_node is not None and self._sql_string(owner_node, True):
                self._visit_arguments(args)
                return UNKNOWN
            if name == "get_model":
                return self._get_model(node, args)
        is_sql = name in ("SQL", "RawSQL") and args.positional
        if is_sql and self._sql_string(args.positional[0], braces=True):
            return UNKNOWN

        if name in ("Q", "When") and self._is_django(function, name):
            return self._condition(node, args)
        if name in _EXPRESSIONS and self.context:
            return self._expression(node, name, args)
        if name in ("F", "Count", "Sum", "Avg", "Max", "Min") and self._is_django(function, name):
            for argument in args.positional[:1]:
                known = self.module.constants.string(argument)
                for part in known.value.split("__") if known is not None else ():
                    what = f"{name}() with a field's name"
                    self._unknown_field(argument, part, Access.READ, what)

        if function.type == "attribute":
            owner_node = function.child_by_field_name("object")
            owners = self.visit(owner_node) if owner_node is not None else UNKNOWN
            owners = self._plausible(owners, name)
            if args.positional or args.keyword or args.splats or name != "values":
                owners = self._as_query(owners, name)
            queries = [t for t in owners if isinstance(t, Query)]
            if queries and name_node is not None:
                return union(*(self._query_call(q, name, name_node, args) for q in queries))
            types = union(
                *(self._member_of(o, name, name_node or node, Access.READ) for o in owners)
            )
            for found in types:
                if isinstance(found, ModelClass) and name_node is not None:
                    self._model_reference(name_node, found, "model class")
            containers = [t for t in owners if isinstance(t, Many)]
            if containers and name in ("values", "get", "pop", "copy", "items", "popleft"):
                self._visit_arguments(args)
                inside = union(*(t.item for t in containers))
                if name == "items":
                    return many((Pair((UNKNOWN, inside)),))
                return inside if name in ("get", "pop", "popleft") else many(inside)
            instances = [t for t in owners if isinstance(t, Instance)]
            if instances and name in ("save", "asave", "refresh_from_db", "arefresh_from_db"):
                self._named_fields(instances, args, Access.WRITE if "save" in name else Access.READ)
            if name in _TOUCHES_ROW:
                for row in instances:
                    self._refer(
                        name_node or node, self.index.models[row.model], None, Access.WRITE,
                        row.certainty, "runs a query",
                    )  # fmt: skip
            if not owners and owner_node is not None and name_node is not None:
                types = self._unknown_attribute(owner_node, name, name_node, Access.READ)
                guess = [t for t in self.scanner.hint(text(owner_node)) if isinstance(t, Many)]
                if guess and name in _LOOKUP_METHODS | _NAME_METHODS:
                    # A plural variable that is filtered must be a queryset.
                    return union(
                        *(
                            self._query_call(Query(t.model, Certainty.GUESS), name, name_node, args)
                            for m in guess
                            for t in m.item
                            if isinstance(t, Instance)
                        )
                    )
                if not self._is_foreign(owner_node):
                    self._unknown_query(node, name, args)
            if name == "get_field" and owner_node is not None:
                self._meta_field(owner_node, args)
            rows = [t for t in owners if isinstance(t, Row)]
            if rows and name in ("get", "pop") and args.positional:
                self._row_key(rows, args.positional[0])
        else:
            types = self.visit(function)
        return self._apply(node, types, name, args)

    def _apply(self, node: Node, types: Types, name: str, args: Arguments) -> Types:
        """The result of calling something, with its arguments recorded."""
        classes = [t for t in types if isinstance(t, ModelClass)]
        if classes:
            with self._about(classes):
                for key in args.keyword:
                    self._keyword_field(node, key, Access.WRITE, "constructor argument")
                self._keyword_splats(node, "constructor", args, Access.WRITE)
                self._insert(node, classes, args)
            self._visit_arguments(args)
            return tuple(Instance(t.model, Certainty.EXACT) for t in classes)
        if name == "get_user_model" and self.index.user_model is not None:
            return (ModelClass(self.index.user_model, Certainty.INFERRED),)
        if name in ("get_object_or_404", "get_list_or_404", "aget_object_or_404"):
            return self._shortcut(node, name, args)
        if name in ("getattr", "setattr", "hasattr", "delattr") and len(args.positional) > 1:
            return self._dynamic_attribute(name, args)
        if name == "super" and self.classes:
            return self.classes[-1].instance

        given = [self.visit(argument) for argument in args.positional]
        for value in (*args.keyword.values(), *args.splats):
            self.visit(value)
        if name in _COPIES and given:
            return many(items(given[0])) or given[0]
        if name in ("next", "min", "max") and given:
            return items(given[0])
        if name == "enumerate" and given:
            return many((Pair((UNKNOWN, items(given[0]))),))
        if name == "zip":
            return many((Pair(tuple(items(g) for g in given)),))
        if name == "cast" and args.positional:
            return self.annotation(args.positional[0])
        if name == "values" and not given and types == UNKNOWN:
            return UNKNOWN

        result: list[Types] = []
        for called in types:
            if isinstance(called, Bound):
                result.append(self.scanner.returns(called.symbol, called.owner, self.depth))
            elif isinstance(called, Named) and called.symbol.is_function:
                result.append(self.scanner.returns(called.symbol, None, self.depth))
            elif isinstance(called, Named) and called.symbol.is_class:
                used_by = self.index.query_classes.get(called.symbol.key, set())
                if used_by:
                    result.append(tuple(Query(key) for key in sorted(used_by)[:4]))
                else:
                    result.append((Object(called.symbol),))
        return union(*result)

    def _visit_arguments(self, args: Arguments) -> None:
        for value in (*args.positional, *args.keyword.values(), *args.splats):
            self.visit(value)

    @contextmanager
    def _about(self, classes: Iterable[ModelClass | Instance | Query]) -> Iterator[None]:
        """Bare field names inside refer to these models."""
        self.context.append(
            [
                (c.model, c.certainty, c.extra if isinstance(c, Query) else frozenset())
                for c in classes
            ]
        )
        try:
            yield
        finally:
            self.context.pop()

    def _query_call(self, query: Query, name: str, node: Node, args: Arguments) -> Types:
        method = self._query_method(query, name)
        if method is not None:
            self._mention(node, (Bound(method, query),))
            self._visit_arguments(args)
            result = self.scanner.returns(method, query, self.depth)
            # Most custom queryset methods end in a filter.
            return result or (Query(query.model, min(query.certainty, Certainty.INFERRED)),)

        if name in _RUNS_QUERY:
            self._refer(
                node, self.index.models[query.model], None, Access.READ, query.certainty,
                "runs a query",
            )  # fmt: skip
        extra = query.extra
        if name in ("annotate", "alias", "aggregate"):
            extra = extra | set(args.keyword)
            extra |= {_annotation_name(a) for a in args.positional}
        with self._about([replace(query, extra=extra)]):
            if name in _LOOKUP_METHODS:
                self._keyword_lookups(node, args, Access.READ, skip={"defaults", "create_defaults"})
            elif name in _WRITE_METHODS:
                self._keyword_lookups(node, args, Access.WRITE)
            if name in _NAME_METHODS:
                for argument in (*args.positional, *args.splats):
                    self._field_names(argument, f"{name}() argument", missing=True)
            # In the order they are written, because the first of two equal finds is kept.
            for key in [k for k in args.keyword if k in _NAME_KEYWORDS]:
                written = key != "field_name"
                self._field_names(
                    args.keyword[key], f"{key} argument", Access.WRITE if written else Access.READ
                )
            if name in _CREATES:
                self._insert(node, [query], args)
            if name in ("bulk_update", "abulk_update") and len(args.positional) > 1:
                self._field_names(args.positional[1], "bulk_update() field", Access.WRITE)
            if name in _LOOKUP_METHODS | _WRITE_METHODS:
                written = name in _WRITE_METHODS
                self._keyword_splats(node, name, args, Access.WRITE if written else Access.READ)
            if name == "extra":
                self._cannot(node, "extra() holds raw SQL", name)
            self._visit_arguments(args)

        if name in ("values", "values_list"):
            rows: Literal["dict", "tuple"] = "dict" if name == "values" else "tuple"
            return (replace(query, extra=extra, rows=rows),)
        if name in _RETURNS_QUERY:
            return (replace(query, extra=extra),)
        if name in _RETURNS_INSTANCE:
            return row_of(query)
        if name in _RETURNS_PAIR:
            return (Pair(((Instance(query.model, query.certainty),), UNKNOWN)),)
        if name in ("bulk_create", "abulk_create", "iterator", "in_bulk", "raw", "aiterator"):
            return (Many((Instance(query.model, query.certainty),)),)
        if name in _RETURNS_NOTHING_USEFUL:
            return UNKNOWN
        return (replace(query, certainty=Certainty.GUESS, extra=extra),)

    def _insert(self, node: Node, owners: Iterable[ModelClass | Query], args: Arguments) -> None:
        if self.silent:
            return
        for owner in owners:
            named = [self.index.field(owner.model, key) for key in args.keyword]
            columns = tuple(f[1].column for f in named if f is not None and f[1].column)
            for model in self.index.concrete(owner.model):
                self._record(
                    Reference(
                        location=Location(self.module.path, line(node)),
                        table=model.table,
                        column=None,
                        access=Access.WRITE,
                        kind=ReferenceKind.ORM,
                        confidence=_CONFIDENCE[owner.certainty],
                        resolution="creates a row",
                        symbol=".".join(self.symbols) or None,
                        model=f"{model.key[0]}.{model.name}",
                        inserts=columns,
                    )
                )

    def _keyword_lookups(
        self,
        node: Node,
        args: Arguments,
        access: Access,
        skip: frozenset[str] | set[str] = frozenset(),
    ) -> None:
        for key, value in args.keyword.items():
            if key not in skip:
                label = value.parent.child_by_field_name("name") if value.parent else None
                self._lookup_path(label or node, key, access, "keyword argument", missing=True)

    def _keyword_splats(self, node: Node, name: str, args: Arguments, access: Access) -> None:
        """filter(**{"total": 1})"""
        for source in args.splats:
            value = self._follow(source)
            keys = [pair.child_by_field_name("key") for pair in children(value)]
            added, all_known = self._added_to(source)
            if value.type != "dictionary" or not all(keys) or not all_known:
                self._cannot(node, f"{name}() takes field names from a variable", name)
            if value.type != "dictionary":
                keys = []
            for key in (*keys, *added):
                if key is not None:
                    self._field_names(key, "keyword argument", access, missing=True)

    def _added_to(self, node: Node) -> tuple[list[Node], bool]:
        """What is put into a list or dictionary after it is created.

        The second value is false if something else may have been added as well.
        """
        if node.type != "identifier":
            return [], True
        name, scope = text(node), node
        while scope.parent is not None and scope.type != "function_definition":
            scope = scope.parent
        given = scope.child_by_field_name("parameters")
        all_known = given is None or not any(
            part.type == "identifier" and text(part) == name for part in walk(given)
        )
        added: list[Node] = []
        for part in walk(scope):
            if part.type != "identifier" or text(part) != name or part.parent is None:
                continue
            parent, around = part.parent, part.parent.parent
            if parent.type == "subscript" and around is not None:
                key = parent.child_by_field_name("subscript")
                stored = around.type in ("assignment", "augmented_assignment")
                if stored and around.child_by_field_name("left") == parent and key is not None:
                    added.append(key)
            elif parent.type == "attribute" and around is not None and around.type == "call":
                if parent.child_by_field_name("object") != part:
                    continue
                method, args = _last_name(parent), arguments(around)
                if method in ("append", "add", "setdefault"):
                    added += args.positional[:1]
                elif method == "insert":
                    added += args.positional[1:2]
                elif method in ("update", "extend"):
                    literal = [a for a in args.positional if a.type in _LITERALS]
                    added += literal
                    if len(literal) < len(args.positional) or args.keyword or args.has_splat:
                        all_known = False
            elif (
                # A function that is given the variable can add to it.
                parent.type == "argument_list"
                and part != node
                and _called(around) not in _ONLY_READS
            ):
                all_known = False
        return added, all_known

    def _keyword_field(self, node: Node, key: str, access: Access, resolution: str) -> None:
        value = arguments(node).keyword[key]
        label = value.parent.child_by_field_name("name") if value.parent else None
        self._lookup_path(label or node, key, access, resolution)

    def _named_fields(self, owners: list[Instance], args: Arguments, access: Access) -> None:
        with self._about(owners):
            for key in ("update_fields", "fields"):
                if key in args.keyword:
                    self._field_names(args.keyword[key], f"{key} argument", access)

    def _condition(self, node: Node, args: Arguments) -> Types:
        """Q(...) and When(...), whose keywords are lookups on the surrounding query."""
        later, all_known = ([], True) if self.context else self._later_queries(node)
        for key, value in args.keyword.items():
            if key in ("then", "_connector", "_negated"):
                continue
            label = value.parent.child_by_field_name("name") if value.parent else None
            if label is None:
                continue
            fits = [entry for entry in later if self._resolves(entry[0], key)]
            if not self.context and not (fits and all_known):
                self._loose_lookup(label, key)
            if self.context or fits:
                if fits:
                    self.context.append(fits)
                self._lookup_path(label, key, Access.READ, "Q() condition", missing=True)
                if fits:
                    self.context.pop()
        if args.has_splat:
            self._cannot(
                node,
                "Q() takes field names from a variable",
                "Q",
            )
        self._visit_arguments(args)
        return UNKNOWN

    def _later_queries(
        self, node: Node
    ) -> tuple[list[tuple[ModelKey, Certainty, frozenset[str]]], bool]:
        """The models queried with the variable that a condition is stored in.

        The second value is false if the variable may reach other queries as well.
        """
        statement: Node | None = node
        while statement is not None and statement.type not in (
            "assignment", "augmented_assignment", "block", "module",
        ):  # fmt: skip
            statement = statement.parent
        left = statement.child_by_field_name("left") if statement is not None else None
        if statement is None or left is None or left.type != "identifier":
            return [], False
        # The query can contain the statement itself, as in rows = rows.filter(Q(...)).
        if statement.id in self._following:
            return [], False
        name, scope = text(left), statement
        while scope.parent is not None and scope.type != "function_definition":
            scope = scope.parent
        # Other files can import what a module defines.
        all_known = scope.type == "function_definition"
        models: dict[ModelKey, None] = {}
        self._following.add(statement.id)
        for part in walk(scope):
            if part.type != "identifier" or text(part) != name or _is_label(part):
                continue
            owner = _condition_goes_to(part, name)
            if owner is None:
                continue
            types = self._quiet(owner) if owner is not part else UNKNOWN
            models |= {t.model: None for t in types if isinstance(t, Query)}
            if not types or not all(isinstance(t, Query) for t in types):
                all_known = False
        self._following.discard(statement.id)
        return [(model, Certainty.INFERRED, frozenset()) for model in models], all_known

    def _loose_lookup(self, node: Node, path: str) -> None:
        """A Q object built away from its query: try the models this file mentions."""
        source = self.project.files[self.module.path]
        fits = [
            model
            for model in self.index.models.values()
            if not model.abstract
            and self._resolves(model.key, path)
            and model.name.encode() in source
        ]
        if not fits:
            self._cannot(node, f"no model in this file has the lookup {path}", "Q")
            return
        certainty = Certainty.GUESS
        for model in fits:
            self.context.append([(model.key, certainty, frozenset())])
            self._lookup_path(node, path, Access.READ, "Q() condition built outside a query")
            self.context.pop()

    def _resolves(self, key: ModelKey, path: str) -> bool:
        first = path.split("__")[0]
        return (
            self.index.field(key, first) is not None
            or self.index.reverse(key, first, lookup=True) is not None
        )

    def _expression(self, node: Node, name: str, args: Arguments) -> Types:
        context = self.context
        if name == "OuterRef":
            # Refers to the query outside the current one.
            if len(self.context) < 2:
                for argument in args.positional:
                    value = self.module.constants.string(argument)
                    if value is not None and value.value != "pk":
                        self._loose_lookup(argument, value.value)
                return UNKNOWN
            self.context = self.context[:-1]
        given = args.positional[:1] if name in _FIRST_ONLY else args.positional
        for argument in given:
            self._field_names(argument, f"{name}() argument", missing=name == "F")
        for key in (
            "fields",
            "expression",
            "opclasses",
            "ordering",
            "order_by",
            "include",
            "partition_by",
        ):
            if key in args.keyword and key != "opclasses":
                self._field_names(args.keyword[key], f"{name}() argument")
        self._visit_arguments(args)
        self.context = context
        return UNKNOWN

    def _shortcut(self, node: Node, name: str, args: Arguments) -> Types:
        first = args.positional[0] if args.positional else None
        found = [t for t in self.visit(first) if isinstance(t, ModelClass | Query)]
        with self._about(found):
            if found:
                self._keyword_lookups(node, args, Access.READ)
            for value in (*args.positional[1:], *args.keyword.values(), *args.splats):
                self.visit(value)
        result: Types = tuple(Instance(t.model, t.certainty) for t in found)
        return many(result) if "list" in name else result

    def _dynamic_attribute(self, name: str, args: Arguments) -> Types:
        owners = self.visit(args.positional[0])
        for argument in args.positional[1:]:
            self.visit(argument)
        value = self.module.constants.string(args.positional[1])
        instances = [t for t in owners if isinstance(t, Instance)]
        if value is not None and not owners:
            access = Access.WRITE if name in ("setattr", "delattr") else Access.READ
            what = f"{name}() with a field's name"
            self._unknown_field(args.positional[1], value.value, access, what)
        if value is None:
            if instances:
                self._cannot(args.positional[1], f"{name}() uses a computed attribute name", name)
            return UNKNOWN
        access = Access.WRITE if name in ("setattr", "delattr") else Access.READ
        return union(
            *(self._instance_member(t, value.value, args.positional[1], access) for t in instances)
        )

    def _get_model(self, node: Node, args: Arguments) -> Types:
        values = [self.module.constants.string(n) for n in args.positional]
        self._visit_arguments(args)
        label = ".".join(v.value for v in values if v is not None)
        model = self.index.named(label) if label and all(values) else None
        if model is None:
            return UNKNOWN
        found = ModelClass(model.key)
        self._model_reference(args.positional[-1], found, "model looked up by name")
        return (found,)

    # Field names

    def _field_names(
        self,
        node: Node,
        resolution: str,
        access: Access = Access.READ,
        *,
        missing: bool = False,
    ) -> None:
        """Strings that name fields, alone or inside lists, tuples and dictionaries."""
        node = self.module.constants.resolve(node)
        imported = self._imported_strings(node)
        local = self._follow(node)
        if imported is not None:
            for name, place in imported:
                self._lookup_path(node, name, access, resolution, missing=missing)
                # The list is what has to change, so it is reported as well.
                self.place = place
                self._lookup_path(node, name, access, resolution)
                self.place = None
        elif local is not node and local.type in _LITERALS and local.id not in self._following:
            self._following.add(local.id)
            added, all_known = self._added_to(node)
            for part in (local, *added):
                self._field_names(part, resolution, access, missing=missing)
            if not all_known:
                self._cannot(node, "field name is computed", "lookup")
            self._following.discard(local.id)
        elif node.type in ("string", "concatenated_string"):
            value = self.module.constants.string(node)
            if value is not None:
                self._lookup_path(node, value.value, access, resolution, missing=missing)
            elif missing:
                self._cannot(node, "field name is computed", "lookup")
        elif node.type in ("list", "tuple", "set", "parenthesized_expression", "list_splat"):
            for child in children(node):
                self._field_names(child, resolution, access, missing=missing)
        elif node.type == "conditional_expression":
            for child in (node.named_children[0], node.named_children[-1]):
                self._field_names(child, resolution, access, missing=missing)
        elif node.type == "dictionary":
            for pair in children(node):
                key = pair.child_by_field_name("key")
                if key is not None:
                    self._field_names(key, resolution, access)
                elif missing:
                    self._cannot(node, "field name is computed", "lookup")
        elif missing and node.type in ("identifier", "attribute", "subscript"):
            if not self._quiet(node):
                self._cannot(node, "field name is computed", "lookup")
        elif node.type == "binary_operator":
            for side in ("left", "right"):
                operand = node.child_by_field_name(side)
                if operand is not None:
                    self._field_names(operand, resolution, access)

    def _lookup_path(
        self, node: Node, path: str, access: Access, resolution: str, *, missing: bool = False
    ) -> None:
        """A name such as ``order__customer__email``, recorded at every step."""
        if not self.context:
            return
        parts = path.lstrip("-+^=@$").replace(".", "__").split("__")
        if not parts[0] or (parts[0] in ("?", "pk", "*") and len(parts) == 1):
            return
        matched = False
        candidates = self.context[-1]
        for start, certainty, extra in candidates:
            if parts[0] in extra:
                matched = True
                continue
            if len(candidates) > 1:
                certainty = Certainty.GUESS
            current: ModelKey | None = start
            for position, part in enumerate(parts):
                if current is None:
                    break
                found = self.index.field(current, part)
                if found is not None:
                    matched = True
                    model, item = found
                    last = position == len(parts) - 1
                    self._refer(
                        node, model, item, access if last else Access.READ, certainty, resolution
                    )
                    current = item.target_model if part == item.name else None
                    continue
                reverse = self.index.reverse(current, part, lookup=True)
                if reverse is None and access is Access.READ:
                    reverse = self.index.reverse(current, part, lookup=False)
                if reverse is None:
                    if part == "pk" or (position == 0 and self.index.models[current].open_ended):
                        matched = True
                    break
                matched = True
                current, item = reverse
                self._refer(
                    node, self.index.models[current], item, Access.READ, certainty,
                    f"{resolution}, across a reverse relation",
                )  # fmt: skip
        if not matched and missing and candidates and parts[0] != "id":
            names = ", ".join(self.index.models[key].name for key, _, _ in candidates)
            self._cannot(node, f"{names} has no field {parts[0]}", "lookup")

    # SQL

    def _imported_strings(self, node: Node) -> list[tuple[str, Location]] | None:
        """What a constant from another module holds, if it is a string or a list of them."""
        if node.type not in ("identifier", "attribute") or not self.scanner.features.constants:
            return None
        name = text(node)
        if not re.fullmatch(r"[\w.]+", name) or self._lookup(name.partition(".")[0]) is not None:
            return None
        symbol = self.project.resolve(self.module, name)
        if symbol is None or symbol.module in (None, self.module) or symbol.node is None:
            return None
        if symbol.node.type != "assignment" or symbol.module is None:
            return None
        constants = symbol.module.constants
        value = constants.value(symbol.name.rpartition(".")[2])
        if value is None:
            return None
        parts = children(value) if value.type in ("list", "tuple", "set") else [value]
        path = symbol.module.path
        found = [(constants.string(part), Location(path, line(part))) for part in parts]
        known = [(item.value, place) for item, place in found if item is not None]
        return known if len(known) == len(found) else None

    def _execute(self, node: Node, args: Arguments, name: str) -> bool:
        """A call that runs SQL. False if this is some other method of the same name."""
        if not args.positional and "sql" not in args.keyword and "query" not in args.keyword:
            return False
        position = 1 if name in ("execute_values", "execute_batch") else 0
        sql = args.get(position, "sql") or args.keyword.get("query")
        if sql is None:
            return False
        function = node.child_by_field_name("function")
        owner = function.child_by_field_name("object") if function is not None else None
        runs_sql = (name != "execute" and name != "aexecute") or (
            owner is not None
            and (
                re.search(r"cursor|conn|\bcur\b|schema_editor|session", text(owner)) is not None
                or self._is_cursor(owner)
            )
        )
        resolved = self._follow(sql)
        if self._sql_string(resolved, braces=resolved.type == "call", required=bool(runs_sql)):
            if owner is not None:
                self.visit(owner)
            for value in (*args.positional, *args.keyword.values()):
                if value != sql:
                    self.visit(value)
            return name != "raw"
        built = resolved.type == "call" and re.match(r"(?:\w+\.)?SQL\(", text(resolved))
        # A string defined in another module is read, and reported, over there.
        if runs_sql and not built and self._imported_strings(resolved) is None:
            self._cannot(sql, "SQL text is computed", name)
        return False

    def _is_cursor(self, node: Node) -> bool:
        """Whether a name is ever bound to a cursor in this file."""
        name = re.escape(text(node).encode())
        source = self.project.files[self.module.path]
        opened = rb"cursor\([^)\n]*\)\s+as\s+" + name + rb"\b"
        assigned = rb"\b" + name + rb"\s*=\s*[\w.]+\.cursor\("
        return node.type == "identifier" and bool(re.search(opened + rb"|" + assigned, source))

    def _follow(self, node: Node) -> Node:
        """The value of a variable assigned once in the enclosing function."""
        if node.type != "identifier" or not self.scanner.features.constants:
            return node
        name = text(node)
        function = node.parent
        while function is not None and function.type != "function_definition":
            function = function.parent
        if function is not None:
            values = []
            for candidate in walk(function):
                if candidate.type in ("assignment", "augmented_assignment"):
                    left = candidate.child_by_field_name("left")
                    right = candidate.child_by_field_name("right")
                    if left is not None and right is not None and text(left) == name:
                        values.append(right)
            if len(values) == 1:
                return values[0]
            if values:
                return node
        return self.module.constants.resolve(node)

    def _sql_string(self, node: Node, braces: bool = False, required: bool = False) -> bool:
        """Scan a string if it holds SQL. ``required`` means it must, so failures are reported."""
        if node.type == "call":
            inner = arguments(node).positional
            function = node.child_by_field_name("function")
            if function is not None and function.type == "attribute":
                owner = function.child_by_field_name("object")
                if text(function).endswith(".format") and owner is not None:
                    return self._sql_string(owner, True, required)
            return (
                bool(inner)
                and "SQL" in text(node)[:12]
                and self._sql_string(inner[0], True, required)
            )
        if node.type not in ("string", "concatenated_string", "binary_operator"):
            return False
        if node.type == "string" and not _MAY_BE_SQL.search(node.text or b""):
            return False
        found = template(self.module.constants, node, braces=braces)
        if found is None or not _SQL_TEXT.match(found.value):
            return False
        if self.silent:
            return True
        scan = scan_sql(
            found.value,
            self.module.path,
            self.scanner.database,
            line_of=found.line_of,
            symbol=".".join(self.symbols) or None,
            aliases=self.scanner.features.aliases,
        )
        known = any(r.table in self.scanner.database.tables for r in scan.references)
        if not required and not known and not re.match(r"\s*[A-Z]{4}", found.value):
            # Prose can start like SQL. Only a string that is executed has to parse.
            return False
        for reference in scan.references:
            if PLACEHOLDER in (reference.table, reference.column):
                continue
            model = self.index.by_table.get(reference.table)
            item = None
            if model is not None:
                item = next(
                    (f for f in model.fields.values() if f.column and f.column == reference.column),
                    None,
                )
            self._record(
                replace(
                    reference,
                    confidence=Confidence.LOW if found.dynamic else reference.confidence,
                    model=f"{model.key[0]}.{model.name}" if model is not None else None,
                    field=item.name if item is not None else None,
                )
            )
        for problem in scan.unresolved:
            if PLACEHOLDER not in problem.reason:
                self._unresolved[problem.location, problem.reason] = problem
        if found.dynamic:
            self._cannot(node, "part of the SQL text is computed", "sql")
        self._visit_inserted(node)
        return True

    def _visit_inserted(self, node: Node) -> None:
        """Expressions put into the text of a query are ordinary code."""
        if node.type == "string":
            for child in node.named_children:
                if child.type == "interpolation":
                    self.visit(child.child_by_field_name("expression"))
        elif node.type == "concatenated_string":
            for child in children(node):
                self._visit_inserted(child)
        elif node.type == "binary_operator":
            for side in ("left", "right"):
                operand = node.child_by_field_name(side)
                if operand is not None and operand.type in (
                    "string",
                    "concatenated_string",
                    "binary_operator",
                ):
                    self._visit_inserted(operand)
                else:
                    self.visit(operand)

    # Annotations

    def _visit_annotation(self, node: Node | None) -> None:
        """Record the models an annotation names."""
        if node is None or self.silent:
            return
        for part in walk(node):
            if part.type == "string":
                value = self.module.constants.string(part)
                names = re.findall(r"[\w.]+", value.value) if value is not None else []
            elif part.type in ("identifier", "attribute") and (
                part.parent is None or part.parent.type != "attribute"
            ):
                names = [text(part)]
            else:
                continue
            for name in names:
                for found in self._annotation_name(name):
                    if isinstance(found, ModelClass):
                        self._model_reference(part, found, "type annotation")

    def _annotation_name(self, name: str) -> Types:
        first, _, rest = name.partition(".")
        local = self._lookup(first)
        if local is None:
            return self._resolve(name)
        for part in rest.split(".") if rest else []:
            local = union(
                *(
                    self._named(self.project.attribute(t.symbol, part))
                    for t in local
                    if isinstance(t, Named)
                )
            )
        return local

    def annotation(self, node: Node | None) -> Types:
        """The type of a value annotated with ``node``."""
        if node is None or not self.scanner.features.types:
            return UNKNOWN
        if node.type == "type" and len(children(node)) == 1:
            return self.annotation(children(node)[0])
        if node.type == "string":
            value = self.module.constants.string(node)
            if value is None:
                return UNKNOWN
            inner = children(parse_python(value.value.encode()))
            statement = children(inner[0]) if inner else []
            return self.annotation(statement[0]) if statement else UNKNOWN
        if node.type == "binary_operator":
            return union(
                self.annotation(node.child_by_field_name("left")),
                self.annotation(node.child_by_field_name("right")),
            )
        if node.type in ("subscript", "generic_type"):
            if node.type == "subscript":
                head = node.child_by_field_name("value")
                inside = node.children_by_field_name("subscript")
            else:
                head = children(node)[0]
                parameters = children(node)[1] if len(children(node)) > 1 else None
                inside = children(parameters) if parameters is not None else []
            name = text(head).rpartition(".")[2] if head is not None else ""
            given = [self.annotation(part) for part in inside]
            if not given:
                return UNKNOWN
            if name in _QUERY_ANNOTATIONS or name.endswith("QuerySet"):
                return tuple(Query(t.model) for t in given[0] if isinstance(t, Instance))
            if name in _LIST_ANNOTATIONS:
                return many(given[0])
            if name in ("dict", "Dict", "Mapping", "defaultdict", "DefaultDict", "OrderedDict"):
                return many(given[-1])
            if name in ("tuple", "Tuple"):
                if len(inside) == 2 and text(inside[1]) == "...":
                    return many(given[0])
                return (Pair(tuple(given)),) if any(given) else UNKNOWN
            if name in ("type", "Type"):
                return tuple(
                    ModelClass(t.model, Certainty.INFERRED)
                    for t in given[0]
                    if isinstance(t, Instance)
                )
            if name in _WRAPPERS:
                return given[-1] if name == "Coroutine" else union(*given)
            return UNKNOWN
        if node.type in ("identifier", "attribute"):
            if text(node) in _BUILTINS:
                return (Object(Symbol(text(node))),)
            result: list[Type] = []
            for found in self._annotation_name(text(node)):
                if isinstance(found, ModelClass):
                    result.append(Instance(found.model))
                elif isinstance(found, Named) and found.symbol.node is None:
                    # Known to be something else, which rules out guessing from the name.
                    if found.symbol.name.rpartition(".")[2] not in ("Any", "object", "TypeVar"):
                        result.append(Object(found.symbol))
                elif isinstance(found, Named) and found.symbol.is_class:
                    used_by = self.index.query_classes.get(found.symbol.key)
                    if used_by:
                        result += [Query(key) for key in sorted(used_by)[:4]]
                    else:
                        result.append(Object(found.symbol))
                elif isinstance(found, Instance | Query | Many):
                    # An alias such as Users = list[User].
                    result.append(found)
            return tuple(
                r for r in result if not (isinstance(r, Object) and r.symbol.name == "None")
            )
        return UNKNOWN

    def _is_django(self, function: Node, name: str) -> bool:
        symbol = self.project.resolve(self.module, text(function))
        local = self._lookup(name)
        if local is not None:
            return any(isinstance(t, Named) and "django" in t.symbol.name for t in local)
        return symbol is None or symbol.node is None


def _expressions(node: Node) -> tuple[int, ...]:
    """Where the attribute chain or call that a node belongs to starts.

    ``total`` in ``Order.objects.filter(Q(total=1))`` belongs to the chain starting at ``Order``.
    """
    parent = node.parent
    if parent is not None and parent.type == "attribute" and _is_label(node):
        return (parent.start_byte,)
    starts = [node.start_byte]
    if node.type == "attribute":
        return tuple(starts)
    while node.parent is not None and node.parent.type not in ("block", "module"):
        node = node.parent
        if node.type != "call":
            continue
        starts.append(node.start_byte)
        # Q(), F() and Sum() are only parts of the query around them.
        if not _called(node).rpartition(".")[2][:1].isupper():
            break
    return tuple(starts)


def _called(call: Node | None) -> str:
    function = call.child_by_field_name("function") if call is not None else None
    return text(function) if function is not None else ""


def _last_name(attribute: Node) -> str:
    name = attribute.child_by_field_name("attribute")
    return text(name) if name is not None else ""


def _is_label(node: Node) -> bool:
    """Whether an identifier is an attribute or keyword name, not a variable."""
    parent = node.parent
    if parent is None:
        return False
    field = {"attribute": "attribute", "keyword_argument": "name"}.get(parent.type)
    return field is not None and parent.child_by_field_name(field) == node


def _condition_goes_to(use: Node, name: str) -> Node | None:
    """The queryset that a stored condition is passed to.

    None if this use passes it nowhere, and the use itself if it cannot be told.
    """
    node = use
    while node.parent is not None:
        node = node.parent
        if node.type in (
            "binary_operator", "unary_operator", "parenthesized_expression", "argument_list",
        ):  # fmt: skip
            continue
        if node.type in ("assignment", "augmented_assignment"):
            left = node.child_by_field_name("left")
            return None if left is not None and text(left) == name else use
        if node.type in ("if_statement", "not_operator"):
            return None
        function = node.child_by_field_name("function") if node.type == "call" else None
        if function is None:
            return use
        # reduce() is the usual way to join many conditions.
        if text(function).rpartition(".")[2] in ("Q", "reduce"):
            continue
        method = function.child_by_field_name("attribute")
        if method is None or text(method) not in _LOOKUP_METHODS:
            return use
        return function.child_by_field_name("object")
    return use


def _names_exception(node: Node) -> bool:
    """Whether this is the model in ``Model.DoesNotExist``, which needs no table."""
    for _ in range(2):
        if node.parent is None or node.parent.type != "attribute":
            return False
        node = node.parent
        name = node.child_by_field_name("attribute")
        if name is not None and text(name) in ("DoesNotExist", "MultipleObjectsReturned"):
            return True
    return False


def _identity(owner: Type | None) -> object:
    """What an answer about ``owner`` may depend on, including how sure its type is."""
    if isinstance(owner, Object | Named | Bound):
        return type(owner).__name__, owner.symbol.name, owner.symbol.key
    return owner


def _how(owner: Instance, what: str) -> str:
    source = {
        Certainty.GUESS: "of a variable named after the model",
        Certainty.INFERRED: "of a value inferred to be the model",
        Certainty.EXACT: "of the model",
    }
    return f"{what} {source[owner.certainty]}"


def _fieldset_fields(node: Node) -> list[Node]:
    """The lists of fields in admin fieldsets, without the section titles and descriptions."""
    found = []
    for pair in walk(node):
        key, value = pair.child_by_field_name("key"), pair.child_by_field_name("value")
        if pair.type == "pair" and key is not None and value is not None:
            found += [value] if text(key).strip("'\"") == "fields" else []
    return found


def _is_nested(node: Node) -> bool:
    """Whether a function is defined inside another function, rather than a class or module."""
    parent = node.parent
    while parent is not None and parent.type not in ("function_definition", "class_definition"):
        parent = parent.parent
    return parent is not None and parent.type == "function_definition"


def _gets_fixtures(node: Node, parameter: Node) -> bool:
    if parameter.parent is not None and parameter.parent.type == "default_parameter":
        return False
    name = node.child_by_field_name("name")
    if name is not None and text(name).startswith("test"):
        return True
    parent = node.parent
    return parent is not None and any(
        child.type == "decorator" and "fixture" in text(child) for child in parent.named_children
    )


def _is_property(node: Node) -> bool:
    parent = node.parent
    if parent is None or parent.type != "decorated_definition":
        return False
    return any(
        "property" in text(child) for child in parent.named_children if child.type == "decorator"
    )


def _annotation_name(node: Node) -> str:
    """The name Django gives an unnamed aggregate: Count("lines") becomes lines__count."""
    match = re.fullmatch(r"(?:\w+\.)?(\w+)\(\s*['\"](\w+)['\"].*\)", text(node), re.DOTALL)
    return f"{match[2]}__{match[1].lower()}".split("__")[0] if match is not None else ""


def _words(node: Node) -> list[str]:
    return re.findall(r"\w+", text(node))


def _singular(name: str) -> list[str]:
    options = []
    if name.endswith("ies"):
        options.append(f"{name[:-3]}y")
    if name.endswith("es"):
        options.append(name[:-2])
    if name.endswith("s"):
        options.append(name[:-1])
    return options


def snake_case(name: str) -> str:
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", "_", name).lower()


_VISITORS = {
    "import_statement": _Visitor._import,
    "import_from_statement": _Visitor._import,
    "function_definition": _Visitor._function,
    "class_definition": _Visitor._class,
    "assignment": _Visitor._assignment,
    "augmented_assignment": _Visitor._augmented,
    "for_statement": _Visitor._for,
    "if_statement": _Visitor._if,
    "with_statement": _Visitor._with,
    "return_statement": _Visitor._return,
    "yield": _Visitor._yield,
    "identifier": _Visitor._identifier,
    "attribute": _Visitor._attribute,
    "subscript": _Visitor._subscript,
    "conditional_expression": _Visitor._conditional,
    "boolean_operator": _Visitor._boolean,
    "binary_operator": _Visitor._binary,
    "named_expression": _Visitor._walrus,
    "list": _Visitor._collection,
    "set": _Visitor._collection,
    "tuple": _Visitor._tuple,
    "dictionary": _Visitor._dictionary,
    "list_comprehension": _Visitor._comprehension,
    "set_comprehension": _Visitor._comprehension,
    "dictionary_comprehension": _Visitor._comprehension,
    "generator_expression": _Visitor._comprehension,
    "lambda": _Visitor._lambda,
    "parenthesized_expression": _Visitor._pass_through,
    "await": _Visitor._pass_through,
    "string": _Visitor._string,
    "concatenated_string": _Visitor._string,
    "call": _Visitor._call,
}
