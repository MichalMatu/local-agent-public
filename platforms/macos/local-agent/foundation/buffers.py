"""Bounded and truncation-aware UTF-8 command text accumulator."""
from __future__ import annotations

from collections import deque


class BoundedTextBuffer:
    """Retain only the newest text up to a strict character limit."""

    def __init__(self, limit: int) -> None:
        if limit < 1:
            raise ValueError("buffer limit must be positive")
        self.limit = limit
        self._chunks: deque[str] = deque()
        self._chars = 0
        self._total_chars = 0

    def append(self, text: str) -> None:
        if not text:
            return
        self._total_chars += len(text)
        if len(text) >= self.limit:
            self._chunks.clear()
            self._chunks.append(text[-self.limit :])
            self._chars = self.limit
            return

        self._chunks.append(text)
        self._chars += len(text)
        overflow = self._chars - self.limit
        while overflow > 0 and self._chunks:
            first = self._chunks[0]
            if len(first) <= overflow:
                self._chunks.popleft()
                self._chars -= len(first)
                overflow = self._chars - self.limit
                continue
            self._chunks[0] = first[overflow:]
            self._chars -= overflow
            overflow = 0

    def text(self) -> str:
        return "".join(self._chunks)

    def __len__(self) -> int:
        return self._chars

    @property
    def truncated(self) -> bool:
        return self._total_chars > self.limit
