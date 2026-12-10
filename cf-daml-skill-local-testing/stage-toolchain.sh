#!/usr/bin/env bash
# Stages a clean, self-contained Canton/Daml eval toolchain under EVAL_ROOT
# (default /tmp/canton-eval/toolchain) without touching the host's ~/.dpm or JDK.
#
# Usage: ./stage-toolchain.sh
set -euo pipefail

readonly EVAL_TOOLCHAIN="${EVAL_TOOLCHAIN:-/tmp/canton-eval/toolchain}"
readonly JDK_URL="https://api.adoptium.net/v3/binary/latest/21/ga/mac/aarch64/jdk/hotspot/normal/eclipse"
readonly CANTON_VERSION="3.7.4"
readonly CANTON_URL="https://github.com/digital-asset/canton/releases/download/v${CANTON_VERSION}/canton-open-source-${CANTON_VERSION}.tar.gz"
readonly SPLICE_VERSION="0.10.3"
readonly SPLICE_COMMIT="76100713f7604eb26dc3538136faca4a072b9a9e"
readonly SPLICE_URL="https://github.com/canton-network/splice/archive/${SPLICE_COMMIT}.tar.gz"
readonly CF_SKILL_REPO="https://github.com/canton-network-devs/CF-Daml-Skill.git"
readonly CF_SKILL_SHA="1fadb0a10e75fb9bdb8590d07f636079287a4863"

mkdir -p "$EVAL_TOOLCHAIN"

echo "==> 1/5 Staging Temurin 21 JDK (macOS aarch64)"
if [[ ! -x "$EVAL_TOOLCHAIN/jdk21/Contents/Home/bin/java" ]]; then
  curl --fail --silent --show-error --location --output "$EVAL_TOOLCHAIN/jdk21.tar.gz" "$JDK_URL"
  rm -rf "$EVAL_TOOLCHAIN/jdk21" "$EVAL_TOOLCHAIN/jdk21-tmp"
  mkdir -p "$EVAL_TOOLCHAIN/jdk21-tmp"
  tar --extract --gzip --file "$EVAL_TOOLCHAIN/jdk21.tar.gz" --directory "$EVAL_TOOLCHAIN/jdk21-tmp"
  mv "$EVAL_TOOLCHAIN"/jdk21-tmp/jdk-* "$EVAL_TOOLCHAIN/jdk21"
  rmdir "$EVAL_TOOLCHAIN/jdk21-tmp"
  rm -f "$EVAL_TOOLCHAIN/jdk21.tar.gz"
fi
export JAVA_HOME="$EVAL_TOOLCHAIN/jdk21/Contents/Home"
export PATH="$JAVA_HOME/bin:$PATH"
java -version

echo "==> 2/5 Staging isolated DPM under $EVAL_TOOLCHAIN/dpm"
export DPM_HOME="$EVAL_TOOLCHAIN/dpm"
if [[ ! -x "$DPM_HOME/bin/dpm" ]]; then
  curl --fail --silent --show-error --location https://get.digitalasset.com/install/install.sh | DPM_HOME="$DPM_HOME" sh
fi
export PATH="$DPM_HOME/bin:$PATH"
dpm --version
dpm version

echo "==> 3/5 Staging upstream CF-Daml-Skill at $CF_SKILL_SHA"
if [[ ! -d "$EVAL_TOOLCHAIN/cf-daml-skill-baseline/.git" ]]; then
  rm -rf "$EVAL_TOOLCHAIN/cf-daml-skill-baseline"
  git clone --quiet "$CF_SKILL_REPO" "$EVAL_TOOLCHAIN/cf-daml-skill-baseline"
  git -C "$EVAL_TOOLCHAIN/cf-daml-skill-baseline" checkout --quiet "$CF_SKILL_SHA"
fi
git -C "$EVAL_TOOLCHAIN/cf-daml-skill-baseline" rev-parse HEAD

echo "==> 4/5 Staging Canton $CANTON_VERSION and Splice $SPLICE_VERSION"
if [[ ! -d "$EVAL_TOOLCHAIN/canton-open-source-$CANTON_VERSION" ]]; then
  curl --fail --silent --show-error --location --output "$EVAL_TOOLCHAIN/canton.tar.gz" "$CANTON_URL"
  tar --extract --gzip --file "$EVAL_TOOLCHAIN/canton.tar.gz" --directory "$EVAL_TOOLCHAIN"
  rm -f "$EVAL_TOOLCHAIN/canton.tar.gz"
fi

if [[ ! -d "$EVAL_TOOLCHAIN/splice-$SPLICE_COMMIT" ]]; then
  curl --fail --silent --show-error --location --output "$EVAL_TOOLCHAIN/splice.tar.gz" "$SPLICE_URL"
  tar --extract --gzip --file "$EVAL_TOOLCHAIN/splice.tar.gz" --directory "$EVAL_TOOLCHAIN"
  rm -f "$EVAL_TOOLCHAIN/splice.tar.gz"
fi

echo "==> 5/5 Pre-pulling Docker images (Temurin 21 + Splice LocalNet $SPLICE_VERSION)"
docker pull --quiet eclipse-temurin:21-jdk
LOCALNET_DIR="$EVAL_TOOLCHAIN/splice-$SPLICE_COMMIT/cluster/compose/localnet"
IMAGE_TAG="$SPLICE_VERSION" \
  SV_PROFILE=on APP_PROVIDER_PROFILE=on APP_USER_PROFILE=on \
  docker compose \
    --env-file "$LOCALNET_DIR/compose.env" \
    --env-file "$LOCALNET_DIR/env/common.env" \
    --file "$LOCALNET_DIR/compose.yaml" \
    --profile sv --profile app-provider --profile app-user \
    pull --quiet

echo "TOOLCHAIN_READY=$EVAL_TOOLCHAIN"
