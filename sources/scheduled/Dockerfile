FROM python:3.13-alpine3.25@sha256:b47659d21a60135f52f162f9a9234784dcef99bdbaf6cd57c8486bfd0eddb29d
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir --only-binary=:all: -r requirements.txt \
    && mkdir -p /data /secrets \
    && chown 1000:1000 /data /secrets \
    && chmod 0700 /data /secrets
COPY scheduler.py app.py index.html ./
USER 1000:1000
ENV DATA_DIR=/data SECRET_DIR=/secrets PORT=47821 BIND_HOST=0.0.0.0 PYTHONDONTWRITEBYTECODE=1
EXPOSE 47821
CMD ["python", "app.py"]
