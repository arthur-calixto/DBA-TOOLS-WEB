# Build from the SAME immutable application digest deployed to HML.
ARG APP_IMAGE
FROM ${APP_IMAGE}
USER root
RUN apt-get update && apt-get install -y --no-install-recommends openssh-server \
    && rm -rf /var/lib/apt/lists/* /etc/ssh/ssh_host_* \
    && passwd -d root
COPY infrastructure/launcher/sshd_config /etc/ssh/sshd_config
COPY infrastructure/launcher/launcher-broker /usr/local/bin/launcher-broker
COPY infrastructure/launcher/entrypoint.py /usr/local/bin/launcher-entrypoint
RUN chmod 755 /usr/local/bin/launcher-broker /usr/local/bin/launcher-entrypoint
ENTRYPOINT ["/usr/local/bin/launcher-entrypoint"]
