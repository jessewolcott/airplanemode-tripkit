FROM python:3.12-slim
WORKDIR /app
# Fewer malloc arenas: calendar parses run on worker threads, and each arena keeps its peak.
ENV MALLOC_ARENA_MAX=2
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
# Run unprivileged. /data is created here so a new named volume inherits this owner.
RUN useradd --system --uid 10001 trip && mkdir -p /data && chown trip /data
USER trip
VOLUME /data
EXPOSE 8000
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000"]
