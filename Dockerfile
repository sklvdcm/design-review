FROM python:3.12-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && python -m playwright install --with-deps chromium
RUN useradd --create-home --uid 10001 review && mkdir -p /data && chown -R review:review /data /ms-playwright /app
COPY --chown=review:review server.py worker.py storage.py browser_capture.py review_core.py image_diff.py config_validation.py access.py manage.py ./
COPY --chown=review:review web/ ./web/
USER review
ENV HOST=0.0.0.0 PORT=8765 DATA_DIR=/data REVIEW_COOKIE_SECURE=1
EXPOSE 8765
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/', timeout=3)" || exit 1
CMD ["python", "server.py"]
