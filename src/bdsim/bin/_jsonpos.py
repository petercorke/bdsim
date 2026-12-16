"""
A JSON reader that remembers where each value is, so that ``bdlint`` can report
line numbers and change single values without reformatting the file.
"""

from __future__ import annotations

import json
import re
from bisect import bisect_right
from dataclasses import dataclass, field
from json.decoder import scanstring  # type: ignore[attr-defined]
from typing import Any

_SPACE = re.compile(r"[ \t\n\r]*")
_ATOM = re.compile(r"-?Infinity|NaN|true|false|null|-?\d+(\.\d+)?([eE][+-]?\d+)?")


@dataclass
class Node:
    """A JSON value and the span ``text[start:end]`` that holds it."""

    value: Any
    start: int
    end: int
    #: the value nodes of an object, by key, or the element nodes of an array
    children: Any = field(default=None)

    def __getitem__(self, key: Any) -> "Node":
        return self.children[key]

    def get(self, key: str) -> "Node | None":
        return self.children.get(key) if isinstance(self.children, dict) else None


class Source:
    """The text of a JSON file, parsed into a tree of :class:`Node`."""

    def __init__(self, text: str) -> None:
        """
        :param text: the contents of the file
        :raises json.JSONDecodeError: the text is not JSON
        """
        self.text = text
        json.loads(text)  # for its error messages; the text below is known to be good
        self._newlines = [i for i, c in enumerate(text) if c == "\n"]
        self.root = self._parse(self._skip(0))

    def position(self, offset: int) -> tuple[int, int]:
        """The line and column, both from 1, of an offset into the text."""
        line = bisect_right(self._newlines, offset - 1)
        start = self._newlines[line - 1] + 1 if line else 0
        return line + 1, offset - start + 1

    def _skip(self, i: int) -> int:
        return _SPACE.match(self.text, i).end()  # type: ignore[union-attr]

    def _parse(self, i: int) -> Node:
        c = self.text[i]
        if c == '"':
            value, end = scanstring(self.text, i + 1)
            return Node(value, i, end)
        if c in "[{":
            return self._parse_container(i)
        match = _ATOM.match(self.text, i)
        assert match is not None
        return Node(json.loads(match.group()), i, match.end())

    def _parse_container(self, i: int) -> Node:
        is_object = self.text[i] == "{"
        close = "}" if is_object else "]"
        children: Any = {} if is_object else []
        value: Any = {} if is_object else []
        j = self._skip(i + 1)
        while self.text[j] != close:
            if is_object:
                key, j = scanstring(self.text, j + 1)
                j = self._skip(self._skip(j) + 1)  # past the colon
            node = self._parse(j)
            if is_object:
                children[key] = node
                value[key] = node.value
            else:
                children.append(node)
                value.append(node.value)
            j = self._skip(node.end)
            if self.text[j] == ",":
                j = self._skip(j + 1)
        return Node(value, i, j + 1, children)

    def removals(self, array: Node, drop: set[int]) -> list[tuple[int, int, str]]:
        """
        The edits that take elements out of an array, leaving the layout of the
        others, and any edits made to them, as they were.

        :param array: an array node
        :param drop: the indices of the elements to remove
        :return: ``(start, end, "")`` spans of text to delete
        """
        items = array.children
        edits = []
        for i in sorted(drop):
            if i - 1 in drop:
                continue  # part of the run already taken
            j = i
            while j + 1 in drop:
                j += 1
            if i > 0:  # from the end of the one before, taking the comma
                span = items[i - 1].end, items[j].end
            elif j + 1 < len(items):
                span = items[0].start, items[j + 1].start
            else:  # everything
                span = array.start + 1, array.end - 1
            edits.append((*span, ""))
        return edits
