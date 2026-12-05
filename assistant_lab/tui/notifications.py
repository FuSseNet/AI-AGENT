"""Delivery of transient UI feedback; task state stays in the conversation."""
from typing import Protocol


class NoticeSink(Protocol):
    def info(self, message: str) -> None: ...
    def error(self, message: str) -> None: ...


class TextualNotices:
    def __init__(self, notify):
        self.notify = notify

    def info(self, message: str) -> None:
        self.notify(message, severity="information")

    def error(self, message: str) -> None:
        self.notify(message, severity="error")
