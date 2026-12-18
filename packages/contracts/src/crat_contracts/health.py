from typing import Literal

from .common import Contract


class HealthResponse(Contract):
    """Доступность процесса API без проверки внешних зависимостей."""

    service: Literal["crat-api"]
    status: Literal["ok"]
