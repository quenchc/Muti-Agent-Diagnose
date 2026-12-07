class IdentityError(Exception):
    def __init__(self, code: str, message: str, status: int, details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.status = status
        self.details = details


def not_found() -> IdentityError:
    return IdentityError("not_found", "未找到可操作的资源", 404)


def invalid_input(message: str) -> IdentityError:
    return IdentityError("invalid_input", message, 422)
