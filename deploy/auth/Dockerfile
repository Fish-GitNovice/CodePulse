FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 AUTH_WEB_ROOT=/app/web
WORKDIR /app
COPY services/auth/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r requirements.txt && useradd --uid 10001 --create-home auth
COPY services/auth/ /app/
COPY src/codepulse/account/web/ /app/web/
USER auth
EXPOSE 8000
CMD ["gunicorn", "auth_service.wsgi:application", "--bind", "0.0.0.0:8000", "--workers", "2", "--threads", "4", "--timeout", "30", "--error-logfile", "-"]
