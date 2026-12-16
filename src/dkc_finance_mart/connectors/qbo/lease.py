"""The shared QBO API lease: one token holder at a time.

Dev, prod and the laptop CLI share ONE production refresh token
(qbo/dkc/refresh_token). Intuit may rotate it on every refresh, so two holders
refreshing at once can leave one with a superseded token and a dead pipeline.
Anything that refreshes must hold this lease first.

The lease is one item in DynamoDB table `qbo-api-lease`, taken with a
conditional PutItem: free if absent or expired. The holder renews it on a
background thread and deletes it when done. If the holder dies, the TTL lets
the next caller in after `ttl_seconds`.

    with ApiLease.from_env(holder="prod/run-123").hold(wait_seconds=1800):
        ...  # refresh tokens, call QBO

Within the holding process `held_here()` is True, so TokenManager does not try
to take the lease a second time.
"""

from __future__ import annotations

import logging
import os
import socket
import threading
import time
import uuid
from contextlib import contextmanager
from typing import Iterator

log = logging.getLogger(__name__)

LEASE_KEY = "qbo-api"
ENV_TABLE = "QBO_API_LEASE_TABLE"

_local_holds = 0
_local_lock = threading.Lock()


class LeaseBusy(RuntimeError):
    """Another holder kept the lease for longer than we were willing to wait."""


def held_here() -> bool:
    return _local_holds > 0


def lease_enabled() -> bool:
    """Leasing applies when the token lives in AWS and a table is configured."""
    return bool(os.environ.get(ENV_TABLE)) and os.environ.get("SECRET_BACKEND", "file").lower() == "aws"


def default_holder() -> str:
    return f"{os.environ.get('DKC_ENV', 'local')}/{socket.gethostname()}/{uuid.uuid4().hex[:8]}"


class ApiLease:
    def __init__(
        self,
        table: str,
        holder: str,
        *,
        ttl_seconds: int = 1800,
        renew_seconds: int = 300,
        poll_seconds: int = 20,
        client=None,
        clock=time.time,
        sleep=time.sleep,
    ):
        self.table = table
        self.holder = holder
        self.ttl = ttl_seconds
        self.renew_every = renew_seconds
        self.poll = poll_seconds
        self._clock = clock
        self._sleep = sleep
        if client is None:
            import boto3

            client = boto3.client("dynamodb")
        self._ddb = client
        self._stop = threading.Event()
        self._renewer: threading.Thread | None = None

    @classmethod
    def from_env(cls, holder: str | None = None, **kwargs) -> "ApiLease":
        table = os.environ.get(ENV_TABLE)
        if not table:
            raise RuntimeError(f"{ENV_TABLE} is not set")
        return cls(table, holder or default_holder(), **kwargs)

    # -- primitives ------------------------------------------------------------

    def try_acquire(self) -> bool:
        now = int(self._clock())
        try:
            self._ddb.put_item(
                TableName=self.table,
                Item={
                    "lease": {"S": LEASE_KEY},
                    "holder": {"S": self.holder},
                    "acquired_at": {"N": str(now)},
                    "expires_at": {"N": str(now + self.ttl)},
                },
                ConditionExpression="attribute_not_exists(#l) OR expires_at < :now OR holder = :me",
                ExpressionAttributeNames={"#l": "lease"},
                ExpressionAttributeValues={":now": {"N": str(now)}, ":me": {"S": self.holder}},
            )
            return True
        except self._ddb.exceptions.ConditionalCheckFailedException:
            return False

    def current_holder(self) -> str | None:
        item = self._ddb.get_item(
            TableName=self.table, Key={"lease": {"S": LEASE_KEY}}, ConsistentRead=True
        ).get("Item")
        return item["holder"]["S"] if item else None

    def renew(self) -> bool:
        now = int(self._clock())
        try:
            self._ddb.update_item(
                TableName=self.table,
                Key={"lease": {"S": LEASE_KEY}},
                UpdateExpression="SET expires_at = :exp",
                ConditionExpression="holder = :me",
                ExpressionAttributeValues={":exp": {"N": str(now + self.ttl)}, ":me": {"S": self.holder}},
            )
            return True
        except self._ddb.exceptions.ConditionalCheckFailedException:
            return False

    def release(self) -> None:
        try:
            self._ddb.delete_item(
                TableName=self.table,
                Key={"lease": {"S": LEASE_KEY}},
                ConditionExpression="holder = :me",
                ExpressionAttributeValues={":me": {"S": self.holder}},
            )
        except self._ddb.exceptions.ConditionalCheckFailedException:
            log.warning("Lease was no longer ours at release (expired and taken over?)")

    # -- high level ------------------------------------------------------------

    def acquire(self, wait_seconds: int) -> None:
        deadline = self._clock() + wait_seconds
        while True:
            if self.try_acquire():
                log.info("Acquired QBO API lease as %s", self.holder)
                return
            if self._clock() >= deadline:
                raise LeaseBusy(
                    f"QBO API lease held by {self.current_holder()!r} for more than "
                    f"{wait_seconds}s; giving up."
                )
            log.info("QBO API lease held by %s; waiting %ss", self.current_holder(), self.poll)
            self._sleep(self.poll)

    def _renew_loop(self) -> None:
        while not self._stop.wait(self.renew_every):
            if not self.renew():
                log.error("Lost the QBO API lease during renewal.")
                return

    @contextmanager
    def hold(self, wait_seconds: int = 1800, renew: bool = True) -> Iterator["ApiLease"]:
        global _local_holds
        self.acquire(wait_seconds)
        with _local_lock:
            _local_holds += 1
        if renew:
            self._stop.clear()
            self._renewer = threading.Thread(target=self._renew_loop, name="qbo-lease-renew", daemon=True)
            self._renewer.start()
        try:
            yield self
        finally:
            self._stop.set()
            if self._renewer:
                self._renewer.join(timeout=5)
            with _local_lock:
                _local_holds -= 1
            self.release()
