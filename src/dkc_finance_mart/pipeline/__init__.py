"""QBO -> S3 bronze -> Iceberg silver ingestion.

Pure-Python pieces (registry, run-mode decisions, flattening, SQL builders,
lease, extract) live here so they are testable without Spark or AWS. The Glue
entrypoints in glue/jobs/ are thin wrappers around them.

See docs/design/qbo-ingestion-glue-iceberg.html.
"""
