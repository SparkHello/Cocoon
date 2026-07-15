"""Local recommendation service for Cocoon.

Importing this package is deliberately side-effect free. The ASGI application
is available from :mod:`backend.cocoon.main`.
"""

from .recommender import satisfaction_reward

__all__ = ["satisfaction_reward"]
