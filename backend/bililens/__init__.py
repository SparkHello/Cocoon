"""Local recommendation service for BiliLens.

Importing this package is deliberately side-effect free. The ASGI application
is available from :mod:`backend.bililens.main`.
"""

from .recommender import satisfaction_reward

__all__ = ["satisfaction_reward"]
