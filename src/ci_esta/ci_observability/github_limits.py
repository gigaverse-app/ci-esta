"""Count GitHub API requests, wait out short limits and explain exhausted ones."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from datetime import datetime, timezone
from threading import Lock

import httpx

SECONDARY_ATTEMPTS = 5
# GitHub asks for at least a minute, then longer, when a secondary limit names no wait.
SECONDARY_WAIT_SECONDS = 60


class GitHubRateLimitError(RuntimeError):
    """An allowance is used up, or a secondary limit outlasted every wait."""


class MeteredTransport(httpx.BaseTransport):
    """
    Wrap a transport for a command that makes many requests, from many threads.

    GitHub has two kinds of limit. A secondary limit reacts to bursts and passes in seconds or
    minutes, so every thread waits and the request is repeated. A primary allowance refills once an
    hour, so this stops and reports when. Numbers come from each response's `x-ratelimit-*` headers.
    """

    def __init__(self, inner: httpx.BaseTransport | None = None, *, notify: Callable[[str], None] = lambda _: None,
                 sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._inner = inner or httpx.HTTPTransport()
        self._notify = notify
        self._sleep = sleep
        self._clock = clock
        self._resume_at = clock()
        self._lock = Lock()
        self.requests: dict[str, int] = {"core": 0, "graphql": 0}
        self.remaining: dict[str, int] = {}

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        resource = "graphql" if request.url.path.endswith("/graphql") else "core"
        for attempt in range(1, SECONDARY_ATTEMPTS + 1):
            # Requests sent during a pause prolong it, so no thread starts one.
            while (left := self._resume_at - self._clock()) > 0:
                self._sleep(left)
            response = self._inner.handle_request(request)
            self._record(resource, response)
            reason = self._limit(resource, response)
            if reason is None:
                return response
            if reason == "primary":
                raise GitHubRateLimitError(_exhausted(resource, response.headers.get("x-ratelimit-reset")))
            wait = int(response.headers.get("retry-after") or SECONDARY_WAIT_SECONDS * 2 ** (attempt - 1))
            response.close()
            if attempt < SECONDARY_ATTEMPTS:
                self._pause(wait)
        raise GitHubRateLimitError(
            f"GitHub's secondary rate limit was still active after {SECONDARY_ATTEMPTS} attempts; "
            "lower --concurrency or try again in a few minutes")

    def close(self) -> None:
        self._inner.close()

    def _pause(self, seconds: int) -> None:
        with self._lock:
            now = self._clock()
            announced = self._resume_at > now
            self._resume_at = max(self._resume_at, now + seconds)
        if not announced:
            self._notify(f"GitHub asked for a pause (secondary rate limit); continuing in {seconds} s")

    def _record(self, resource: str, response: httpx.Response) -> None:
        with self._lock:
            self.requests[resource] += 1
            if (remaining := response.headers.get("x-ratelimit-remaining")) is not None:
                # GitHub can answer from two counters for one account; the lower one refuses first.
                self.remaining[resource] = min(int(remaining), self.remaining.get(resource, int(remaining)))

    @staticmethod
    def _limit(resource: str, response: httpx.Response) -> str | None:
        """GraphQL can report either limit with status 200 and an `errors` list."""
        refused = response.status_code in {403, 429}
        if not refused and not (resource == "graphql" and response.status_code == 200):
            return None
        body = response.read()
        if not refused:
            if b'"errors"' not in body:
                return None
            errors = json.loads(body).get("errors") or []
            if any(error.get("type") in {"RATE_LIMITED", "RATE_LIMIT"} for error in errors):
                return "primary"
            body = json.dumps(errors).encode()
        if b"secondary rate limit" in body.lower() or "retry-after" in response.headers:
            return "secondary"
        if refused and (response.headers.get("x-ratelimit-remaining") == "0" or response.status_code == 429):
            return "primary"
        return None


def _exhausted(resource: str, reset: str | None) -> str:
    when = "within an hour"
    if reset is not None:
        moment = datetime.fromtimestamp(int(reset), timezone.utc)
        minutes = max(0, round((moment - datetime.now(timezone.utc)).total_seconds() / 60))
        when = f"at {moment:%H:%M} UTC, in about {minutes} min"
    name = "GraphQL" if resource == "graphql" else "REST"
    return f"this account's hourly GitHub {name} allowance is used up; it refills {when}"
