"""Connected computers, Session execution choices and native capability routing."""

from ._store import PHONE_CAPABILITIES
from .computers import ComputerError, ComputerInfo, ComputerRegistry
from .policy import DEFAULT_EXECUTION, normalize_execution

__all__ = [
    "DEFAULT_EXECUTION",
    "PHONE_CAPABILITIES",
    "ComputerError",
    "ComputerInfo",
    "ComputerRegistry",
    "normalize_execution",
]
