import random
from itertools import pairwise, product

import pytest

from migrascope.graph.graph import DependencyGraph


def graph(*edges: str) -> DependencyGraph[str]:
    result: DependencyGraph[str] = DependencyGraph()
    for edge in edges:
        result.add_edge(edge[0], edge[1])
    return result


def test_direct_neighbors_in_both_directions() -> None:
    g = graph("ab", "ac", "bc")
    assert g.users("a") == ["b", "c"]
    assert g.uses("c") == ["a", "b"]
    assert g.users("missing") == g.uses("missing") == []


def test_affected_gives_shortest_distance() -> None:
    g = graph("ab", "bc", "cd", "ac", "xa")
    assert g.affected("a") == {"b": 1, "c": 1, "d": 2}
    assert g.affected("a", limit=1) == {"b": 1, "c": 1}
    assert g.affected("missing") == {}


def test_path_is_shortest() -> None:
    g = graph("ab", "bc", "cd", "ax", "xd")
    assert g.path("a", "d") == ["a", "x", "d"]
    assert g.path("d", "a") is None
    assert g.path("a", "a") == ["a"]
    assert g.path("a", "missing") is None


def test_cycles_do_not_trap_a_search() -> None:
    g = graph("ab", "bc", "ca", "cd")
    assert g.affected("a") == {"b": 1, "c": 2, "d": 3}
    assert g.path("a", "d") == ["a", "b", "c", "d"]


def test_cycles_are_found_and_chains_are_not() -> None:
    g = graph("ab", "ba", "bc", "cd", "dc", "de", "ff")
    assert sorted(sorted(group) for group in g.cycles()) == [["a", "b"], ["c", "d"], ["f"]]


def test_deep_chain_does_not_hit_the_recursion_limit() -> None:
    g: DependencyGraph[int] = DependencyGraph()
    for number in range(20_000):
        g.add_edge(number, number + 1)
    assert g.cycles() == []
    assert g.affected(0)[20_000] == 20_000


def test_removing_a_node_removes_its_edges() -> None:
    g = graph("ab", "bc", "bb", "ac")
    g.remove_node("b")
    assert "b" not in g and len(g) == 2
    assert g.users("a") == ["c"]
    assert g.uses("c") == ["a"]


@pytest.mark.parametrize("seed", range(20))
def test_against_brute_force(seed: int) -> None:
    """Compare every query with an answer worked out by repeated relaxation."""
    rng = random.Random(seed)
    nodes = range(9)
    g: DependencyGraph[int] = DependencyGraph()
    far = 99
    distance = {(a, b): 0 if a == b else far for a, b in product(nodes, nodes)}
    for node in nodes:
        g.add_node(node)
    for _ in range(rng.randrange(4, 22)):
        a, b = rng.choice(nodes), rng.choice(nodes)
        g.add_edge(a, b)
        distance[a, b] = min(distance[a, b], 1)
    for middle, a, b in product(nodes, nodes, nodes):
        distance[a, b] = min(distance[a, b], distance[a, middle] + distance[middle, b])

    for a in nodes:
        assert g.affected(a) == {
            b: distance[a, b] for b in nodes if b != a and distance[a, b] < far
        }
        for b in nodes:
            path = g.path(a, b)
            assert (len(path) - 1 if path else far) == distance[a, b]
            assert not path or all(y in g.users(x) for x, y in pairwise(path))
    together = {
        frozenset(b for b in nodes if distance[a, b] < far and distance[b, a] < far) for a in nodes
    }
    found = {frozenset(group) for group in g.cycles() if len(group) > 1}
    assert found == {group for group in together if len(group) > 1}
