# Roadmap

Where the phone is headed, and what has been put off along the way. Nothing
here is scheduled: it's a list to choose from when deciding what to do next.
Items move out when they're picked up (into a feature branch) or dropped.

## Vision

A flip phone run mostly by an agent you talk to. Speech in, speech out, the
keypad for the rest. The phone stays small and frugal, and heavy work goes
to a home server you control.

- **The phone** (Debian on the SD card) handles calls, SMS, mobile data and
  Wi-Fi, audio, and a lightweight agent front end. It runs unprivileged, with
  no admin access.
- **The home storage server** holds documents, images and history, and runs
  analytics and the heavier AI/ML (speech recognition, larger models).
  `flip` becomes its client too.
- **Admin** happens only over the USB cable from trusted computers. There is
  no SSH and nothing listens on the network.
- **Independence:** every input is pinned and verified, and nothing depends
  on a server or branch we don't control.

## Next candidates

Things that are ready to pick up or close to it.

- **Unplugged sleep checks.** Confirm the 15-minute idle sleep happens on
  battery, and that Wi-Fi, the USB link, the modem and the panel come back
  after waking. Needs a battery run (`battery-measure` skill).
- **Confirmation prompts.** Call = yes, Hang up or no answer = no, for
  settings and tools flagged `confirm` in the settings broker. Wi-Fi join and
  forget wait on this. Depends on who owns the screen and keypad (below).
- **More agent settings.** Volume and audio output, time zone, looks in the
  broker's schema; later brightness, do-not-disturb, alarms.
- **Who owns the screen and keypad.** Today the `phone` user is in the
  `input` and `video` groups, so the agent could read every key press
  (passwords, typed messages) and draw over a confirmation prompt. Likely a
  separate user with only what it needs owns the display and keys, and the
  agent gets neither directly. Decide alongside the agent harness.
- **Phone agent harness.** The agent's own tool-based harness: tools, not
  code or a shell, running as user `phone`. Separate from the development
  harness in `.claude/`. It talks to the model through the model broker
  (`modeld`), and builds and prunes its own context.
- **Adding a trusted computer, step by step.** The phone is plugged into one
  computer at a time, so the `flip phone key` / `trust add` / `pin` sequence
  needs a clear walkthrough (which computer, which order, how the public key
  gets from one to the other).
- **`flip doctor` sees the running phone.** It only looks for fastboot and
  the toolbox, so with Debian up and the link working it still says "phone:
  not detected". It should also try the USB link (`flip phone info`).
- **Chunk cleanup without prompts.** Removing a merged chunk's worktree and
  its branches (`chunk/<feature>/<id>`, and the `worktree-agent-*` branch the
  Agent tool leaves) is routine in `feature-workflow`, but the guard asks
  every time. Let that cleanup through, while every other branch or worktree
  removal still asks (the `harness` area: guard pattern + tests).
- **Queue link sessions.** Only one `flip phone` session works at a time.
  Parallel chunk agents reading the phone can collide, and the guard then asks
  the user. `flip` could take a lock so a second session waits its turn
  instead of failing (the `phone-link` area).

## Waiting on something

- **Mobile data, SMS, calls, call audio:** waiting for a SIM in the phone.
  The modem already gets as far as ModemManager's `sim-missing`.
- **The home storage server:** waiting on the agent and the protected
  settings design.

## Put off

- **CPU frequency scaling:** only if battery logs show idle drain is worth it.
- **Number keys as wake sources:** only the power key and the lid wake the
  phone today.
- **Powering off while plugged in:** this has crashed the phone into
  crash-dump mode. Find the cause; until then, the shutdown screen asks to
  unplug.
- **Shutdown animation length:** decide how long it should run.
- **Handshake animation:** black silhouette hands on traffic-cone orange,
  trying mismatched gestures (handshake, heart, high five, fist bump) until
  they land a dap. Drawn in code. A candidate for the link handshake or the
  startup screen.
- **Progress on the phone while flashing:** lk2nd's fastboot has no screen
  output, so progress may only be possible on the computer.
