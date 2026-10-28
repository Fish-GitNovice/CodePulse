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


def _height(node):
    return node.height if node is not None else 0


def _node(key, value, left=None, right=None):
    return _Node(key, value, left, right, 1 + max(_height(left), _height(right)))


def _left(node):
    other = node.right
    return _node(other.key, other.value, _node(node.key, node.value, node.left, other.left), other.right)


def _right(node):
    other = node.left
    return _node(other.key, other.value, other.left, _node(node.key, node.value, other.right, node.right))


def _insert(node, key, value):
    if node is None:
        return _Node(key, value)
    if key < node.key:
        node = _node(node.key, node.value, _insert(node.left, key, value), node.right)
    else:
        node = _node(node.key, node.value, node.left, _insert(node.right, key, value))
    balance = _height(node.left) - _height(node.right)
    if balance > 1:
        if key > node.left.key:
            node = _node(node.key, node.value, _left(node.left), node.right)
        return _right(node)
    if balance < -1:
        if key < node.right.key:
            node = _node(node.key, node.value, node.left, _right(node.right))
        return _left(node)
    return node


@dataclass(frozen=True, slots=True)
class Deliveries:
    root: _Node | None = None
    size: int = 0

    def __len__(self):
        return self.size

    def __contains__(self, key):
        node = self.root
        while node is not None:
            if key == node.key:
                return True
            node = node.left if key < node.key else node.right
        return False

    def add(self, value):
        return Deliveries(_insert(self.root, id(value), value), self.size + 1)
