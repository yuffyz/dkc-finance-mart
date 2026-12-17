"""Ingestion pipelines: QBO and Aspire -> S3 bronze -> Iceberg silver.

Shared here: runtime (Glue/Spark plumbing), sql (Iceberg SQL builders), stores
(S3 sink, DynamoDB state), values (converters). Source-specific code lives in
qbo/ and aspire/. Everything is pure Python and testable without Spark or AWS;
the Glue entrypoints in pipeline/<source>/glue/jobs/ are thin wrappers.

Design: docs/design/qbo-ingestion-glue-iceberg.html, docs/design/aspire-ingestion-glue-iceberg.html.
"""
