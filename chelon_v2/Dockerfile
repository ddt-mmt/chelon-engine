FROM python:3.11-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY chelon_integration.py chelon_bot.py chelon_exporter.py ./

CMD ["python3", "chelon_bot.py"]
