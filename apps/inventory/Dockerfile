# 1. Start from an official, small Python image
FROM python:3.12-slim

# 2. Python settings that suit containers
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# 3. Install dependencies first (cached unless requirements.txt changes)
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 4. Then copy the code (changes often, so it goes last)
COPY main.py .

# 5. Don't run as root
RUN useradd --create-home --uid 10001 appuser
USER 10001

EXPOSE 8000

# 6. Start with tracing, listening on all interfaces
CMD ["opentelemetry-instrument", "uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]