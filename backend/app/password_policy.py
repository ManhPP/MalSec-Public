import string


def validate_password(password: str) -> str:
    """Quy tắc chung cho mật khẩu mới; không thay đổi nội dung mật khẩu."""
    if (len(password) < 8
            or not any(char.isupper() for char in password)
            or not any(char.islower() for char in password)
            or not any(char.isdecimal() for char in password)
            or not any(char in string.punctuation for char in password)):
        raise ValueError(
            "Password must be at least 8 characters and include an uppercase letter, "
            "a lowercase letter, a number and a special character."
        )
    return password
