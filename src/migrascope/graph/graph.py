"""A directed graph of what depends on what.

An edge from A to B means B uses A, so everything a change to A can affect is reachable from A.
Edges are stored in both directions. That doubles the memory and makes "who uses this" and
"what does this use" equally cheap.

With V nodes and E edges, adding an edge is O(1), and each query below is O(V + E): every node
enters the queue or stack at most once, and every edge is looked at once.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Hashable, Iterator


class DependencyGraph[Node: Hashable]:
    def __init__(self) -> None:
        # Dictionaries used as ordered sets, so results do not depend on hash order.
        self._users: dict[Node, dict[Node, None]] = {}
        self._uses: dict[Node, dict[Node, None]] = {}

    def __contains__(self, node: Node) -> bool:
        return node in self._users

    def __iter__(self) -> Iterator[Node]:
        return iter(self._users)

    def __len__(self) -> int:
        return len(self._users)

    def add_node(self, node: Node) -> None:
        self._users.setdefault(node, {})
        self._uses.setdefault(node, {})

    def add_edge(self, used: Node, user: Node) -> None:
        self.add_node(used)
        self.add_node(user)
        self._users[used][user] = None
        self._uses[user][used] = None

    def remove_node(self, node: Node) -> None:
        """Remove a node and every edge that touches it."""
        for user in self._users.pop(node, {}):
            self._uses[user].pop(node, None)
        for used in self._uses.pop(node, {}):
            # A node that used itself is already gone.
            if used in self._users:
                self._users[used].pop(node, None)

    def users(self, node: Node) -> list[Node]:
        """What uses ``node`` directly."""
        return list(self._users.get(node, ()))

    def uses(self, node: Node) -> list[Node]:
        """What ``node`` uses directly."""
        return list(self._uses.get(node, ()))

    def affected(self, start: Node, limit: int | None = None) -> dict[Node, int]:
        """Everything a change to ``start`` can reach, with its distance in edges.

        Breadth first, so the first visit to a node is along a shortest path. A cycle is
        harmless because a visited node is never queued again.
        """
        distance = {start: 0} if start in self else {}
        queue = deque(distance)
        while queue:
            node = queue.popleft()
            if distance[node] == limit:
                continue
            for user in self._users[node]:
                if user not in distance:
                    distance[user] = distance[node] + 1
                    queue.append(user)
        distance.pop(start, None)
        return distance

    def path(self, start: Node, goal: Node) -> list[Node] | None:
        """A shortest path from ``start`` to ``goal``, or None."""
        if start not in self or goal not in self:
            return None
        came_from: dict[Node, Node] = {}
        queue = deque([start])
        while queue:
            node = queue.popleft()
            if node == goal:
                path = [node]
                while path[-1] != start:
                    path.append(came_from[path[-1]])
                return path[::-1]
            for user in self._users[node]:
                if user not in came_from and user != start:
                    came_from[user] = node
                    queue.append(user)
        return None

    def cycles(self) -> list[list[Node]]:
        """Groups of nodes that all depend on each other.

        Tarjan's algorithm: a depth-first search numbers nodes as it finds them, and tracks the
        lowest number each can get back to. A node that can reach nothing earlier than itself
        closes a group. An explicit stack replaces recursion, because call chains can be deeper
        than Python's limit.
        """
        number: dict[Node, int] = {}
        lowest: dict[Node, int] = {}
        open_nodes: list[Node] = []
        is_open: set[Node] = set()
        groups = []
        for root in self._users:
            if root in number:
                continue
            work = [(root, iter(self._users[root]))]
            number[root] = lowest[root] = len(number)
            open_nodes.append(root)
            is_open.add(root)
            while work:
                node, users = work[-1]
                for user in users:
                    if user not in number:
                        number[user] = lowest[user] = len(number)
                        open_nodes.append(user)
                        is_open.add(user)
                        work.append((user, iter(self._users[user])))
                        break
                    if user in is_open:
                        lowest[node] = min(lowest[node], number[user])
                else:
                    work.pop()
                    if work:
                        parent = work[-1][0]
                        lowest[parent] = min(lowest[parent], lowest[node])
                    if lowest[node] == number[node]:
                        group: list[Node] = []
                        while not group or group[-1] != node:
                            group.append(open_nodes.pop())
                            is_open.discard(group[-1])
                        if len(group) > 1 or node in self._users[node]:
                            groups.append(group[::-1])
        return groups
