class ServiceError(Exception):
    """Safe application error, suitable for the presentation layer."""


class ProvisioningError(ServiceError):
    pass
