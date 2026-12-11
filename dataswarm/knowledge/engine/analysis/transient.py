"""Narrow retries for transport failures, never for SQL or semantic validation."""
import re


def is_transient(value: object) -> bool:
    return bool(re.search(r"connection (?:reset|refused|aborted)|connectionreseterror|connecttimeout|"
                          r"readtimeout|timed? out|temporarily unavailable|server has gone away|"
                          r"lost connection|\b(?:429|502|503|504)\b", str(value), re.I))
