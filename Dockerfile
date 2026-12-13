FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir --require-hashes -r requirements.txt
COPY app/ app/
COPY recipes/ recipes/
RUN useradd -u 1000 -m recipes && mkdir -p /data && chown recipes /data
USER 1000
EXPOSE 8972
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8972", "--proxy-headers", "--forwarded-allow-ips", "*"]
