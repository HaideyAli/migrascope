import json

from migrascope.analysis.engine import ChangeReport, Finding, Report
from migrascope.config import FAIL_ON, Config, Severity, Status
from migrascope.core.types import Confidence, Location, Operation, SchemaChange, Scope
from migrascope.reports.render import to_annotations, to_json, to_markdown, to_text
from migrascope.reports.sarif import to_sarif

CHANGE = SchemaChange(
    operation=Operation.RENAME_COLUMN,
    location=Location("shop/migrations/0002.py", 5),
    scope=Scope.BOTH,
    table="shop_order",
    column="total",
    new_column="amount",
)


def finding(line: int, status: Status = Status.BREAKING, **values: object) -> Finding:
    fields: dict[str, object] = {
        "change": CHANGE,
        "status": status,
        "severity": Severity.CRITICAL,
        "confidence": Confidence.HIGH,
        "message": "uses field total, which is renamed",
        "location": Location("shop/a,b.py", line),
        "reference": None,
        "path": ("column shop_order.total", f"line shop/a,b.py:{line}"),
        **values,
    }
    return Finding(**fields)  # type: ignore[arg-type]


def report(*findings: Finding) -> Report:
    change = ChangeReport("shop_order.total", CHANGE, list(findings), ["Add amount."])
    return Report(migrations=["shop/migrations/0002.py"], changes=[change])


SOURCES = {"shop/a,b.py": b"x = 1\norder.total | `y`\n<img src=x>\n"}


def test_text_shows_the_code_and_why_it_breaks() -> None:
    text = to_text(report(finding(2)), SOURCES)
    assert "Rename column shop_order.total to amount" in text
    assert "shop/a,b.py:2  [critical severity, high confidence]" in text
    assert "> order.total | `y`" in text
    assert "column shop_order.total -> line shop/a,b.py:2" in text
    assert "1. Add amount." in text


def test_markdown_cannot_be_broken_by_the_analyzed_code() -> None:
    text = to_markdown(report(finding(2), finding(3, message="<b>|x")), SOURCES)
    assert "`` order.total \\| `y` ``" in text
    assert "\\<b\\>\\|x" in text
    rows = [line for line in text.splitlines() if line.startswith("| `shop")]
    assert all(row.replace("\\|", "").count("|") == 6 for row in rows)


def test_json_has_everything_and_is_stable() -> None:
    many = [finding(n) for n in range(1, 40)]
    data = json.loads(to_json(report(*many)))
    assert data["verdict"] == "breaking"
    assert data["counts"]["breaking"] == len(data["changes"][0]["findings"]) == 39
    assert to_json(report(*many)) == to_json(report(*reversed(many)))


def test_long_lists_are_cut_with_a_note() -> None:
    assert "and 19 more" in to_text(report(*[finding(n) for n in range(1, 40)]), SOURCES)


def test_annotations_escape_what_would_end_them() -> None:
    text = to_annotations(
        report(
            finding(2, message="a\nb"),
            finding(3, Status.DEPLOY_ORDER_RISK),
            finding(4, Status.RESOLVED),
        )
    )
    first, second = text.splitlines()
    assert first == ("::error file=shop/a%2Cb.py,line=2,title=Migrascope%3A breaking::a%0Ab")
    assert second.startswith("::warning ")


def test_sarif_has_one_result_per_open_finding() -> None:
    hidden = finding(3, Status.RESOLVED), finding(2, repeated=True)
    risk = finding(4, Status.DEPLOY_ORDER_RISK, severity=Severity.MEDIUM)
    odd = finding(1, location=Location("shop/50% off #1.py", 1))
    run = json.loads(to_sarif(report(finding(2), risk, odd, *hidden)))["runs"][0]
    assert [(r["ruleId"], r["level"]) for r in run["results"]] == [
        ("breaking", "error"),
        ("deploy_order_risk", "warning"),
        ("breaking", "error"),
    ]
    assert {r["ruleId"] for r in run["results"]} <= {
        r["id"] for r in run["tool"]["driver"]["rules"]
    }
    places = [r["locations"][0]["physicalLocation"] for r in run["results"]]
    assert places[0] == {
        "artifactLocation": {"uri": "shop/a%2Cb.py"},
        "region": {"startLine": 2},
    }
    assert places[2]["artifactLocation"]["uri"] == "shop/50%25%20off%20%231.py"


def test_a_severity_can_decide_what_fails() -> None:
    medium = report(finding(2, Status.UNRESOLVED, severity=Severity.MEDIUM))
    assert [level for level in FAIL_ON if medium.fails(Config(fail_on=level))] == ["medium", "low"]
    settled = report(finding(2, Status.RESOLVED), finding(2, repeated=True))
    assert not settled.fails(Config(fail_on="low"))
