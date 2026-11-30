#!/bin/bash
# Builds a .NET benchmark into publish/.
set -euo pipefail

cd /mnt/function

case "${TARGET_ARCHITECTURE:-x64}" in
  x64) RID=linux-x64 ;;
  arm64) RID=linux-arm64 ;;
  *)
    echo "Unsupported target architecture ${TARGET_ARCHITECTURE}" >&2
    exit 1
    ;;
esac

# Native AOT cannot cross-compile
if grep -q "<PublishAot>true</PublishAot>" function.csproj \
  && [[ "${RID}" != "linux-$(uname -m | sed 's/x86_64/x64/; s/aarch64/arm64/')" ]]; then
  echo "Native AOT cannot build for ${RID} on $(uname -m)" >&2
  exit 1
fi

# MSBuild would read SeBS's PLATFORM variable as the build platform.
unset PLATFORM

dotnet --version
# Framework-dependent and without ReadyToRun by default, like Java's default build. No
# --self-contained flag, since it would override Native AOT's self-contained build.
dotnet publish function.csproj -c Release -r "${RID}" -o publish
echo ".NET package size $(du -sb publish | cut -f1) bytes"

if [[ -f "${SCRIPT_FILE:-}" ]]; then
  /bin/bash "${SCRIPT_FILE}" .
fi
