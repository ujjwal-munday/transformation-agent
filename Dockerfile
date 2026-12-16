FROM python:3.13-slim-bookworm

# AUTH_MODE and LOG_LEVEL are not preset: an image value would override config.yaml.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    APP_ENV=production \
    OMP_NUM_THREADS=2 \
    MKL_NUM_THREADS=2

WORKDIR /app/backend

# CPU PyTorch supports the existing model and feedback-training worker.
COPY requirements.txt requirements-training.txt ./
RUN python -m pip install -r requirements.txt \
    && python -m pip install -r requirements-training.txt \
       --index-url https://download.pytorch.org/whl/cpu \
    && python -m pip check

RUN groupadd --gid 10001 app \
    && useradd --uid 10001 --gid app --create-home app

COPY --chown=app:app app ./app
COPY --chown=app:app scripts ./scripts
COPY --chown=app:app alembic ./alembic
COPY --chown=app:app alembic.ini ./alembic.ini
COPY --chown=app:app model-runs/expanded-resume-20260921-114948/ /app/model-runs/expanded-resume-20260921-114948/
RUN chown app:app /app/model-runs

USER app
EXPOSE 8000

# Dependency readiness is exposed separately at /ready.
HEALTHCHECK --interval=30s --timeout=10s --start-period=60s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/transformation-agent/health', timeout=8)" || exit 1

CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--no-access-log"]
