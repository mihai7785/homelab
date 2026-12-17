# Pinned public upstream image: nousresearch/hermes-agent:v1.0.6 (there is no
# "1.0.6" tag without the v). Checked 2026-12-17 against Docker Hub:
#   index (manifest list) sha256:31757ca295c4f050a47c2712bf9f2dcb5bc5d0ce3478c9709aa730d81388638b
#   linux/amd64 manifest  sha256:0da3703087b4e8d8382b02259be16d0741dcadd8427fb0cfa7c85370a9fb0a80
# Its install stamp is displayVersion 1.0.6, commit bfc3c81caa2837c53baa6930c3c9a458b1c0acc0.
# Only the amd64 manifest is pinned: build-local.sh builds linux/amd64 for k3s-server-01.
# Update only through a reviewed PR after verifying the upstream digest.
FROM nousresearch/hermes-agent:v1.0.6@sha256:0da3703087b4e8d8382b02259be16d0741dcadd8427fb0cfa7c85370a9fb0a80

USER root
# Fail the build if the digest ever resolves to a different release.
RUN python3 -c 'import json,sys; s=json.load(open("/opt/hermes/install-stamp.json")); sys.exit(0 if (s.get("displayVersion"), s.get("commit")) == ("1.0.6", "bfc3c81caa2837c53baa6930c3c9a458b1c0acc0") else "unexpected upstream release: %r" % s.get("displayVersion"))'

# The upstream /usr/bin/tini is an s6 shim that execs /init. Install and use a
# REAL tini binary, plus Romanian-capable fonts. Chromium and ffmpeg are already
# staged by this upstream image (pm-pinned Chromium, path baked into
# /etc/hermes/chromium-executable-path, which Hermes v1 reads itself); do not
# download another unpinned browser revision.
RUN apt-get -o Acquire::Retries=3 update && \
    DEBIAN_FRONTEND=noninteractive apt-get -o Acquire::Retries=3 install -y --no-install-recommends \
      tini fontconfig fonts-dejavu-core fonts-noto-core && \
    cp /usr/bin/tini /usr/local/bin/marketing-tini && \
    rm -rf /var/lib/apt/lists/* && \
    /usr/local/bin/marketing-tini --version && ffmpeg -version >/dev/null && \
    browser_bin="$(cat /etc/hermes/chromium-executable-path)" && \
    test -x "$browser_bin" && "$browser_bin" --version && \
    ln -s "$browser_bin" /usr/local/bin/marketing-chromium && \
    fc-match 'DejaVu Sans:lang=ro' >/dev/null

# v1.0.6 ships no Playwright extra (its browser_exec drives Chromium over CDP).
# Keep the exact Playwright Python library for local template-rendering
# scripts only; it reuses the upstream Chromium via /usr/local/bin/marketing-chromium
# (no `playwright install`, no second browser).
RUN uv_bin="$(python3 -c 'from pm import uv_launcher; print(uv_launcher("uv"))')" && \
    test -x "$uv_bin" && \
    "$uv_bin" pip install --python /opt/hermes/.venv/bin/python 'playwright==1.64.0' && \
    /opt/hermes/.venv/bin/python -c 'import playwright; from playwright.sync_api import sync_playwright'

COPY --chmod=0755 entrypoint.sh /usr/local/bin/marketing-entrypoint
COPY --chmod=0755 init.sh /usr/local/bin/marketing-init
# AGENT_BROWSER_EXECUTABLE_PATH is no longer read by Hermes v1 (agent-browser
# left; config step 51->52 only migrates it), so it is not exported any more.
# /opt/data/.runtime replaces the upstream /tmp/hermes-runtime, which the /tmp
# emptyDir would hide.
ENV HOME=/opt/data HERMES_HOME=/opt/data XDG_RUNTIME_DIR=/opt/data/.runtime
USER 10000:10000
ENTRYPOINT ["/usr/local/bin/marketing-tini", "-g", "--", "/usr/local/bin/marketing-entrypoint"]
