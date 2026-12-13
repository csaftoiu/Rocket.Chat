FROM docker.io/rocketchat/rocket.chat:8.9.2@sha256:1e24d9be467c2412f8328b058079586d777902a7cbe00e34b1702389b60706ce
USER root
RUN apk add --no-cache nginx python3 py3-pip \
    && python3 -m venv /opt/osai/python \
    && /opt/osai/python/bin/pip install --no-cache-dir pymongo==4.16.0 dnspython==2.9.2 boto3==1.43.38 \
    && mkdir /run/osai-edge && chown rocketchat /run/osai-edge
RUN wget -q -O /usr/local/bin/cloudflared https://github.com/cloudflare/cloudflared/releases/download/2026.12.0/cloudflared-linux-amd64 \
    && echo '55a73f40dfac9bee4a3bde83d8e8ff9364ba35816c4921adca949dc4fb9ba3ef  /usr/local/bin/cloudflared' | sha256sum -c - \
    && chmod 0755 /usr/local/bin/cloudflared
COPY deploy/env/common.env deploy/env/sso.env deploy/env/osaid.env /opt/osai/settings/
COPY public-reader/reader.py public-reader/reader.css public-reader/return.js /opt/osai/reader/
COPY sso/oauth_adapter.py /opt/osai/adapter.py
COPY wsproxy/package.json wsproxy/package-lock.json wsproxy/proxy.cjs /opt/osai/wsproxy/
RUN cd /opt/osai/wsproxy && npm ci --omit=dev --ignore-scripts --no-audit --no-fund
COPY sso/custom-script-logged-in.js sso/custom-script-logged-out.js sso/custom-script-on-logout.js /opt/osai/scripts/
COPY theme/assets/ theme/osai.css sso/session.js /opt/osai/theme/
COPY cloudflare/start.py cloudflare/nginx.conf /opt/osai/
USER rocketchat
EXPOSE 8080
ENTRYPOINT ["/opt/osai/python/bin/python", "-u", "/opt/osai/start.py"]
