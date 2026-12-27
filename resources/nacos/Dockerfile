# Nacos 3.3.1 standalone (embedded Derby) for the Agent Runtime stand.
# Console UI: :8080; Client/Admin API: :8848; persistent data: /home/nacos/data.
FROM nacos/nacos-server:v3.3.1

# The embedded seed skills/agent specs are not used by the stand and would bloat the data volume.
RUN rm -rf /home/nacos/data-seed

COPY entrypoint.sh /home/nacos/bin/entrypoint.sh

# Run as the unprivileged uid 1000 already present in the base image ("ubuntu").
# /home/nacos/work is Tomcat's multipart upload temp dir (Skill ZIP upload).
# The bundled skill-scanner venv points at /root/.local/share/uv/python, so let uid 1000
# traverse that interpreter path to keep the standard AI publish pipeline working non-root.
RUN mkdir -p /home/nacos/data /home/nacos/work \
    && chmod 0755 /home/nacos/bin/entrypoint.sh \
    && chown -R 1000:1000 /home/nacos/data /home/nacos/logs /home/nacos/work \
    && for dir in /root /root/.local /root/.local/share /root/.local/share/uv /root/.local/share/uv/python; do [ ! -d "$dir" ] || chmod o+x "$dir"; done \
    && chmod -R o+rX /root/.local/share/uv/python

USER 1000:1000

EXPOSE 8848 8080

ENTRYPOINT ["bash", "/home/nacos/bin/entrypoint.sh"]
