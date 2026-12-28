"""How to make the same change without breaking the version that is still running."""

from __future__ import annotations

from migrascope.analysis.changes import Target
from migrascope.core.types import Operation, Scope

_LATER = "in a later release, once no old version is running"


def safe_path(target: Target) -> list[str]:
    change, name = target.change, target.label
    is_django = change.model is not None
    if change.scope is Scope.STATE:
        return _state_only(target)
    match change.operation:
        case Operation.RENAME_COLUMN:
            if target.column is None or (change.new_column is None and is_django):
                return _many_to_many(target)
            new = change.new_column or change.new_field or "the new column"
            steps = [
                f"Add {new} as a nullable column next to {name}, and deploy code that writes both.",
                f"Copy existing values from {name} to {new} in batches.",
                *_make_nullable(target),
                f"Deploy code that reads {new} and no longer uses {name}.",
                f"Drop {name} {_LATER}.",
            ]
            if is_django and change.new_field is not None:
                steps.append(
                    f"If only the Python name matters, rename the field and set "
                    f'db_column="{target.column}". The database then does not change at all.'
                )
            return steps
        case Operation.RENAME_TABLE:
            new = change.new_table or change.new_model or "the new table"
            steps = [
                f"Rename {name} to {new}, and in the same transaction create a view called "
                f"{name} that selects from {new}. Simple views accept writes in PostgreSQL.",
                f"Deploy code that uses {new}.",
                f"Drop the view {_LATER}.",
            ]
            if target.join_tables:
                steps[0] += (
                    f" Django also renames {', '.join(target.join_tables)}, so each needs a view."
                )
            if is_django:
                steps.append(
                    f'Or keep the table: set db_table = "{target.original_table or name}" on the '
                    "renamed model, and the main table does not change."
                )
            return steps
        case Operation.DROP_COLUMN | Operation.DROP_TABLE:
            if target.is_column and target.column is None:
                return _many_to_many(target)
            kind = "field" if target.is_column else "model"
            steps = [f"Deploy code that no longer reads or writes {name}."]
            if is_django:
                steps = [
                    f"Remove the {kind} from the code, and use SeparateDatabaseAndState so that "
                    "this migration changes only Django's state."
                ]
                if target.is_column:
                    steps[0] += (
                        " Django selects every column of a model, so old code fails on a missing "
                        "column even if it never uses it."
                    )
            return [*_make_nullable(target), *steps, f"Drop {name} {_LATER}."]
        case Operation.ADD_REQUIRED_COLUMN:
            return [
                f"Add {name} as nullable, or with a database default (db_default in Django 5).",
                "Deploy code that always sets it.",
                "Fill in existing rows in batches.",
                "Set NOT NULL in a later release. Django removes a Python default from the "
                "database after the migration, so old code cannot insert rows without this.",
            ]
        case Operation.SET_NOT_NULL:
            return [
                f"Deploy code that never writes NULL to {name}.",
                "Fill in existing NULL values in batches.",
                f"Add CHECK ({target.column} IS NOT NULL) NOT VALID, then validate it. This "
                "avoids scanning the table under an exclusive lock.",
                "Set NOT NULL, and drop the check.",
            ]
        case Operation.CHANGE_TYPE:
            return [
                f"Add a nullable column with the new type next to {name}, and write both.",
                "Copy and convert existing values in batches.",
                *_make_nullable(target),
                "Move all code to the new column.",
                f"Drop {name} {_LATER}.",
            ]
    return []


def _make_nullable(target: Target) -> list[str]:
    """New code that stops writing a required column cannot insert rows."""
    if not target.is_column or target.was_required is False:
        return []
    if target.was_required:
        return [f"Make {target.label} nullable, so that code which no longer sets it can add rows."]
    return [f"If {target.label} is NOT NULL without a database default, make it nullable."]


def _state_only(target: Target) -> list[str]:
    if target.left_required:
        return [
            f"Make {target.label} nullable, in this migration or an earlier one, so that the new "
            "code can add rows.",
            f"Drop {target.label} {_LATER}.",
        ]
    return [
        "Update the code and the migration in the same release. The database does not change, so "
        "the version running now is not affected."
    ]


def _many_to_many(target: Target) -> list[str]:
    tables = ", ".join(target.join_tables) or "the join table"
    if target.change.operation is Operation.RENAME_COLUMN:
        return [
            f"Set db_table on the renamed field to keep {tables}. The database then does not "
            "change.",
            f"Or create a view with the old name of {tables} in the same transaction, and drop it "
            f"{_LATER}.",
        ]
    return [
        f"Remove the field from the code, and use SeparateDatabaseAndState so that {tables} stays.",
        f"Drop {tables} {_LATER}.",
    ]
