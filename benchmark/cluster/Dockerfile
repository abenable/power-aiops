FROM python:3.13-slim
RUN pip install --no-cache-dir "fastapi==0.141.1" "uvicorn==0.52.4"
WORKDIR /app
COPY . /app
CMD ["python", "-m", "cluster.server"]
