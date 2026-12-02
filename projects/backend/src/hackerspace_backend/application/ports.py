from typing import Protocol

from hackerspace_backend.domain import Event


class EventRepository(Protocol):
    def add(self, event: Event) -> None: ...


class IdentifierGenerator(Protocol):
    def new_id(self) -> str: ...
