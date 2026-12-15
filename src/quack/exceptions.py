class CacheCorruptionError(Exception):
    pass


class ChecksumError(CacheCorruptionError):
    pass


class ConfigError(Exception):
    pass


class CloudStorageError(Exception):
    def __init__(self, message: str, details: str = "", code: str | None = None):
        self.message = message
        self.details = details
        self.code = code
        super().__init__(f"{message}: {details}" if details else message)


class CloudStorageTransientError(CloudStorageError):
    pass


class CacheSecurityError(Exception):
    pass


class CacheMissError(Exception):
    """A cache-only execution found no restorable cache, so the caller decides whether to build."""


class CommandTerminatedError(Exception):
    """Quack is shutting down after a signal, so no further command may start."""
