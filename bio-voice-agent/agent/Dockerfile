FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
# Voice path also needs: pip install "pipecat-ai[aws,silero,websocket]"
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
EXPOSE 8000 8765
# Default: text/image WebSocket API. For the voice loop run pipeline.py instead.
CMD ["python", "server.py", "--host", "0.0.0.0", "--port", "8000"]
