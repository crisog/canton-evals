#!/usr/bin/env bash
# Builds a clean, reusable boat.dev snapshot ("canton-eval-base") on a 4-vCPU / 8 GB
# x86_64 Linux VM with OpenJDK 21, dpm (SDK 3.7.4 + 3.8.0), Canton 3.7.4, Splice
# LocalNet 0.10.3 compose files, pre-pulled Docker images, and upstream CF-Daml-Skill.
#
# Usage: ./boat-stage-snapshot.sh [snapshot-name]
set -euo pipefail

readonly SNAPSHOT_NAME="${1:-canton-eval-base}"
readonly CANTON_VERSION="3.7.4"
readonly CANTON_URL="https://github.com/digital-asset/canton/releases/download/v${CANTON_VERSION}/canton-open-source-${CANTON_VERSION}.tar.gz"
readonly SPLICE_VERSION="0.10.3"
readonly SPLICE_COMMIT="76100713f7604eb26dc3538136faca4a072b9a9e"
readonly SPLICE_URL="https://github.com/canton-network/splice/archive/${SPLICE_COMMIT}.tar.gz"
readonly CF_SKILL_REPO="https://github.com/canton-network-devs/CF-Daml-Skill.git"
readonly CF_SKILL_SHA="1fadb0a10e75fb9bdb8590d07f636079287a4863"

echo "==> Creating clean 4-vCPU / 8 GB staging sandbox (--no-env)"
SB_ID=$(boat new --no-env --type default --ttl 3600 --json | jq -r '.id // empty' | tail -1)
[[ -n "$SB_ID" && "$SB_ID" != "null" ]] || { echo "failed to create sandbox" >&2; exit 1; }
echo "Staging sandbox: $SB_ID"

cleanup() {
  echo "==> Deleting staging sandbox $SB_ID"
  boat delete --yes "$SB_ID" >/dev/null 2>&1 || true
}
trap cleanup EXIT

echo "==> Running provisioning inside $SB_ID"
boat exec --timeout 1800 --stream "$SB_ID" -- bash -euxo pipefail -c "
  sudo apt-get update -qq
  sudo apt-get install -y -qq openjdk-21-jdk-headless jq curl tar git zstd >/dev/null

  export JAVA_HOME=/usr/lib/jvm/java-21-openjdk-amd64
  export EVAL_TOOLCHAIN=/home/user/canton-eval-toolchain
  export DPM_HOME=\$EVAL_TOOLCHAIN/dpm
  mkdir -p \$EVAL_TOOLCHAIN

  # Make JDK 21 and dpm default for interactive/non-interactive shells in the snapshot
  sudo update-alternatives --set java /usr/lib/jvm/java-21-openjdk-amd64/bin/java || true
  java -version

  # Install dpm + SDK 3.7.4 (plus latest default)
  curl -fsSL https://get.digitalasset.com/install/install.sh | DPM_HOME=\$DPM_HOME sh
  export PATH=\$JAVA_HOME/bin:\$DPM_HOME/bin:\$PATH
  dpm install 3.7.4
  dpm --version
  dpm version

  # Clone upstream CF-Daml-Skill at pinned commit
  git clone --quiet '$CF_SKILL_REPO' \$EVAL_TOOLCHAIN/cf-daml-skill-baseline
  git -C \$EVAL_TOOLCHAIN/cf-daml-skill-baseline checkout --quiet '$CF_SKILL_SHA'

  # Download Canton 3.7.4 and Splice 0.10.3
  curl -fsSL '$CANTON_URL' -o \$EVAL_TOOLCHAIN/canton.tar.gz
  tar -xzf \$EVAL_TOOLCHAIN/canton.tar.gz -C \$EVAL_TOOLCHAIN
  rm -f \$EVAL_TOOLCHAIN/canton.tar.gz

  curl -fsSL '$SPLICE_URL' -o \$EVAL_TOOLCHAIN/splice.tar.gz
  tar -xzf \$EVAL_TOOLCHAIN/splice.tar.gz -C \$EVAL_TOOLCHAIN
  rm -f \$EVAL_TOOLCHAIN/splice.tar.gz

  # Pull Docker images (eclipse-temurin:21-jdk + LocalNet 0.10.3)
  docker pull --quiet eclipse-temurin:21-jdk
  LOCALNET_DIR=\$EVAL_TOOLCHAIN/splice-$SPLICE_COMMIT/cluster/compose/localnet
  IMAGE_TAG=$SPLICE_VERSION SV_PROFILE=on APP_PROVIDER_PROFILE=on APP_USER_PROFILE=on \
    docker compose \
      --env-file \$LOCALNET_DIR/compose.env \
      --env-file \$LOCALNET_DIR/env/common.env \
      --file \$LOCALNET_DIR/compose.yaml \
      --profile sv --profile app-provider --profile app-user \
      pull --quiet

  # Save an image archive under /home/user in case Boat snapshots exclude /var/lib/docker
  docker images --format '{{.Repository}}:{{.Tag}}' | grep -v '<none>' | sort -u > \$EVAL_TOOLCHAIN/images.list
  xargs -a \$EVAL_TOOLCHAIN/images.list docker save -o \$EVAL_TOOLCHAIN/docker-images.tar
  ls -lh \$EVAL_TOOLCHAIN/docker-images.tar
"

echo "==> Saving snapshot '$SNAPSHOT_NAME' from running $SB_ID"
boat snapshot "$SB_ID" "$SNAPSHOT_NAME"

echo "==> Verifying snapshot '$SNAPSHOT_NAME' boots cleanly"
TEST_ID=$(boat new --from "$SNAPSHOT_NAME" --no-env --type default --ttl 600 --json | jq -r '.id // empty' | tail -1)
boat exec --timeout 120 "$TEST_ID" -- bash -c '
  ls -lh /home/user/canton-eval-toolchain/docker-images.tar
  docker images --format "{{.Repository}}:{{.Tag}}" | head -20
  echo "DOCKER_IMAGE_COUNT=$(docker images -q | wc -l)"
  /home/user/canton-eval-toolchain/dpm/bin/dpm version
'
boat delete --yes "$TEST_ID" >/dev/null 2>&1 || true
echo "BOAT_SNAPSHOT_READY=$SNAPSHOT_NAME"
