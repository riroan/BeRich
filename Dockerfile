FROM python:3.13-slim

# Set timezone to KST
ENV TZ=Asia/Seoul
RUN ln -snf /usr/share/zoneinfo/$TZ /etc/localtime && echo $TZ > /etc/timezone

WORKDIR /app

# Install dependencies: exactly the versions in requirements.lock, each
# checked against its hash. `pip install .` used to pick the newest release of
# every package at build time — versions nobody had tested, and a hijacked
# release of any of them would have shipped into the process that holds the
# broker keys. Refresh the file with:
#   uv lock --upgrade && uv export --frozen --no-dev --no-emit-project \
#     --format requirements-txt -o requirements.lock
COPY requirements.lock .
RUN pip install --no-cache-dir pip --upgrade && \
    pip install --no-cache-dir --require-hashes -r requirements.lock

# Copy source code
COPY . .

# Install package (its dependencies are already in place)
RUN pip install --no-cache-dir --no-deps -e .

# Run as non-root user. Numeric ids: Kubernetes can only check
# "runAsNonRoot" against a number, not a name.
RUN groupadd -r -g 10001 berich && useradd -r -u 10001 -g berich -d /app berich && \
    chown -R berich:berich /app
USER 10001:10001

# Expose dashboard port
EXPOSE 9095

CMD ["python", "scripts/run_bot.py", "--web", "--web-port", "9095"]
