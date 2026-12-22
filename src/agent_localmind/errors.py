"""带退出码和错误码的异常类型。"""

from __future__ import annotations

from .constants import (
    EXIT_ENV_OR_PERM_ERROR,
    EXIT_INTERNAL_DB_ERROR,
    EXIT_RESOURCE_NOT_FOUND,
    EXIT_USAGE_ERROR,
)


class AgentLocalMindError(Exception):
    """所有可预期错误的基类。"""

    exit_code: int = EXIT_INTERNAL_DB_ERROR
    error_code: str = "INTERNAL_ERROR"

    def __init__(self, message: str, error_code: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        if error_code is not None:
            self.error_code = error_code

    def to_dict(self) -> dict[str, object]:
        return {"error_code": self.error_code, "exit_code": self.exit_code, "message": self.message}


class UsageError(AgentLocalMindError):
    """参数、配置或游标不合法（退出码 1）。"""

    exit_code = EXIT_USAGE_ERROR
    error_code = "INVALID_ARGUMENTS"


class EnvOrPermissionError(AgentLocalMindError):
    """数据目录不存在或不可读（退出码 2）。"""

    exit_code = EXIT_ENV_OR_PERM_ERROR
    error_code = "ENV_OR_PERMISSION_ERROR"


class ResourceNotFoundError(AgentLocalMindError):
    """找不到会话（退出码 4）。"""

    exit_code = EXIT_RESOURCE_NOT_FOUND
    error_code = "SESSION_NOT_FOUND"


class InternalDatabaseError(AgentLocalMindError):
    """索引库读写失败（退出码 5）。"""

    exit_code = EXIT_INTERNAL_DB_ERROR
    error_code = "INDEX_ERROR"
