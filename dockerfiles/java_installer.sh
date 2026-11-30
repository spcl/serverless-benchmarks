#!/bin/bash

set -euo pipefail

cd /mnt/function

# Find pom.xml recursively
POM_PATH=$(find . -maxdepth 3 -name "pom.xml" | head -n1)

if [[ -n "${POM_PATH}" ]]; then
  echo "Found pom.xml at ${POM_PATH}"
  POM_DIR=$(dirname "${POM_PATH}")
  cd "${POM_DIR}"

  # Note: -q flag causes issues in Docker, removed for reliable builds
  mvn -DskipTests clean package

  # Prefer the shaded/fat JAR (exclude "original" JARs created by maven-shade-plugin)
  # The shaded JAR contains all dependencies and is the one we want to use
  JAR_PATH=target/function.jar
  cp "${JAR_PATH}" /mnt/function/function.jar

  if [[ "${LANGUAGE_VARIANT:-default}" == "native-image" ]]; then
    if [[ ! -x /opt/graalvm/bin/native-image ]]; then
      echo "The native-image variant needs GraalVM, which only the Java 25 build image has" >&2
      exit 1
    fi
    # Native Image cannot cross-compile
    if [[ "${TARGET_ARCHITECTURE:-x64}" != "$(uname -m | sed 's/x86_64/x64/; s/aarch64/arm64/')" ]]; then
      echo "Native Image cannot build for ${TARGET_ARCHITECTURE} on $(uname -m)" >&2
      exit 1
    fi
    /opt/graalvm/bin/native-image --no-fallback -cp "${JAR_PATH}" \
      com.amazonaws.services.lambda.runtime.api.client.AWSLambda -o /mnt/function/function
    # The runtime client takes the handler as an argument, while Lambda sets it in _HANDLER
    printf '#!/bin/sh\nexec "${LAMBDA_TASK_ROOT}/function" "${_HANDLER}"\n' > /mnt/function/bootstrap
    chmod +x /mnt/function/bootstrap
  fi

  cd /mnt/function
else
  echo "No pom.xml found!"
fi

if [[ -f "${SCRIPT_FILE:-}" ]]; then
  /bin/bash "${SCRIPT_FILE}" .
fi
