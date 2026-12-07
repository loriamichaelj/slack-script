# One image source for every cloud. Pick the host with --target and the cloud's libraries with
# EXTRAS (gcp, aws, azure, or all):
#
#   docker build --target cli    --build-arg EXTRAS=gcp   .   Cloud Run jobs
#   docker build --target cli    --build-arg EXTRAS=azure .   Azure Container Apps jobs
#   docker build --target lambda --build-arg EXTRAS=aws   .   AWS Lambda
#
# Config and secrets are chosen by the environment at run time (see src/anomaly_alerts/runtime.py).

# ---- Cloud Run and Azure Container Apps: run the command line tool.
# The base images are pinned by digest, so a build is the same every time and the only way a new
# base gets in is a reviewed Dependabot PR that the image scan has passed. The tag is kept so
# the pin is readable. The OS update below still applies fixes released since the pin.
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS cli

ARG EXTRAS=all

# Apply the OS security fixes released since the base image was built, so the image does not
# carry known vulnerabilities that a fix already exists for.
RUN apt-get update && apt-get upgrade -y --no-install-recommends && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir ".[${EXTRAS}]"
COPY config/actions.yaml ./config/actions.yaml

# Run as an unprivileged user. Config and secrets come from the host, state from a bucket or blob.
RUN useradd --uid 10001 --no-create-home app
USER app

ENTRYPOINT ["anomaly-alerts"]

# ---- AWS Lambda: the same code behind Lambda's runtime, with the handler as the command.
FROM public.ecr.aws/lambda/python:3.12@sha256:ad2f55fe2cf91a997bc986410cab85a41b7c7bae65ba881e69173a76d022133e AS lambda

ARG EXTRAS=aws

# Same as above, for Amazon Linux. Its package repositories are pinned to the release the base
# image was built from, so the release is set to latest for this one update to see the fixes.
RUN mkdir -p /etc/dnf/vars && echo latest > /etc/dnf/vars/releasever \
    && microdnf -y update && microdnf clean all \
    && rm -f /etc/dnf/vars/releasever

COPY pyproject.toml README.md ${LAMBDA_TASK_ROOT}/
COPY src ${LAMBDA_TASK_ROOT}/src
RUN pip install --no-cache-dir "${LAMBDA_TASK_ROOT}[${EXTRAS}]" && rm -rf "${LAMBDA_TASK_ROOT}/src" "${LAMBDA_TASK_ROOT}/pyproject.toml" "${LAMBDA_TASK_ROOT}/README.md"
COPY config/actions.yaml ${LAMBDA_TASK_ROOT}/config/actions.yaml

CMD ["anomaly_alerts.handler.lambda_handler"]

# The cli stage is last, so a plain `docker build .` still gives the Cloud Run image.
FROM cli
