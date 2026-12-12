#!/usr/bin/env bash
# Retained core regression gate. Every runtime resource is isolated by its fixture.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
for tool in python3 node npm tmux jq openssl; do
  command -v "$tool" >/dev/null 2>&1 || {
    printf 'UNQUALIFIED: required test dependency missing: %s\n' "$tool" >&2
    exit 127
  }
done
export PYTHONDONTWRITEBYTECODE=1
python3 "$ROOT/scripts/test-com8-entrypoint.py"
python3 -B "$ROOT/scripts/test-stat-portability.py"
python3 "$ROOT/scripts/test-legacy-service-guard.py"
python3 "$ROOT/scripts/test-com8-interface.py"
python3 "$ROOT/scripts/test-model-connections.py"
python3 "$ROOT/scripts/test-com8-seat-unit.py"
python3 "$ROOT/scripts/test-com8-seat-cli.py"
python3 -B "$ROOT/scripts/test-com8-provider-path.py"
python3 -B "$ROOT/scripts/test-com8-claude-spawn.py"
python3 -B "$ROOT/scripts/test-com8-composer-drafts.py"
python3 -B "$ROOT/scripts/test-com8-seat-retire.py"
python3 -B "$ROOT/scripts/test-com8-relay-owner.py"
python3 -B "$ROOT/scripts/test-com8-legacy-restart.py"
python3 -B "$ROOT/scripts/test-com8-consult-routing.py"
python3 -B "$ROOT/scripts/test-com8-adoption.py"
python3 -B "$ROOT/scripts/test-com8-strict-ask.py"
python3 -B "$ROOT/scripts/test-com8-unit.py"
python3 "$ROOT/scripts/test-com8-control-token.py"
python3 -B "$ROOT/scripts/test-com8-ssh-addr.py"
python3 -B "$ROOT/scripts/test-com8-federate-signature.py"
python3 -B "$ROOT/scripts/test-com8-mailbox-names.py"
python3 -B "$ROOT/scripts/test-com8-text.py"
python3 "$ROOT/scripts/test-com8-lifecycle.py"
python3 "$ROOT/scripts/test-com8-pull.py"
python3 -B "$ROOT/scripts/test-com8-claim-session.py"
python3 -B "$ROOT/scripts/test-com8-send-from.py"
python3 "$ROOT/scripts/test-antigravity-plugin.py"
python3 "$ROOT/scripts/test-provider-qualification.py"
python3 -B "$ROOT/scripts/test-installed-replies.py"
python3 "$ROOT/scripts/test-client-restoration-harness.py"
python3 "$ROOT/scripts/test-bus-bind.py"
python3 -B "$ROOT/scripts/test-bus-argv.py"
python3 -B "$ROOT/scripts/test-python-isolation.py"
python3 -B "$ROOT/scripts/test-peer-idle-line.py"
python3 -B "$ROOT/scripts/test-status-probes.py"
python3 -B "$ROOT/scripts/test-com8-device-name.py"
python3 -B "$ROOT/scripts/test-com8-device-name-text.py"
python3 -B "$ROOT/scripts/test-com8-socket-dir.py"
python3 -B "$ROOT/scripts/test-com8-link-repoint.py"
python3 "$ROOT/scripts/test-account-boundaries.py"
bash "$ROOT/scripts/test-account-module.sh"
bash "$ROOT/scripts/test-native-fixtures.sh"
bash "$ROOT/scripts/test-com8-adopt.sh"
for suite in com8-seat-menu com8-core com8-seat com8-spawn com8-ask com8-link com8-seat-link com8-pair com8-connect; do
  bash "$ROOT/scripts/test-$suite.sh"
done
bash "$ROOT/scripts/test-com8-move.sh"
bash "$ROOT/scripts/test-ask.sh"
bash "$ROOT/scripts/test-codex-thread.sh"
bash "$ROOT/scripts/test-codex-queue.sh"
python3 -B "$ROOT/scripts/test-codex-local-path.py"
python3 -B "$ROOT/scripts/test-codex-worker-reply.py"
python3 -B "$ROOT/scripts/test-codex-run.py"
python3 -B "$ROOT/scripts/test-agy-run.py"
python3 -B "$ROOT/scripts/test-codex-seat-handoff.py"
python3 -B "$ROOT/scripts/test-bus-mailbox-adapter.py"
bash "$ROOT/scripts/test-bus.sh"
node "$ROOT/scripts/test-com8-mcp-interface.mjs"
node "$ROOT/scripts/test-com8-mcp-codex-thread.mjs"
python3 -B "$ROOT/scripts/test-mcp-run-disconnect.py"
node "$ROOT/scripts/test-com8-mcp-reply-token.mjs"
npm --prefix "$ROOT/packages/communicate" test
printf 'PASS: retained core, namespace, seat, bus and package regressions\n'
