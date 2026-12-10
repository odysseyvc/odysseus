# The image Odysseus runs in on a server. Only the program itself goes in:
# no keys, no data, no tests, no site.
FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

RUN apt-get update \
    && apt-get install -y --no-install-recommends libatomic1 \
    && python -m playwright install-deps chromium \
    && python -m playwright install chromium \
    && chmod -R a+rX /ms-playwright \
    && rm -rf /var/lib/apt/lists/*

COPY odysseus ./odysseus
COPY scripts/doctor.py ./scripts/doctor.py

# The backup tool the guard uses (see deploy/guard.py): one file, fetched from its makers and checked against the
# checksum they publish before it is kept.
RUN python -c "import bz2,hashlib,urllib.request as u; d=u.urlopen('https://github.com/restic/restic/releases/download/v0.20.0/restic_0.20.0_linux_amd64.bz2').read(); assert hashlib.sha256(d).hexdigest()=='0ccd9fa7885074a24603b051e01bf9bd8b5e45d6a1791e9d9887e9e9372107f7', 'checksum'; open('/usr/local/bin/restic','wb').write(bz2.decompress(d))"     && chmod 755 /usr/local/bin/restic && restic version

# What starts first and stays beside the program: the fence, the restore of an empty disk, the backups.
COPY deploy/guard.py deploy/bucket.py deploy/drill_stub.py ./deploy/

# The program runs as an ordinary user, not as root.
RUN useradd --create-home app && mkdir -p /data

# Everything Odysseus must keep (memory, schedule, log) lives in /data, which
# the host mounts from a disk that outlives the machine.
ENV ODYSSEUS_DATA_DIR=/data

# A mounted disk arrives owned by root, so its ownership is handed to the
# program's user at start-up, and then the program is started as that user.
# The guard does both. With no bucket in the settings it does nothing else.
CMD ["python", "/app/deploy/guard.py"]
