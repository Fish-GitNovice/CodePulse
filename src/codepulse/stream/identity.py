"""Persistent identity index: logarithmic insertion without copying a turn.

The AVL tree owns each delivery object, preventing Python id reuse. Old reducer
states share unchanged nodes and remain immutable, including replay snapshots.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class _Node:
    key: int
    value: object
    left: _Node | None = None
    right: _Node | None = None
    height: int = 1


def _height(node: _Node | None) -> int:
    return node.height if node is not None else 0


def _node(key: int, value: object, left: _Node | None = None, right: _Node | None = None) -> _Node:
    return _Node(key, value, left, right, 1 + max(_height(left), _height(right)))


def _left(node: _Node) -> _Node:
    other = node.right
    assert other is not None
    return _node(other.key, other.value, _node(node.key, node.value, node.left, other.left), other.right)


def _right(node: _Node) -> _Node:
    other = node.left
    assert other is not None
    return _node(other.key, other.value, other.left, _node(node.key, node.value, other.right, node.right))


def _insert(node: _Node | None, key: int, value: object) -> _Node:
    if node is None:
        return _Node(key, value)
    if key < node.key:
        node = _node(node.key, node.value, _insert(node.left, key, value), node.right)
    else:
        node = _node(node.key, node.value, node.left, _insert(node.right, key, value))
    balance = _height(node.left) - _height(node.right)
    if balance > 1:
        left = node.left
        assert left is not None
        if key > left.key:
            node = _node(node.key, node.value, _left(left), node.right)
        return _right(node)
    if balance < -1:
        right = node.right
        assert right is not None
        if key < right.key:
            node = _node(node.key, node.value, node.left, _right(right))
        return _left(node)
    return node


@dataclass(frozen=True, slots=True)
class Deliveries:
    root: _Node | None = None
    size: int = 0

    def __len__(self) -> int:
        return self.size

    def __contains__(self, key: object) -> bool:
        if not isinstance(key, int):
            return False
        node = self.root
        while node is not None:
            if key == node.key:
                return True
            node = node.left if key < node.key else node.right
        return False

    def add(self, value: object) -> Deliveries:
        return Deliveries(_insert(self.root, id(value), value), self.size + 1)
