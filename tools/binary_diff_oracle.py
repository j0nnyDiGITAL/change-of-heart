"""
Binary difference oracle alias routing to core.binary_oracle.
"""

from core.binary_oracle import (
    DOCUMENTED_OFFSET_RANGES,
    audit_save_mutation,
    classify_diff_range,
    find_byte_diff_ranges,
    verify_no_op_preservation,
)

__all__ = [
    "DOCUMENTED_OFFSET_RANGES",
    "audit_save_mutation",
    "classify_diff_range",
    "find_byte_diff_ranges",
    "verify_no_op_preservation",
]
