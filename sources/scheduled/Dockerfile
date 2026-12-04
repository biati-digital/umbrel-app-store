FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && useradd -u 1000 -m scheduler \
    && install -d -m 0700 -o 1000 -g 1000 /data /secrets
COPY scheduler.py app.py index.html mail.html ./
USER 1000:1000
ENV DATA_DIR=/data SECRET_DIR=/secrets PORT=47821 BIND_HOST=0.0.0.0 PYTHONDONTWRITEBYTECODE=1
EXPOSE 47821
CMD ["python", "app.py"]
