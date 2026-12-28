"""How to make the same change without breaking the version that is still running."""

from __future__ import annotations

from migrascope.analysis.changes import Target
from migrascope.core.types import Operation


def safe_path(target: Target) -> list[str]:
    change, name = target.change, target.label
    is_django = change.model is not None
    match change.operation:
        case Operation.RENAME_COLUMN:
            new = change.new_column or change.new_field or "the new column"
            steps = [
                f"Add {new} as a nullable column next to {name}, and deploy code that writes both.",
                f"Copy existing values from {name} to {new} in batches.",
                f"Deploy code that reads {new} and no longer uses {name}.",
                f"Drop {name} in a later release, once no old version is running.",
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
                "Drop the view in a later release, once no old version is running.",
            ]
            if is_django:
                table = target.tables[0] if target.tables else name
                steps.append(
                    f'Or keep the table: set db_table = "{table}" on the renamed model, and the '
                    "database does not change."
                )
            return steps
        case Operation.DROP_COLUMN | Operation.DROP_TABLE:
            kind = "field" if target.is_column else "model"
            steps = [f"Deploy code that no longer reads or writes {name}."]
            if is_django:
                steps = [
                    f"Remove the {kind} from the code, and use SeparateDatabaseAndState so that "
                    "this migration changes only Django's state. Django selects every column of a "
                    f"model, so old code fails on a missing column even if it never uses it."
                    if target.is_column
                    else f"Remove the {kind} from the code, and use SeparateDatabaseAndState so "
                    "that this migration changes only Django's state.",
                ]
            if target.is_column:
                steps.append(
                    f"If {name} is NOT NULL without a database default, make it nullable first. "
                    "Otherwise new code cannot insert rows."
                )
            return [*steps, f"Drop {name} in a later release, once no old version is running."]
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
                f"Add a new column with the new type next to {name}, and write both.",
                "Copy and convert existing values in batches.",
                "Move readers to the new column, then drop the old one in a later release.",
            ]
    return []
