# Same pinned python:3.11-alpine image as the main Dockerfile
FROM python@sha256:0d55920083f1ce1e38ac292e2772f924b4f8bb4188d336c79bf66963039e6146

WORKDIR /app
COPY main.py .

# Cloud Run sends requests to the container's external interface
ENV HOST=0.0.0.0

RUN addgroup -S appgroup && adduser -S appuser -G appgroup
USER appuser

CMD ["python", "main.py"]
