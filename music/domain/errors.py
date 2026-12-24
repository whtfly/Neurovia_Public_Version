"""Ошибки управления временем и отменой музыкальных операций."""


class SingleFlightTimeout(TimeoutError):
    """Истёк дедлайн ожидания общей операции."""


class SingleFlightCancelled(RuntimeError):
    """Ожидание общей операции отменено вызывающим пользователем."""
