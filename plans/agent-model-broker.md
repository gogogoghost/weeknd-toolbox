# Agent model broker

Objective: a model broker on the phone. The agent (user `phone`) sends the
exact message list it wants; the broker adds the Together AI key, forwards to
Together, and streams the reply back. The agent never sees the key and can
use only allowed models within limits. The key is installed by the user with
`flip phone model-key` over the USB link.
Branch: feature/agent-model-broker   Started: 2026-12-03

## Design (agreed)
- `modeld`, stdlib Python, socket-activated on `/run/flip/model.sock`
  (root:flip-model 0660, `phone` in flip-model), exits when idle.
  Runs with DynamicUser, no privileges; outbound HTTPS only.
- Key: `/etc/credstore/flip-together.key` (root:root 0600), handed to modeld
  by systemd `LoadCredential=`. Never in logs, output or the agent's reach.
- `/etc/flip/model.conf`: names `flash` / `full` -> pinned Together model IDs
  (GLM-5.3-Flash, GLM-5.3), output cap, daily token budget (2M/day).
- Agent's messages sent unchanged; replies streamed. Usage (tokens, cached
  tokens) logged to /var/log/flip. At most ~8 connections at once.

## Chunks
| id | result | wave | depends on | areas | model | needs phone | status |
|---|---|---|---|---|---|---|---|
| a-modeld | broker, units, model.conf, setup.sh, test client, tests vs fake server | 1 | - | phone-overlay, sd-image | opus | yes | todo |
| b-key-install | `flip phone model-key set/status/clear` via a flipd op writing the credstore file | 1 | - | cli, phone-link | opus | yes | todo |

## Log

## Hardware checks

## Deferred
