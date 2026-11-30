# The watcher: a small machine in another region that looks at the first one every minute. See watcher.py.
# Built with this folder as its context:  fly deploy deploy --config watcher.fly.toml
FROM python:3.13-slim
ENV PYTHONUNBUFFERED=1
WORKDIR /app
COPY watcher.py bucket.py ./
RUN useradd --create-home app
USER app
CMD ["python", "/app/watcher.py"]
