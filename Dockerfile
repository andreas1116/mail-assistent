FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    MAIL_ASSISTENT_CONFIG=/config/einstellungen.toml \
    WEB_PORT=8085 \
    TZ=Europe/Berlin

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir --root-user-action=ignore -r /app/requirements.txt

COPY app/ /app/

VOLUME /config
EXPOSE 8085

ENTRYPOINT ["python", "/app/mail_assistent.py"]
