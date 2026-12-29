"""Modules, imports and names across a Python project, read lazily and never imported."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from tree_sitter import Node

from migrascope.core.features import ALL_FEATURES, Features
from migrascope.migrations.python_source import Constants, children, parse_python, text
from migrascope.scanners.watch import Recorder, Watched


# Compared by identity, so symbols that point here can be dictionary keys.
@dataclass(slots=True, eq=False)
class Module:
    path: str
    name: str
    root: Node
    # Imported names, as absolute dotted paths.
    imports: dict[str, str] = field(default_factory=dict)
    # Modules imported with *.
    stars: list[str] = field(default_factory=list)
    # Classes, functions and variables defined at the top level.
    definitions: dict[str, Node] = field(default_factory=dict)
    follow_constants: bool = True
    _constants: Constants | None = None

    @property
    def constants(self) -> Constants:
        if self._constants is None:
            self._constants = Constants(self.root, follow_names=self.follow_constants)
        return self._constants

    @property
    def package(self) -> str:
        is_package = PurePosixPath(self.path).name == "__init__.py"
        return self.name if is_package else self.name.rpartition(".")[0]


@dataclass(frozen=True, slots=True)
class Symbol:
    """What a dotted name refers to.

    ``node`` is None for modules, and for anything outside the project.
    """

    name: str
    module: Module | None = None
    node: Node | None = None

    @property
    def is_class(self) -> bool:
        return self.node is not None and self.node.type == "class_definition"

    @property
    def is_function(self) -> bool:
        return self.node is not None and self.node.type == "function_definition"

    @property
    def key(self) -> tuple[str, int]:
        assert self.module is not None and self.node is not None
        return self.module.path, self.node.start_byte


class Project:
    def __init__(self, files: Mapping[str, bytes], features: Features = ALL_FEATURES) -> None:
        self.recorder = Recorder()
        self.files: Mapping[str, bytes] = Watched("file", self.recorder, files)
        self.features = features
        self._packages = {
            path.removesuffix("/__init__.py") for path in files if path.endswith("/__init__.py")
        }
        # The part of a module's name that comes from its directory.
        self._prefixes: dict[str, str] = {}
        paths: dict[str, str] = {}
        for path in sorted(files):
            if path.endswith(".py"):
                paths.setdefault(self.module_name(path), path)
        self.paths = Watched("module", self.recorder, paths)
        self._modules: dict[str, Module] = {}
        # Modules that forget() leaves alone.
        self._kept: set[str] = set()
        # Size of the source behind the other ones. Their syntax trees take fifty times as much.
        self.loaded = 0
        self._class_members: dict[tuple[str, int], dict[str, Node]] = {}

    def module_name(self, path: str) -> str:
        """Dotted name as code would import it: from the outermost package directory down."""
        folder, _, file = path.rpartition("/")
        if folder not in self._prefixes:
            outside = ""
            if folder in self._packages:
                outside = folder.rpartition("/")[0]
                while outside in self._packages:
                    outside = outside.rpartition("/")[0]
            inside = folder.removeprefix(outside).strip("/")
            self._prefixes[folder] = inside.replace("/", ".")
        prefix, name = self._prefixes[folder], PurePosixPath(file).stem
        return prefix if name == "__init__" else f"{prefix}.{name}" if prefix else name

    def read(self, module: Module) -> None:
        """Record that a result depends on this file, for code that already has its module."""
        self.recorder.note("file", module.path)

    def module(self, path: str) -> Module:
        self.recorder.note("file", path)
        if path not in self._modules:
            root = parse_python(self.files[path])
            module = Module(
                path, self.module_name(path), root, follow_constants=self.features.constants
            )
            _bind(module, root)
            self._modules[path] = module
            self.loaded += len(self.files[path])
        return self._modules[path]

    def keep_loaded(self) -> None:
        """Hold on to the modules read so far, because other objects refer to them."""
        self._kept = set(self._modules)
        self.loaded = 0

    def forget(self) -> None:
        """Free the other modules. One that is needed again is parsed again."""
        self._modules = {path: self._modules[path] for path in self._kept}
        self._class_members = {
            key: members for key, members in self._class_members.items() if key[0] in self._kept
        }
        self.loaded = 0

    def path_of(self, name: str) -> str | None:
        return self.paths.get(name)

    def module_named(self, name: str) -> Module | None:
        path = self.paths.get(name)
        return self.module(path) if path is not None else None

    def resolve(self, module: Module, name: str) -> Symbol | None:
        """Follow ``name`` as written in ``module``, through imports and re-exports."""
        first, _, rest = name.partition(".")
        found = self._member(module, first, set())
        for part in rest.split(".") if rest else []:
            if found is None:
                return None
            found = self.attribute(found, part)
        return found

    def attribute(self, symbol: Symbol, name: str) -> Symbol | None:
        if symbol.node is None:
            target = self.module_named(symbol.name)
            if target is None:
                return Symbol(f"{symbol.name}.{name}")
            return self._member(target, name, set()) or self._submodule(target, name)
        if symbol.is_class and symbol.module is not None:
            member = self.members(symbol).get(name)
            if member is not None:
                return Symbol(f"{symbol.name}.{name}", symbol.module, member)
        return None

    def members(self, symbol: Symbol) -> dict[str, Node]:
        """``class_members`` of a project class, read once."""
        assert symbol.node is not None and symbol.module is not None
        self.read(symbol.module)
        if symbol.key not in self._class_members:
            self._class_members[symbol.key] = class_members(symbol.node)
        return self._class_members[symbol.key]

    def _submodule(self, module: Module, name: str) -> Symbol | None:
        dotted = f"{module.name}.{name}"
        return Symbol(dotted) if dotted in self.paths else None

    def _member(self, module: Module, name: str, seen: set[tuple[str, str]]) -> Symbol | None:
        if (module.path, name) in seen:
            return None
        seen.add((module.path, name))
        self.read(module)
        node = module.definitions.get(name)
        if node is not None:
            return Symbol(f"{module.name}.{name}", module, node)
        target = module.imports.get(name)
        if target is not None:
            return self._absolute(target, seen)
        for star in module.stars:
            source = self.module_named(star)
            found = self._member(source, name, seen) if source is not None else None
            if found is not None:
                return found
        return None

    def _absolute(self, dotted: str, seen: set[tuple[str, str]]) -> Symbol:
        if dotted in self.paths or not self.features.imports:
            return Symbol(dotted)
        parent, _, name = dotted.rpartition(".")
        module = self.module_named(parent) if parent else None
        if module is not None:
            found = self._member(module, name, seen)
            if found is not None:
                return found
        # Outside the project, or created at run time.
        return Symbol(dotted)


def imported_names(node: Node, package: str) -> Iterator[tuple[str | None, str]]:
    """(local name, absolute target) for an import statement; the name is None for ``*``."""
    if node.type == "import_statement":
        for item in node.children_by_field_name("name"):
            alias = item.child_by_field_name("alias")
            target = item.child_by_field_name("name")
            if alias is not None and target is not None:
                yield text(alias), text(target)
            else:
                # "import a.b" binds only "a".
                first = text(item).split(".")[0]
                yield first, first
        return
    source = node.child_by_field_name("module_name")
    if source is None:
        return
    base = text(source)
    if source.type == "relative_import":
        dots = len(base) - len(base.lstrip("."))
        parents = package.split(".") if package else []
        kept = parents[: len(parents) - (dots - 1)] if dots > 1 else parents
        base = ".".join([*kept, *([base.lstrip(".")] if base.strip(".") else [])])
    if any(child.type == "wildcard_import" for child in node.children):
        yield None, base
        return
    for item in node.children_by_field_name("name"):
        alias = item.child_by_field_name("alias")
        name = item.child_by_field_name("name") if alias is not None else item
        if name is not None:
            local = text(alias) if alias is not None else text(name)
            yield local, f"{base}.{text(name)}" if base else text(name)


def _bind(module: Module, block: Node) -> None:
    for node in children(block):
        if node.type in ("import_statement", "import_from_statement"):
            for local, target in imported_names(node, module.package):
                if local is None:
                    module.stars.append(target)
                else:
                    module.imports[local] = target
        elif node.type in ("class_definition", "function_definition", "decorated_definition"):
            definition = node.child_by_field_name("definition") or node
            name = definition.child_by_field_name("name")
            if name is not None:
                module.definitions[text(name)] = definition
        elif node.type == "expression_statement":
            for expression in children(node):
                left = expression.child_by_field_name("left")
                if left is None or left.type != "identifier":
                    continue
                if expression.type == "assignment":
                    module.definitions[text(left)] = expression
        elif node.type in (
            "if_statement",
            "elif_clause",
            "else_clause",
            "try_statement",
            "except_clause",
            "finally_clause",
            "block",
            "with_statement",
        ):
            _bind(module, node)


def class_members(node: Node) -> dict[str, Node]:
    """Methods, nested classes and assigned names in a class body."""
    members: dict[str, Node] = {}
    body = node.child_by_field_name("body")
    for statement in children(body) if body is not None else []:
        definition = statement.child_by_field_name("definition") or statement
        if definition.type in ("function_definition", "class_definition"):
            name = definition.child_by_field_name("name")
            if name is not None:
                members[text(name)] = definition
        elif statement.type == "expression_statement":
            for expression in children(statement):
                left = expression.child_by_field_name("left")
                if left is not None and left.type == "identifier":
                    members[text(left)] = expression
    return members


def base_nodes(node: Node) -> list[Node]:
    bases = node.child_by_field_name("superclasses")
    return [b for b in children(bases) if b.type != "keyword_argument"] if bases else []
