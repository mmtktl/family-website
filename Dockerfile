FROM registry.access.redhat.com/ubi9/python-312:latest
# This maintained base tag is resolved by each build. Pin a reviewed digest
# before promoting beyond the demo; deploys use the resulting ImageStream digest.
USER 0
WORKDIR /opt/app-root/src
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/tmp
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt && mkdir -p /data && chgrp 0 /data && chmod 0770 /data
COPY app.py storage.py portfolio.py prices.py football.py library.py shopping.py ./
COPY templates/ ./templates/
COPY static/ ./static/
USER 1001
EXPOSE 8080
CMD ["gunicorn", "--bind", "0.0.0.0:8080", "--workers", "1", "--threads", "4", "--worker-tmp-dir", "/tmp", "--access-logfile", "-", "--forwarded-allow-ips", "", "app:create_app()"]
