import pytest

from app.auth import ValidationError, validate_login


def test_valid_login():
    assert validate_login("rishab", "secret")


def test_empty_username_rejected():
    with pytest.raises(ValidationError):
        validate_login("", "secret")
