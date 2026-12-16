"""Where the QBO refresh token lives.

The refresh token is the one credential that MUST survive across runs and MUST
be updated in place when Intuit rotates it. Everything else can be re-derived.

Two backends, selected with SECRET_BACKEND:

    file (default)  ~/.dkc/<name>, mode 0600. For laptop use.
    aws             AWS Secrets Manager. For Airflow/EKS.

Both expose the same two calls so the token manager does not care which is in
play, and moving from laptop to cluster is an environment variable.
"""

from __future__ import annotations

import os
from pathlib import Path

LOCAL_DIR = Path(os.environ.get("DKC_SECRET_DIR", Path.home() / ".dkc"))


class SecretNotFound(KeyError):
    pass


class FileStore:
    """Local files under ~/.dkc, one secret per file, owner-read-only."""

    def __init__(self, directory: Path = LOCAL_DIR):
        self.directory = Path(directory)

    def _path(self, name: str) -> Path:
        # Secret ids are namespaced like "qbo/dkc/refresh_token"; flatten so we
        # never create surprise directory trees from a config typo.
        return self.directory / name.replace("/", "__")

    def get(self, name: str) -> str:
        path = self._path(name)
        if not path.exists():
            raise SecretNotFound(f"{path} does not exist")
        return path.read_text().strip()

    def put(self, name: str, value: str) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        # 0700 on the dir, 0600 on the file: a refresh token is a bearer
        # credential good for 100 days.
        os.chmod(self.directory, 0o700)
        path = self._path(name)
        path.write_text(value.strip() + "\n")
        os.chmod(path, 0o600)


class AwsSecretsManagerStore:
    """AWS Secrets Manager. Creates the secret on first write."""

    def __init__(self, region: str | None = None):
        import boto3  # imported lazily so laptop use needs no boto3

        # No hard-coded fallback: boto3 resolves AWS_REGION / AWS_DEFAULT_REGION
        # and then the profile's region. DKC's account blocks us-east-1, so a
        # default here would silently point at a region that refuses every call.
        self._client = boto3.client("secretsmanager", region_name=region)

    def get(self, name: str) -> str:
        from botocore.exceptions import ClientError

        try:
            return self._client.get_secret_value(SecretId=name)["SecretString"].strip()
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "ResourceNotFoundException":
                raise SecretNotFound(name) from exc
            raise

    def put(self, name: str, value: str) -> None:
        from botocore.exceptions import ClientError

        try:
            self._client.put_secret_value(SecretId=name, SecretString=value)
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "ResourceNotFoundException":
                self._client.create_secret(Name=name, SecretString=value)
            else:
                raise


def get_store():
    backend = os.environ.get("SECRET_BACKEND", "file").lower()
    if backend == "aws":
        return AwsSecretsManagerStore()
    if backend == "file":
        return FileStore()
    raise ValueError(f"Unknown SECRET_BACKEND={backend!r} (expected 'file' or 'aws')")
