"""S3 sink and DynamoDB state reader shared by the QBO and Aspire extract jobs."""

from __future__ import annotations

from typing import Protocol


class Sink(Protocol):
    def put(self, key: str, body: bytes, content_type: str = ...) -> None: ...


class StateStore(Protocol):
    def get(self, entity: str) -> dict | None: ...


class S3Sink:
    def __init__(self, bucket: str, client=None):
        if client is None:
            import boto3

            client = boto3.client("s3")
        self.bucket = bucket
        self._s3 = client

    def put(self, key: str, body: bytes, content_type: str = "application/octet-stream") -> None:
        self._s3.put_object(Bucket=self.bucket, Key=key, Body=body, ContentType=content_type)

    def uri(self, key: str) -> str:
        return f"s3://{self.bucket}/{key}"


class DynamoStateStore:
    """Reads <source>-ingest-state-<env>. Writes happen in the state machine."""

    def __init__(self, table: str, client=None):
        if client is None:
            import boto3

            client = boto3.client("dynamodb")
        self.table = table
        self._ddb = client

    def get(self, entity: str) -> dict | None:
        item = self._ddb.get_item(
            TableName=self.table, Key={"entity": {"S": entity}}, ConsistentRead=True
        ).get("Item")
        if not item:
            return None
        return {k: next(iter(v.values())) for k, v in item.items()}
