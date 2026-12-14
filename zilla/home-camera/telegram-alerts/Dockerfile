FROM python:3.13-slim
RUN pip install --no-cache-dir paho-mqtt==2.1.0
WORKDIR /app
COPY alerts.py .
USER 65534:65534
ENTRYPOINT ["python", "-u", "alerts.py"]
