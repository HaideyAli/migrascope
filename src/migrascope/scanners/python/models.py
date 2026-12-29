"""Django models as the code defines them."""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from pathlib import PurePosixPath

from tree_sitter import Node

from migrascope.migrations.fields import MANY_TO_MANY, read_field
from migrascope.migrations.python_source import (
    arguments,
    callee,
    line,
    text,
)
from migrascope.scanners.python.project import (
    Module,
    Project,
    Symbol,
    base_nodes,
    class_members,
)
from migrascope.scanners.watch import Watched, WatchedNames
from migrascope.schema.registry import app_label

type ModelKey = tuple[str, str]

# Both start with fixed text, which is far faster to look for than a word or a line start.
_CLASS = re.compile(rb"class[ \t]+(\w+)[ \t]*\(([^)]*)\)")
_ALIAS = re.compile(rb"\bas[ \t]+(\w+)")
_LAST_WORD = re.compile(rb"(\w+)[ \t]+$")
_USER_MODEL = re.compile(rb"^[ \t]*AUTH_USER_MODEL\b[^=\n]*=", re.MULTILINE)
_FIELD_CLASS = re.compile(r"\w*(?:Field|ForeignKey|ParentalKey)|TaggableManager")
_DEFAULTS = {"default", "db_default", "auto_now", "auto_now_add", "auto_created"}
# Third-party bases that supply columns the project's own code never spells out.
_KNOWN_BASES = {
    "AbstractBaseUser": ("password", "last_login"),
    "PermissionsMixin": ("is_superuser",),
    "AbstractUser": (
        "password",
        "last_login",
        "is_superuser",
        "username",
        "first_name",
        "last_name",
        "email",
        "is_staff",
        "is_active",
        "date_joined",
    ),
}


@dataclass(slots=True)
class ModelField:
    name: str
    # None for a many-to-many field, which lives in a join table.
    column: str | None
    file: str | None = None
    line: int = 0
    # Related model as written, then as resolved.
    target: str | None = None
    target_model: ModelKey | None = None
    many_to_many: bool = False
    one_to_one: bool = False
    related_name: str | None = None
    related_query_name: str | None = None
    # The column was named in a way that could not be read.
    assumed: bool = False
    # Gone from the code, but remembered so that remaining uses can be found.
    removed: bool = False
    # Field class as written, such as "CharField".
    kind: str = ""
    # The model supplies a value of its own when a row is created without one.
    has_default: bool = False
    # Real fields behind a composite such as MoneyField(amount_field="price_amount").
    parts: tuple[str, ...] = ()


@dataclass(slots=True)
class ModelInfo:
    key: ModelKey
    name: str
    symbol: Symbol
    table: str
    abstract: bool = False
    # The table was named in a way that could not be read.
    assumed: bool = False
    default_related_name: str | None = None
    # Fields declared here or on an abstract base. Those on a parent table are reached by it.
    fields: dict[str, ModelField] = field(default_factory=dict)
    # Concrete models this one extends, each with its own table.
    parents: list[ModelKey] = field(default_factory=list)
    proxy: bool = False
    # Reverse side of relations: accessor on an instance, and name in a lookup.
    reverse: dict[str, tuple[ModelKey, ModelField]] = field(default_factory=dict)
    reverse_query: dict[str, tuple[ModelKey, ModelField]] = field(default_factory=dict)
    managers: set[str] = field(default_factory=set)
    # Every project class in the inheritance chain, nearest first.
    chain: list[Symbol] = field(default_factory=list)
    # A base outside the project may add fields that are not visible here.
    open_ended: bool = False


