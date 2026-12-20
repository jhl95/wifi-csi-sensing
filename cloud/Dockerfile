FROM python:3.11-slim
WORKDIR /app
COPY cloud/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r requirements.txt
COPY cloud /app/cloud
ENV PYTHONUNBUFFERED=1
USER 65532:65532
CMD ["python", "-m", "cloud.ingest"]
