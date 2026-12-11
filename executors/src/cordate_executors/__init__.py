"""Optional real executors; deleting this package leaves core/host mode intact."""

from .driver import Driver, create_adapter
from .base import Adapter, ExecutionContext, capabilities

__all__ = ["Driver", "create_adapter", "Adapter", "ExecutionContext", "capabilities"]
