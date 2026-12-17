class ValidationError(Exception):
    pass


def validate_login(username: str, password: str) -> bool:
    if not username:
        raise ValidationError("Username is required")
    return True
