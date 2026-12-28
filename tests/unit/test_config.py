import tomllib

import pytest

from migrascope.config import TEMPLATE, Config, ConfigError, Severity, Status, read_config
from migrascope.core.types import Operation


def test_the_template_is_the_default() -> None:
    assert read_config(tomllib.loads(TEMPLATE)) == Config()


def test_severity_rules_can_be_changed_one_at_a_time() -> None:
    config = read_config({"severity": {"drop_column": {"breaking": "low"}}})
    assert config.rate(Operation.DROP_COLUMN, Status.BREAKING, in_tests=False) is Severity.LOW
    assert config.rate(Operation.DROP_TABLE, Status.BREAKING, in_tests=False) is Severity.CRITICAL
    assert Config().rate(Operation.DROP_COLUMN, Status.BREAKING, in_tests=False) is (
        Severity.CRITICAL
    )


@pytest.mark.parametrize(
    "data",
    [
        {"ignored": []},
        {"ignore": "tests"},
        {"fail_on": "all"},
        {"call_depth": -1},
        {"call_depth": True},
        {"severity": {"drop_column": "high"}},
        {"severity": {"drop_columns": {"breaking": "high"}}},
        {"severity": {"drop_column": {"breaking": "awful"}}},
    ],
)
def test_mistakes_are_reported(data: dict[str, object]) -> None:
    with pytest.raises(ConfigError):
        read_config(data)
