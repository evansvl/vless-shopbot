class RemnawaveError(Exception):
    def __init__(self, operation: str, status: int | None = None):
        self.operation = operation
        self.status = status
        super().__init__(f"Remnawave {operation} failed" + (f" (HTTP {status})" if status else ""))
