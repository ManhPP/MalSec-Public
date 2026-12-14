FROM python:3.11-slim@sha256:7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34

WORKDIR /app

# Cài đặt các gói hệ thống cần thiết cho psycopg2, nén/giải nén, genisoimage và ssh client
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    libpq-dev \
    unzip \
    openssh-client \
    genisoimage \
    && rm -rf /var/lib/apt/lists/*

# Sao chép và cài đặt các thư viện Python
# TC-089: chỉ cài đúng phiên bản + hash đã khóa, chỉ nhận wheel (không chạy setup.py của gói nguồn)
COPY requirements.lock .
RUN pip install --no-cache-dir --require-hashes --only-binary=:all: -r requirements.lock

# Tạo thư mục lưu file upload của sinh viên
RUN mkdir -p /app/uploads

# Sao chép toàn bộ mã nguồn backend
COPY . .

ENTRYPOINT ["uvicorn", "app.main:app"]
