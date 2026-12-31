FROM python:3.13-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1 DB_PATH=/data/meawbot.db
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY bot.py storage.py texts.py ./
CMD ["python", "bot.py"]
