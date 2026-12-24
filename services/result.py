"""业务服务的统一返回结果。"""

from dataclasses import dataclass
from typing import Any


@dataclass
class Result:
    """封装服务方法的结果，用于返回给 Handler 处理器。"""

    success: bool
    message: str = ""
    private_message: str | int | None = None
    keyboard: Any | None = None
    extra_data: Any | None = None
