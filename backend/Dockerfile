FROM python:3.11-slim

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
COPY requirements.txt .
RUN pip install --no-cache-dir --require-hashes --only-binary=:all: -r requirements.txt

# Tạo thư mục lưu file upload của sinh viên
RUN mkdir -p /app/uploads

# Sao chép toàn bộ mã nguồn backend
COPY . .

ENTRYPOINT ["uvicorn", "app.main:app", "--no-proxy-headers"]
