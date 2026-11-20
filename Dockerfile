FROM python:3.12-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements-production.txt ./
RUN pip install --no-cache-dir -r requirements-production.txt \
    && groupadd --gid 10001 attendance \
    && useradd --uid 10001 --gid attendance --no-create-home attendance
COPY attendance ./attendance
COPY static ./static
COPY templates ./templates
COPY scripts/import_postgres.py ./scripts/import_postgres.py
COPY app_v3.py wsgi.py gunicorn.conf.py ./
USER attendance
EXPOSE 8080
CMD ["gunicorn", "--config", "gunicorn.conf.py", "wsgi:app"]