class ModelIndex:
    def __init__(self, project: Project) -> None:
        self.project = project
        self.models: dict[ModelKey, ModelInfo] = {}
        self.by_class: dict[tuple[str, int], ModelInfo] = {}
        self.by_table: dict[str, ModelInfo] = {}
        self.by_name: dict[str, list[ModelInfo]] = {}
        # Manager and queryset classes, and the models that use them.
        self.query_classes: dict[tuple[str, int], set[ModelKey]] = {}
        # The same classes, by model.
        self.query_classes_of: dict[ModelKey, list[tuple[str, int]]] = {}
        # For an abstract model, every model with a table that inherits it.
        self.concrete_of: dict[ModelKey, list[ModelKey]] = {}
        # Every name an instance of some model has, and those that are fields as written.
        self.field_names: set[str] = set()
        self.declared_names: set[str] = set()
        self.user_model: ModelKey | None = None
        # Classes that no longer exist, by name.
        self.removed: dict[str, list[ModelKey]] = {}
        # Where those were defined, if the old code is known.
        self._removed_names: dict[str, ModelKey] = {}
        self._apps: dict[str, str] = {}
        self._app_directories = {
            str(PurePosixPath(p).parent) for p in project.files if p.endswith("/apps.py")
        } | {
            str(PurePosixPath(p).parent.parent)
            for p in project.files
            if PurePosixPath(p).parent.name == "migrations"
        }
        self._build()
        self._watch()

    # Lookups

    def field(self, key: ModelKey, name: str) -> tuple[ModelInfo, ModelField] | None:
        """A field by its name or its ``_id`` attribute, with the model whose table holds it."""
        seen: set[ModelKey] = set()
        pending = [key]
        while pending:
            current = pending.pop(0)
            if current in seen or current not in self.models:
                continue
            seen.add(current)
            model = self.models[current]
            found = model.fields.get(name)
            if found is None and name.endswith("_id"):
                relation = model.fields.get(name[:-3])
                found = relation if relation is not None and relation.target else None
            if found is not None:
                return model, found
            pending += model.parents
        return None

    def reverse(
        self, key: ModelKey, name: str, *, lookup: bool
    ) -> tuple[ModelKey, ModelField] | None:
        pending, seen = [key], set()
        while pending:
            current = pending.pop(0)
            if current in seen or current not in self.models:
                continue
            seen.add(current)
            model = self.models[current]
            found = (model.reverse_query if lookup else model.reverse).get(name)
            if found is not None:
                return found
            pending += model.parents
        return None

    def concrete(self, key: ModelKey) -> list[ModelInfo]:
        """The model itself, or every model with a table that inherits it if it is abstract."""
        model = self.models.get(key)
        if model is None:
            return []
        if not model.abstract:
            return [model]
        return [self.models[other] for other in self.concrete_of.get(key, ())]

    def member(self, model: ModelInfo, name: str) -> Symbol | None:
        """A method, property or class attribute, searched along the inheritance chain."""
        for symbol in model.chain:
            found = self.project.attribute(symbol, name)
            if found is not None:
                return found
        for parent in model.parents:
            if parent in self.models and parent != model.key:
                found = self.member(self.models[parent], name)
                if found is not None:
                    return found
        return None

    def named(self, name: str, app: str | None = None) -> ModelInfo | None:
        """A model from a string such as "Order", "order.Order" or "self"."""
        if "." in name:
            label, _, model = name.rpartition(".")
            return self.models.get((label.rpartition(".")[2], model.lower()))
        if app is not None and (app, name.lower()) in self.models:
            return self.models[app, name.lower()]
        found = self.by_name.get(name.lower(), [])
        return found[0] if len(found) == 1 else None

    def removed_class(self, dotted: str) -> ModelInfo | None:
        """The removed model that an import such as ``shop.models.Order`` used to mean."""
        if dotted in self._removed_names:
            return self.models[self._removed_names[dotted]]
        module, _, name = dotted.rpartition(".")
        path = self.project.path_of(module)
        for key in self.removed.get(name, ()):
            in_app = self.app_of(path) == key[0] if path else key[0] in module.split(".")
            if in_app:
                return self.models[key]
        return None

    def keep_model(self, model: ModelInfo) -> None:
        """Remember a model that the code no longer defines."""
        if model.key in self.models:
            return
        kept = replace(model, symbol=Symbol(model.name), chain=[], fields={}, reverse={})
        kept.reverse_query = {}
        self.models[model.key] = kept
        self.by_name.setdefault(model.name.lower(), []).append(kept)
        self.by_table.setdefault(model.table, kept)
        self.removed.setdefault(model.name, []).append(model.key)
        if model.symbol.module is not None:
            self._removed_names[model.symbol.name] = model.key

    def keep_field(self, key: ModelKey, item: ModelField) -> None:
        """Remember a field that the code no longer defines."""
        model = self.models[key]
        if item.name in model.fields:
            return
        target = item.target_model if item.target_model in self.models else None
        kept = replace(item, removed=True, target_model=target)
        model.fields[item.name] = kept
        self.field_names.add(item.name)
        self.declared_names.add(item.name)
        if item.target is not None and not item.many_to_many:
            self.field_names.add(f"{item.name}_id")
        if target is not None and not model.abstract:
            present = self.models[target]
            before = dict(present.reverse), dict(present.reverse_query)
            self._relate(model, kept)
            # A relation that still exists keeps its name.
            present.reverse |= before[0]
            present.reverse_query |= before[1]
            self.field_names |= set(present.reverse)

    def removed_from(self) -> object:
        """Everything that decides which name a removed class went by."""
        if not self.removed:
            return None
        labels = {
            folder: self.project.files.get(str(PurePosixPath(folder) / "apps.py"))
            for folder in self._app_directories
        }
        names = sorted(self._removed_names.items())
        return sorted(self.removed.items()), names, sorted(labels.items())

    def app_of(self, path: str) -> str:
        directory = PurePosixPath(path).parent
        while str(directory) not in self._app_directories and directory != directory.parent:
            directory = directory.parent
        if str(directory) not in self._app_directories:
            directory = PurePosixPath(path).parent
            if directory.name == "models":
                directory = directory.parent
        key = str(directory)
        if key not in self._apps:
            config = self.project.files.get(str(directory / "apps.py"))
            label = app_label(config) if config is not None else None
            self._apps[key] = label or directory.name
        return self._apps[key]

    # Building

    def _build(self) -> None:
        classes: dict[tuple[str, int], Symbol] = {}
        for path, names in self._candidates():
            module = self.project.module(path)
            for name in names:
                node = module.definitions.get(name)
                if node is not None and node.type == "class_definition":
                    symbol = Symbol(f"{module.name}.{name}", module, node)
                    classes[symbol.key] = symbol
        kinds: dict[tuple[str, int], bool] = {}
        for symbol in classes.values():
            if self._is_model(symbol, kinds):
                self._add(symbol)
        for model in self.models.values():
            self._link(model)
        if self._user_name is not None:
            user = self.named(self._user_name)
            self.user_model = user.key if user is not None else None
            for model in self.models.values():
                self._link(model)
        for model in self.models.values():
            for name, item in model.fields.items():
                self.field_names.add(name)
                self.declared_names.add(name)
                if item.target is not None and not item.many_to_many:
                    self.field_names.add(f"{name}_id")
            self.field_names |= set(model.reverse)
            self._read_managers(model)
        for used, models in self.query_classes.items():
            for key in models:
                self.query_classes_of.setdefault(key, []).append(used)
        for model in self.models.values():
            for symbol in model.chain if not model.abstract else ():
                base = self.by_class.get(symbol.key)
                if base is not None and base.abstract:
                    self.concrete_of.setdefault(base.key, []).append(model.key)

    def _watch(self) -> None:
        """Record what is looked up from here on, now that everything is in place."""
        recorder = self.project.recorder
        self.models = Watched("model", recorder, self.models)
        self.by_class = Watched("class", recorder, self.by_class)
        self.by_table = Watched("model table", recorder, self.by_table)
        self.by_name = Watched("model name", recorder, self.by_name)
        self.query_classes = Watched("query class", recorder, self.query_classes)
        self.query_classes_of = Watched("query classes", recorder, self.query_classes_of)
        self.concrete_of = Watched("concrete models", recorder, self.concrete_of)
        self.field_names = WatchedNames("field name", recorder, self.field_names)
        self.declared_names = WatchedNames("declared name", recorder, self.declared_names)

    def _candidates(self) -> list[tuple[str, list[str]]]:
        """Classes whose base names could lead to a model, found without parsing every file."""
        bases: dict[bytes, set[bytes]] = {}
        found: dict[str, list[bytes]] = {}
        aliases: dict[bytes, set[bytes]] = {}
        for path in sorted(self.project.files, key=settings_order):
            if not path.endswith(".py") or "/migrations/" in f"/{path}":
                continue
            source = self.project.files[path]
            if b"AUTH_USER_MODEL" in source and _USER_MODEL.search(source):
                self._read_user_model(path)
            for name, listed in _classes(source):
                found.setdefault(path, []).append(name)
                bases.setdefault(name, set()).update(re.findall(rb"\w+", listed))
            for match in _ALIAS.finditer(source):
                start = match.start()
                word = _LAST_WORD.search(source, source.rfind(b"\n", 0, start) + 1, start)
                if word is not None:
                    aliases.setdefault(match[1], set()).add(word[1])
        children_of: dict[bytes, set[bytes]] = {}
        for name, listed_names in bases.items():
            for base in listed_names:
                for real in (base, *aliases.get(base, ())):
                    children_of.setdefault(real, set()).add(name)
        known = {base.encode() for base in _KNOWN_BASES}
        pending = [n for n in children_of if n.endswith(b"Model") or n in known]
        reached: set[bytes] = set()
        while pending:
            for child in children_of.get(pending.pop(), ()):
                if child not in reached:
                    reached.add(child)
                    pending.append(child)
        return [
            (path, [n.decode() for n in dict.fromkeys(names) if n in reached])
            for path, names in sorted(found.items())
            if not reached.isdisjoint(names)
        ]

    _user_name: str | None = None

    def _read_user_model(self, path: str) -> None:
        if self._user_name is not None:
            return
        module = self.project.module(path)
        node = module.definitions.get("AUTH_USER_MODEL")
        value = module.constants.string(node.child_by_field_name("right")) if node else None
        if value is not None:
            self._user_name = value.value

    def _is_model(self, symbol: Symbol, kinds: dict[tuple[str, int], bool]) -> bool:
        if not symbol.is_class:
            # Outside the project, only the name is available.
            last = symbol.name.rpartition(".")[2]
            return symbol.node is None and (
                (symbol.name.startswith("django.db.models") and last == "Model")
                or last in _KNOWN_BASES
                or (last.endswith("Model") and "Form" not in last and "pydantic" not in symbol.name)
            )
        if symbol.key in kinds:
            return kinds[symbol.key]
        kinds[symbol.key] = False
        assert symbol.module is not None and symbol.node is not None
        result = any(
            base is not None and self._is_model(base, kinds) for base in self._bases(symbol)
        )
        kinds[symbol.key] = result
        return result

    def _bases(self, symbol: Symbol) -> Iterator[Symbol | None]:
        assert symbol.module is not None and symbol.node is not None
        for node in base_nodes(symbol.node):
            if node.type == "subscript":
                inner = node.child_by_field_name("value")
                node = inner if inner is not None else node
            yield self.project.resolve(symbol.module, text(node))

    def _chain(self, symbol: Symbol) -> tuple[list[Symbol], list[str]]:
        """Project classes in order of precedence, and names of bases outside the project."""
        chain, outside, pending, seen = [], [], [symbol], set()
        while pending:
            current = pending.pop(0)
            if not current.is_class:
                outside.append(current.name)
                continue
            if current.key in seen:
                continue
            seen.add(current.key)
            if current.module is not None:
                self.project.read(current.module)
            chain.append(current)
            pending += [base for base in self._bases(current) if base is not None]
        return chain, outside

    def _add(self, symbol: Symbol) -> None:
        assert symbol.module is not None and symbol.node is not None
        module, name = symbol.module, symbol.name.rpartition(".")[2]
        meta = _meta(symbol.node)
        constants = module.constants
        app = self.app_of(module.path)
        explicit_app = constants.string(_assigned(meta.get("app_label")))
        if explicit_app is not None:
            app = explicit_app.value
        db_table = self._constant(module, _assigned(meta.get("db_table")))
        model = ModelInfo(
            key=(app, name.lower()),
            name=name,
            symbol=symbol,
            table=db_table or f"{app}_{name.lower()}",
            assumed="db_table" in meta and db_table is None,
            abstract=constants.boolean(_assigned(meta.get("abstract"))) is True,
            proxy=constants.boolean(_assigned(meta.get("proxy"))) is True,
        )
        if model.abstract:
            # Abstract models have no migration name, and may share one with a real model.
            model.key = (f"{app}~abstract", name.lower())
        if model.key in self.models:
            return
        model.chain, outside = self._chain(symbol)
        for ancestor in model.chain:
            if ancestor.node is None or ancestor.module is None:
                continue
            named = _assigned(_meta(ancestor.node).get("default_related_name"))
            if named is not None:
                shared = self._constant(ancestor.module, named)
                model.default_related_name = _fill(shared, model) if shared else None
                break
        self.models[model.key] = model
        self.by_class[symbol.key] = model
        if not model.abstract:
            self.by_name.setdefault(name.lower(), []).append(model)
        for base in outside:
            last = base.rpartition(".")[2]
            for column in _KNOWN_BASES.get(last, ()):
                model.fields[column] = ModelField(column, column)
            if not base.startswith(("django.", "typing", "object", "abc")):
                model.open_ended = True

    def _constant(self, module: Module, node: Node | None) -> str | None:
        """A string written here, or a constant imported from another project file."""
        if node is None:
            return None
        known = module.constants.string(node)
        if known is not None:
            return known.value
        if node.type not in ("identifier", "attribute"):
            return None
        symbol = self.project.resolve(module, text(node))
        if symbol is None or symbol.module is None or symbol.module is module:
            return None
        known = symbol.module.constants.string(_assigned(symbol.node))
        return known.value if known is not None else None

    def _link(self, model: ModelInfo) -> None:
        """Fill in fields and relations, once every model is known."""
        inherited: list[Symbol] = []
        stop: set[tuple[str, int]] = set()
        for symbol in model.chain:
            other = self.by_class.get(symbol.key)
            if symbol.key in stop:
                continue
            if other is not None and other is not model and not other.abstract:
                if other.key not in model.parents:
                    model.parents.append(other.key)
                # Its bases belong to the parent's table too.
                stop |= {s.key for s in other.chain}
                if model.proxy:
                    model.table = other.table
                continue
            inherited.append(symbol)
        for symbol in reversed(inherited):
            self._read_fields(model, symbol)
        if not model.abstract and not model.proxy and model.table:
            self.by_table[model.table] = model
        if model.abstract:
            return
        for item in model.fields.values():
            self._relate(model, item)

    def _read_fields(self, model: ModelInfo, symbol: Symbol) -> None:
        assert symbol.module is not None and symbol.node is not None
        for name, node in class_members(symbol.node).items():
            value = _assigned(node)
            if value is None:
                continue
            if value.type == "none":
                # Django removes an inherited field that is set to None.
                model.fields.pop(name, None)
                continue
            if value.type != "call":
                continue
            kind = callee(value)[0] or ""
            args = arguments(value)
            constants = symbol.module.constants
            if kind == "GenericForeignKey":
                named = [constants.string(n) for n in args.positional]
                model.fields[name] = ModelField(
                    name=name,
                    column=None,
                    file=symbol.module.path,
                    line=line(node),
                    parts=tuple(n.value for n in named if n) or ("content_type", "object_id"),
                )
                continue
            if not _FIELD_CLASS.fullmatch(kind):
                continue
            parsed = read_field(name, value, symbol.module.constants)
            column, assumed = parsed.column, False
            if "db_column" in args.keyword:
                written = self._constant(symbol.module, args.keyword["db_column"])
                column, assumed = written or column, written is None
            related = constants.string(args.keyword.get("related_name"))
            query = constants.string(args.keyword.get("related_query_name"))
            parts = tuple(
                part.value
                for key, node_ in args.keyword.items()
                if key.endswith("_field") and (part := constants.string(node_)) is not None
            )
            model.fields[name] = ModelField(
                name=name,
                # A composite field has no column of its own.
                column=None if parts else column,
                assumed=assumed,
                parts=parts,
                kind=kind,
                has_default=args.has_splat or not _DEFAULTS.isdisjoint(args.keyword),
                file=symbol.module.path,
                line=line(node),
                target=parsed.target,
                target_model=self._target(parsed.target, model, symbol.module),
                many_to_many=kind in MANY_TO_MANY,
                one_to_one=kind.endswith("OneToOneField"),
                related_name=_fill(related.value, model) if related is not None else None,
                related_query_name=_fill(query.value, model) if query is not None else None,
            )

    def _target(self, name: str | None, model: ModelInfo, module: Module) -> ModelKey | None:
        if name is None:
            return None
        if name == "self":
            return model.key
        if name.endswith("AUTH_USER_MODEL") or name == "get_user_model()":
            return self.user_model
        symbol = self.project.resolve(module, name)
        if symbol is not None and symbol.is_class and symbol.key in self.by_class:
            return self.by_class[symbol.key].key
        found = self.named(name, model.key[0])
        return found.key if found is not None else None

    def _relate(self, model: ModelInfo, item: ModelField) -> None:
        target = self.models.get(item.target_model) if item.target_model is not None else None
        if target is None or (item.related_name or "").endswith("+"):
            return
        default = model.key[1]
        shared = item.related_name or model.default_related_name
        accessor = shared or (default if item.one_to_one else f"{default}_set")
        target.reverse[accessor] = (model.key, item)
        query = item.related_query_name or shared or default
        target.reverse_query[query] = (model.key, item)

    def _read_managers(self, model: ModelInfo) -> None:
        for symbol in model.chain:
            assert symbol.module is not None and symbol.node is not None
            for name, node in class_members(symbol.node).items():
                value = _assigned(node)
                if value is None or value.type != "call":
                    continue
                source = text(value)
                if name != "objects" and not re.search(
                    r"Manager|QuerySet|from_queryset|as_manager", source.split("(")[0]
                ):
                    continue
                model.managers.add(name)
                self._read_manager(symbol.module, source, model.key)
        model.managers |= {"objects", "_default_manager", "_base_manager"}

    def _read_manager(self, module: Module, source: str, key: ModelKey, depth: int = 0) -> None:
        """Covers M(), Q.as_manager(), M.from_queryset(Q)() and names assigned to those."""
        for part in re.findall(r"[A-Za-z_][\w.]*", source):
            for wanted in (part, part.rpartition(".")[0]):
                used = self.project.resolve(module, wanted) if wanted else None
                if used is None or used.module is None or used.node is None:
                    continue
                if used.is_class:
                    self._use_query_class(used, key)
                elif used.node.type == "assignment" and depth < 3:
                    value = _assigned(used.node)
                    if value is not None:
                        self._read_manager(used.module, text(value), key, depth + 1)

    def _use_query_class(self, symbol: Symbol, key: ModelKey) -> None:
        for current in self._chain(symbol)[0]:
            known = self.query_classes.setdefault(current.key, set())
            if key in known:
                continue
            known.add(key)
            for base in base_nodes(current.node) if current.node is not None else []:
                # class M(Manager.from_queryset(Q))
                if base.type == "call" and current.module is not None:
                    self._read_manager(current.module, text(base), key)


def _classes(source: bytes) -> Iterator[tuple[bytes, bytes]]:
    """Names and bases of the classes in a file. The word can also turn up inside a sentence."""
    match = _CLASS.search(source)
    while match is not None:
        start = match.start()
        starts_line = not source[source.rfind(b"\n", 0, start) + 1 : start].strip(b" \t")
        if starts_line:
            yield match[1], match[2]
        match = _CLASS.search(source, match.end() if starts_line else start + 1)


def settings_order(path: str) -> tuple[bool, str]:
    """Settings used for tests may swap in a different user model, so they come last."""
    return "test" in path, path


def _meta(node: Node) -> dict[str, Node]:
    meta = class_members(node).get("Meta")
    return class_members(meta) if meta is not None and meta.type == "class_definition" else {}


def _assigned(node: Node | None) -> Node | None:
    if node is None or node.type != "assignment":
        return None
    return node.child_by_field_name("right")


def _fill(name: str, model: ModelInfo) -> str:
    return (
        name.replace("%(class)s", model.name.lower())
        .replace("%(app_label)s", model.key[0].partition("~")[0])
        .replace("%(model_name)s", model.name.lower())
    )
