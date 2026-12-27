"""Exceptions and cancellation shared by the synchronization modules."""

from __future__ import annotations

import threading


class SyncError(Exception):
    """An expected validation or synchronization error."""


class SyncCancelled(SyncError):
    """A run was stopped on purpose before it finished."""

    def __init__(self, reason: str = "user"):
        super().__init__(
            "LocalSync was stopped while this run was in progress."
            if reason == "shutdown"
            else "The run was stopped before it finished."
        )
        self.reason = reason


class SafetyStop(SyncError):
    """An automatic run refused to continue because it looked destructive."""


class SourceLost(SyncError):
    """The source folder disappeared, so nothing that follows can be trusted."""


class RemoteUnavailable(SyncError):
    """A remote server cannot be used, so its remaining operations are pointless."""

    def __init__(self, message: str, *, retryable: bool = True):
        super().__init__(message)
        # Repeating a rejected login can lock the account, so that is never retried.
        self.retryable = retryable


class CancelToken:
    """Lets one thread ask a running synchronization in another thread to stop."""

    def __init__(self) -> None:
        self._event = threading.Event()
        self.reason = ""

    def cancel(self, reason: str = "user") -> None:
        if not self._event.is_set():
            self.reason = reason
            self._event.set()

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    def raise_if_cancelled(self) -> None:
        if self._event.is_set():
            raise SyncCancelled(self.reason or "user")

    def wait(self, seconds: float) -> None:
        """Sleep, but return with an exception as soon as cancellation is requested."""

        if self._event.wait(max(0.0, seconds)):
            raise SyncCancelled(self.reason or "user")
