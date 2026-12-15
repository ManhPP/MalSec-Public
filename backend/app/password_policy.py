import secrets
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


def generate_initial_password(length: int = 16) -> str:
    """Mật khẩu khởi tạo ngẫu nhiên, riêng cho từng tài khoản, luôn đạt validate_password (TC-104)."""
    alphabet = string.ascii_letters + string.digits + "!@#$%^&*-_"
    while True:
        password = "".join(secrets.choice(alphabet) for _ in range(length))
        try:
            return validate_password(password)
        except ValueError:
            continue
