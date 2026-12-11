# FIT timestamp-correction service.
#
# The runtime is pure Python standard library, so the image needs no
# third-party packages.
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    FIT_HOST=0.0.0.0 \
    FIT_PORT=8080

WORKDIR /srv

# application package (no external dependencies at runtime)
COPY app /srv/app

RUN addgroup --system fit && adduser --system --ingroup fit fit
USER fit

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
    CMD python -c "import urllib.request,sys; \
sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=4).status == 200 else 1)"

CMD ["python", "-m", "app.server"]
