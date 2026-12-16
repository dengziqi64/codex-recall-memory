"""Independent bidirectional sync engine between local curated memory and Recall."""

from .canonical import (
    build_diff_lines,
    canonical_text,
    content_fingerprint,
    normalize_business_key,
    similarity_score,
)
from .privacy import (
    DEFAULT_CLOUD_SHARE_TAG,
    DEFAULT_LOCAL_ALLOW_MARKERS,
    SensitivityMatch,
    check_sensitive_content,
    is_excluded_cloud_record,
    is_excluded_local_record,
    sanitize_status_summary,
    validate_status_summary_payload,
)

__version__ = "1.0.0"

__all__ = [
    "__version__",
    "DEFAULT_CLOUD_SHARE_TAG",
    "DEFAULT_LOCAL_ALLOW_MARKERS",
    "SensitivityMatch",
    "build_diff_lines",
    "canonical_text",
    "check_sensitive_content",
    "content_fingerprint",
    "is_excluded_cloud_record",
    "is_excluded_local_record",
    "normalize_business_key",
    "sanitize_status_summary",
    "similarity_score",
    "validate_status_summary_payload",
]
