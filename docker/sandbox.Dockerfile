FROM python:3.12-slim

# Keep Python output unbuffered and avoid .pyc writes inside read-only containers
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN pip install --no-cache-dir \
    pandas==2.2.3 \
    numpy==2.2.3 \
    openpyxl==3.1.5 \
    plotly==6.0.0

# Create a dedicated non-root user so container processes never run as UID 0
RUN useradd --create-home --shell /bin/sh sandbox
USER sandbox
WORKDIR /out
