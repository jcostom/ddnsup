FROM python:3.15.2-slim-bookworm

COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt && rm /tmp/requirements.txt

COPY --chmod=755 ./ddnsup.py /app/ddnsup.py

VOLUME "/config"

# Run unprivileged by default; override with --user / user: if needed.
USER 1000:1000

HEALTHCHECK --interval=60s --timeout=10s --start-period=60s --retries=3 \
    CMD [ "python3", "/app/ddnsup.py", "--healthcheck" ]

ENTRYPOINT [ "python3", "-u", "/app/ddnsup.py" ]
