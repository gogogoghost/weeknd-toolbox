# Protected settings

Objective: a root settings broker on the phone that lets the unprivileged
agent change an allowlist of settings within agreed limits (screen timeouts
30 s to 2 h, kept consistent; 12/24 h clock format), with flipd and
`flip phone settings` using the same path; and the agreed policy written
into the README.
Branch: feature/protected-settings   Started: 2026-11-25

## Policy (agreed with the user)

- Root-only (flipd): trusted computers, nftables, users/groups, apt, systemd
  units, journald, logind, kernel/boot, modem, NetworkManager global
  settings, the flip-link udev rule, mobile data on/off and APN.
- Agent-permissible, no confirmation by default: screen-off and sleep
  timeouts, clock format; later volume/audio output, time zone, looks.
- Timeouts: 30 s to 7200 s for everyone, root included (no more 0 = never).
  Sleep set below screen-off pulls screen-off down to it; screen-off set
  above sleep pushes sleep up to it.
- Confirmation: Call = yes, Hang up or timeout = no. Per-setting flag, none
  set today. Wi-Fi join/forget will need it (stays root-only until the
  confirmation flow exists).
- SMS: the agent never sends; reads only on request, as untrusted content.
- Broker: root, JSON over a Unix socket, schema-checked, no LLM concepts.
  The agent's tools (maybe an MCP server, as `phone`) sit on top of it.

## Design

- `sd/overlay/usr/lib/flip/settingsd`: one Python file holding the schema
  and the server. Socket-activated (`flip-settings.socket`,
  `/run/flip/settings.sock`, mode 0660, group `flip-settings`), exits when
  idle, so it costs no RAM between requests.
- Protocol: one JSON object per line each way. Ops `list`, `get KEY`,
  `set KEY VALUE`. Replies `{"ok": true, ...}` or `{"ok": false, "error":
  "..."}`. `set` replies with every value it changed (the coupled one too).
- Caller from `SO_PEERCRED`: uid 0 = admin (flipd), else agent. Each key
  has `confirm` (agent needs confirmation; refused until prompts exist) and
  may later have `root_only`.
- Writes edit the value line in place in `/etc/flip/*.conf` (comments kept),
  atomically, then try-restart the unit that reads it.
- Keys: `screen.idle_off`, `screen.idle_sleep` (`/etc/flip/screen.conf`,
  restarts flip-screen), `clock.format` = `12h`|`24h`
  (`/etc/flip/clock.conf`, nothing reads it yet).
- `screen` itself clamps a hand-edited file to the same rules.
- flipd gets a `settings` op that forwards to the socket; no protocol
  version bump (an old flipd answers "unknown operation").

## Chunks
| id | result | wave | depends on | areas | model | needs phone | status |
|---|---|---|---|---|---|---|---|
| a-broker | settingsd + schema + socket/service units + setup.sh group + clock.conf + tests | 1 | - | phone-overlay, sd-image | opus | yes | merged |
| b-screen-limits | screen clamps timeouts to 30-7200 and couples them; screen.conf comments; tests | 1 | - | phone-overlay | sonnet | yes | merged |
| c-flipd-cli | flipd `settings` op forwarding to the broker; `flip phone settings [get/set]`; tests with a fake broker | 2 | a | phone-link, cli | opus | yes | merged |

Orchestrator between waves: README (Access policy, screen settings,
`flip phone settings`), ROADMAP, rules.

## Log
- 2026-11-25 branch created; plan drafted
- 2026-11-25 wave 1 merged (a, b). Broker's file reading aligned with screen (idle_off lowered to idle_sleep, floats). Rules + architecture table updated. README waits for wave 2.
- 2026-11-25 wave 2 merged (c). Client helpers live in phone.py (rule coverage). README, rules, diagram, roadmap updated. Phone check pending.

## Hardware checks
- 2026-11-25, deployed live (settingsd, units, group, clock.conf, screen, screen.conf, flipd server.py):
  socket srw-rw---- root:flip-settings; list as root; set as phone couples
  (sleep 300 -> off 300); 5 refused; user outside the group denied; try-restart
  of flip-screen works from the hardened unit; broker exits after 30 s idle;
  flipd restarted and came back; `flip phone settings` list/get/set incl.
  coupling both ways and local refusal; defaults restored (600/900).

## Deferred
- Confirmation prompts (Call/Hang up), tied to "Who owns the screen and keypad"
- More agent keys: volume/audio output, time zone, looks; later brightness,
  do-not-disturb, alarms
- Wi-Fi join/forget through the broker, with confirmation
