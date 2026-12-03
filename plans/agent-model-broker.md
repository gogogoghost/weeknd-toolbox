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
  tokens) logged to the journal. At most ~8 connections at once.

## Chunks
| id | result | wave | depends on | areas | model | needs phone | status |
|---|---|---|---|---|---|---|---|
| a-modeld | broker, units, model.conf, setup.sh, test client, tests vs fake server | 1 | - | phone-overlay, sd-image | opus | yes | merged |
| b-key-install | `flip phone model-key set/status/clear` via a flipd op writing the credstore file | 1 | - | cli, phone-link | opus | yes | merged |

## Log
- 2026-12-03 wave 1 merged (b, then a; a's first agent stalled and was finished by a second). Docs, diagram, rules updated.

## Hardware checks
- Broker deployed live. First start failed: DynamicUser took the name flip-model, clashing with the group; fixed with User=flip-modeld. Now: socket root:flip-model 0660, phone in flip-model, model-ask as phone gets the no-key message, 13 MB, systemd-analyze exposure 2.8.
- New flipd deployed live; `flip phone model-key status` -> no key installed.
- User installed the key (`model-key status`: 50 characters). Live calls as `phone` with flash and full both work (model IDs confirmed), 0.7-1.4 s.
- Usage first came back empty: Together streams token counts only with stream_options.include_usage. Fixed; journal now shows prompt/cached/completion.

## Deferred
- `flip doctor` only detects fastboot and the toolbox, so it says "phone: not detected" while Debian is running and the link works. It should also try the link.
- Daily budget is checked before a call and charged after, so concurrent calls can overshoot slightly.
- Which reasoning fields Together accepts for GLM is assumed; check in the model test.
