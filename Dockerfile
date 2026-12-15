FROM python:3.15-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    VIRTUAL_ENV=/opt/venv \
    PATH=/opt/venv/bin:$PATH

# Lets the owner run `sudo apt-get ...` (or any root command) from /term without a password.
# /term is owner-only. Build with --build-arg ALLOW_SUDO=false to leave sudo out of the image.
# Outside this image /term refuses sudo unless ALLOW_SUDO=true is set (opt-in).
ARG ALLOW_SUDO=true
ENV ALLOW_SUDO=$ALLOW_SUDO

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    git \
    && if [ "$ALLOW_SUDO" = "true" ]; then apt-get install -y --no-install-recommends sudo; fi \
    && rm -rf /var/lib/apt/lists/*

RUN useradd -u 10001 -m appuser \
    && if [ "$ALLOW_SUDO" = "true" ]; then \
        printf '%s\n' 'Defaults env_keep += "DEBIAN_FRONTEND"' 'appuser ALL=(root) NOPASSWD: ALL' \
            > /etc/sudoers.d/appuser \
        && chmod 0440 /etc/sudoers.d/appuser \
        && visudo -cf /etc/sudoers.d/appuser \
        && printf '%s\n' 'Dpkg::Options { "--force-confdef"; "--force-confold"; };' \
            > /etc/apt/apt.conf.d/90-noninteractive; \
    fi \
    && python -m venv /opt/venv \
    && chown -R 10001:10001 /opt/venv

WORKDIR /app

COPY requirements.txt .
# The venv belongs to appuser so /restart can reinstall changed requirements at runtime.
# The stamp records which requirements.txt is installed; scripts/self_update.py compares it.
RUN pip install --no-cache-dir -r requirements.txt
# pipefail: a failed sha256sum must fail the build, not leave an empty stamp behind cut.
SHELL ["/bin/bash", "-o", "pipefail", "-c"]
RUN sha256sum requirements.txt | cut -d' ' -f1 > /opt/venv/.anibot-requirements.sha256 \
    && chown -R 10001:10001 /opt/venv

COPY . .

EXPOSE 5000

# Strip CR in case a Windows checkout predates .gitattributes; sh cannot run CRLF scripts.
RUN sed -i 's/\r$//' /app/*.sh && chown -R 10001:10001 /app
USER 10001

# Each start (docker restart, crash restart) pulls new code first; see README "Updating".
CMD ["sh", "/app/docker-entrypoint.sh"]
