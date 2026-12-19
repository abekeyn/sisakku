# Google Cloud Run 用。アプリ本体はPC・今のクラウドと同じもの（cloud/serve.py から起動する）
FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 TZ=Asia/Tokyo PLAYWRIGHT_BROWSERS_PATH=/opt/browsers
WORKDIR /app
COPY requirements.txt cloud/constraints.txt ./
RUN pip install --no-cache-dir -r requirements.txt -c constraints.txt
# 「PCなしで送り状を発行・印刷」で使うブラウザ
RUN playwright install --with-deps --only-shell chromium
COPY . .
CMD ["python", "cloud/serve.py"]
