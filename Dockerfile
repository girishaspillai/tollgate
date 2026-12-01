FROM python:3.12-slim

WORKDIR /app
RUN useradd --create-home tollgate
COPY pyproject.toml README.md ./
COPY tollgate ./tollgate
RUN pip install --no-cache-dir .

USER tollgate
ENV TOLLGATE_DB=/home/tollgate/tollgate.db \
    TOLLGATE_PROVIDER=fake
EXPOSE 8000
HEALTHCHECK CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health')"
CMD ["uvicorn", "tollgate.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
