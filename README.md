# flip: custom Linux for the Nokia 2780 Flip

Based on [weeknd-toolbox](https://git.abscue.de/affe_null/weeknd-toolbox/) by
Affe Null.

`flip` builds and installs a small Linux "hacking toolbox" in the phone's
recovery partition, using [lk2nd](https://github.com/msm8916-mainline/lk2nd)
and a close-to-mainline kernel. The toolbox exposes the internal storage over
USB (for backups and modifications), and lk2nd can boot a full Linux system
from an SD card. It does not work on the Nokia 2760 Flip (no
`fastboot oem sudo`).

![flip system overview](docs/images/system-overview.svg)

How the pieces fit together, and what runs on the phone: [docs/architecture.md](docs/architecture.md).

## Setup

On Arch Linux:

```sh
sudo pacman -S --needed aarch64-linux-gnu-gcc arm-none-eabi-gcc \
    base-devel git bc flex bison perl dtc openssl android-tools uv
# for the SD card system:
sudo pacman -S --needed apt debian-archive-keyring mtools e2fsprogs \
    qemu-user-static qemu-user-static-binfmt
uv sync                # creates .venv with flip and its dependencies
uv run flip doctor     # checks tools, pins, key and phone connection
```

Run commands as `uv run flip ...`, or install it on your PATH with
`uv tool install --editable .`.

## Commands

| Command | What it does |
|---|---|
| `flip build` | Build the kernel, lk2nd, the toolbox and the signed images into `out/` |
| `flip flash` | Flash lk2nd + toolbox (wherever the layout keeps them) |
| `flip flash all` | Also install your signing key and vbmeta (first install) |
| `flip flash linux-first` | Power-on starts Linux, volume-up KaiOS (`kaios-first` undoes it) |
| `flip backup create /dev/sdX` | Full eMMC backup via the toolbox (read-only mode) |
| `flip backup list` / `verify` | List backups / re-check their SHA-256 hashes |
| `flip backup adopt-vbmeta` | Build from your own phone's stock vbmeta |
| `flip keys show` / `export DIR` | Key fingerprint and phone trust / private copy |
| `flip device status` / `info` / `log` | Phone mode / `getvar all` / lk2nd boot log |
| `flip sd build [--debug]` | Build the SD card image `out/sd/sd.img` (Debian 13) |
| `flip sd write /dev/mmcblk0` | Erase a card, write the image, read it back to verify |
| `flip sd update /dev/mmcblk0` | New kernel and modules on a card, keeping its data |
| `flip phone shell` / `run CMD` | Root shell / command on the phone over USB |
| `flip phone push` / `pull` | Copy files to / from the phone (checksum verified) |
| `flip phone settings list` / `get KEY` / `set KEY VALUE` | Settings the agent may also change (screen timeouts, clock format) |
| `flip phone model-key set` / `status` / `clear` | The Together AI key the agent's model broker uses (typed without echo, or piped in) |
| `flip phone trust list` / `add` / `remove` | Which computers the phone accepts |
| `flip phone setup-host` | One-time udev rule so you can open the phone's port |
| `flip clean [--all]` | Delete build outputs (never backups or keys) |

## First install

1. `flip build`
2. Power off the phone, hold volume-down and plug in USB (stock fastboot).
3. `flip flash all`. This runs `fastboot oem sudo`, installs your signing key
   (`avb_custom_key`), a re-signed vbmeta, and lk2nd + the toolbox in
   recovery. The stock recovery is overwritten permanently.
4. Boot the toolbox (below), choose USB storage -> 5 (Whole eMMC), and run
   `flip backup create /dev/sdX` (see `lsblk`). Keep the backup private and
   keep a second copy elsewhere: `modemst1/2`, `fsg` and `persist` hold the
   IMEI and radio calibration and can't be recreated.
5. `flip backup adopt-vbmeta` so future builds use your own stock vbmeta.
6. Optional, to start Linux by default: `flip build` again (it now makes the
   KaiOS image for recovery from your backup), then `flip flash linux-first`
   from stock fastboot. `flip flash kaios-first` undoes it.

`flip flash` alone (target `toolbox`) updates lk2nd + the toolbox wherever
the current layout keeps them; flip remembers the last layout it flashed in
`~/.config/flip/flashed-layout`.

`flip flash` refuses to run unless the phone is in **stock** fastboot. In
lk2nd's fastboot, lk2nd's own partition means only the part after lk2nd, so
flashing there would put the image in the wrong place.

## Booting

The phone's own bootloader can't be changed: it starts the **boot** partition
normally, and the **recovery** partition when volume-up is held at power-on.
flip puts lk2nd (+ the toolbox) in one and KaiOS in the other:

| | power on | hold volume-up at power-on |
|---|---|---|
| `linux-first` | lk2nd | KaiOS |
| `kaios-first` (first install) | KaiOS | lk2nd |

Holding volume-up: release it when the "custom operating system" warning
appears.

- **lk2nd** looks for an ext2 file system with `extlinux/extlinux.conf` on
  any partition of 16 MiB or more, including an SD card, and boots it if
  found, otherwise the toolbox. lk2nd only reads MBR partition tables, not GPT
  (`flip sd build` uses MBR). If a card doesn't boot, `fastboot oem boot-scan`
  in lk2nd's fastboot (volume-down as lk2nd starts) reports what it found on
  each partition.
- **Toolbox (rescue):** press volume-up as lk2nd starts (just after the
  warning disappears) to skip that search. In `kaios-first` that means: hold
  volume-up at power-on, release at the warning, press it again.
- **From the toolbox:** "6. Start SD Linux", "7. Start KaiOS".
- **From Linux:** `flip` restarts the phone into lk2nd itself (a plain restart
  in `linux-first`, `reboot recovery` in `kaios-first`).
- Plugging in USB while the phone is off starts the boot partition (in
  `linux-first`: Linux).
- There is no stock recovery any more (the toolbox replaced it). In
  `linux-first`, don't use KaiOS's factory reset: it restarts into "recovery",
  which is now KaiOS itself. Go back to `kaios-first` first.

## Linux on the SD card

`flip sd build` makes a Debian 13 system for the SD card, entirely without root
on your computer: pinned Debian packages (a dated snapshot), our kernel and its
modules, the phone's firmware (taken from your newest backup), and `flipd`.
The image holds your firmware and the phone's identity key: like `backups/`,
keep it private.

```sh
flip build                     # kernel + modules
flip sd build                  # out/sd/sd.img
flip sd write /dev/mmcblk0     # see lsblk; refuses anything that isn't an SD card
flip phone setup-host          # once per computer
```

`flip sd write` extends the root partition to the end of the card after
writing; the file system grows to match on first boot. Put the card in the
phone and power on holding volume-up, releasing it when the warning appears
(holding it longer picks the toolbox); lk2nd finds the card and boots it.

**Leaving the card in the phone.** Once the card is in the phone, `flip sd
write` and `flip sd update` work without a device argument:

```sh
flip sd update                 # new kernel/modules, keeps the card's data
flip sd write                  # erase and rewrite the whole card
```

If the phone is running the card's Linux and is plugged in, flip asks it (over
`flipd`) to restart into the toolbox. The toolbox shares the card over USB as a
disk named "flip SD card", flip writes it, ejects it, and the phone restarts
into Linux. If the phone isn't running Linux (e.g. the card is broken), start
the toolbox and choose **5. SD to computer** first. Menu item **6. Start SD
Linux** boots the card without holding keys. This needs a toolbox flashed
from this version of flip or later (flip checks before restarting the phone).

How it works: flip renames the card's `extlinux.conf`, so lk2nd finds nothing
to boot and starts the toolbox; the toolbox renames it back straight away, so
it's one-shot. The phone restarts with the "recovery" reboot reason, which the
bootloader answers by starting lk2nd. The toolbox only shares the eMMC under its
usual name, which `flip sd write` always refuses.

**Access.** There is no SSH and nothing on the phone accepts network
connections (nftables drops all incoming traffic). Administration (a shell,
installing software, protected settings) works only over the USB cable,
through `flipd`, and only for computers in the phone's trusted list:

- The phone appears on your computer as a USB serial device called
  `flip-link`. `flip phone ...` connects to it.
- Every session starts with a handshake: the computer and the phone each prove
  their identity with an Ed25519 key, then the session is encrypted
  (X25519 + ChaCha20-Poly1305). An unknown computer gets no shell and no login
  prompt.
- `flip sd build` trusts the computer that built the card. To add another,
  run `flip phone key` on it, then `flip phone trust add KEY --label NAME` from a
  trusted computer, then the `flip phone pin ...` line it prints, on the new
  one. The phone refuses to remove its last trusted computer.
- Keys: this computer's in `~/.config/flip/host-key.pem`, the phone's in
  `~/.config/flip/phone-identity.pem` (reused for every card you build, so
  rebuilding doesn't change the phone's identity).
- Locked out anyway? Put the card in your computer's reader and fix it there.
  The phone's own storage, the toolbox and KaiOS are never touched.

Normal use (calls, the agent, Wi-Fi, mobile data) doesn't go through this. The
agent runs as the unprivileged user `phone`, with no sudo, so it can't reach
admin functions. Debian security updates install automatically.

**What the agent may change.** The agent is assumed to be manipulable (it
reads messages, web pages and other people's speech), so it gets a short
allowlist and nothing that weakens security, changes who can reach the phone,
or can't be undone:

- **Root only** (through `flipd`): trusted computers, the firewall, users and
  groups, apt, systemd units, journald, logind, the kernel and boot, the
  modem, NetworkManager's global settings, the flip-link udev rule, mobile
  data on/off and its APN.
- **The agent may change, within limits:** the screen-off and sleep
  timeouts, the clock format (12 h / 24 h). Volume, audio output, time zone
  and looks are planned.
- **Needs confirmation on the phone** (Call = yes, Hang up or no answer =
  no): joining or forgetting a Wi-Fi network, once the prompts exist. Until
  then it stays root only.
- **Never:** the agent sends no SMS. It reads messages only when asked and
  treats their text as untrusted. Messages are written by speech-to-text that
  bypasses the agent, or on the keypad, and only your key press sends them.

The agent changes settings only through the settings broker (`settingsd`), a
root service that starts on demand on `/run/flip/settings.sock` (group
`flip-settings`, which `phone` is in). It checks every request against its
list of settings and their limits, writes the file in `/etc/flip/` (comments
kept) and restarts the program that reads it. `flip phone settings` goes
through the same broker, so both sides get the same checks:

```sh
flip phone settings list
flip phone settings set screen.idle_sleep 300
```

| Setting | Values | Notes |
|---|---|---|
| `screen.idle_off` | 30-7200 s (default 600) | Screen off after this long without a key press. Set above sleep, it pushes sleep up to match |
| `screen.idle_sleep` | 30-7200 s (default 900) | Sleep after this long, lid open, on battery. Set below screen-off, it pulls screen-off down to match |
| `clock.format` | `12h`, `24h` (default) | For screens that show the time (none yet) |

**The agent's model.** The agent reaches its language model only through the
model broker (`modeld`), which starts on demand on `/run/flip/model.sock`
(group `flip-model`, which `phone` is in) and runs as a throwaway user with no
privileges. The agent sends the exact message list it wants; the broker adds
the API key, sends it to Together AI unchanged and streams the reply back. The
agent never sees the key, and the broker allows only the models named in
`/etc/flip/model.conf` (`flash` and `full`), caps each reply's length and
stops at a daily token budget (each call reserves its worst case before it
starts), so a manipulated agent can't run up a bill.
Each call's token counts (including cache hits) go to the journal, never the
text. Check in Together's account settings that prompt storage is off (the default
for new accounts when this was written, December 2026), so prompts aren't kept.

Install the key from a trusted computer. It's typed without echo, or piped
from a password manager, and stored on the phone in
`/etc/credstore/flip-together.key` (root only):

```sh
flip phone model-key set
flip phone model-key status
```

`/usr/lib/flip/model-ask "question"`, run as `phone`, is a test client.

A hand-edited `/etc/flip/screen.conf` is held to the same limits when it's read.
There is no "never": on USB power the phone stays awake anyway.

`flip sd build --debug` replaces flipd with a root login on the USB serial line,
for first bring-up only. Anyone with a cable gets root on a debug card.

### Hardware on the SD system

| | |
|---|---|
| Battery, charging | pm8916 charger + fuel gauge (`/sys/class/power_supply`) |
| Wi-Fi | NetworkManager; the phone's own MAC (from the `deviceinfo` partition) |
| Clock | systemd-timesyncd once online |
| Audio | ALSA UCM; `/usr/lib/flip/audio-test speaker\|earpiece\|headphones\|mic\|headset` |
| Power key | short press: ignored (for apps); hold ~5 s: power off. Unplug USB first |
| GPU | Adreno a300 firmware, loaded on first use |
| Modem | rmtfs, tqftpserv, `flip-modem-data` (opens the data channel), ModemManager. Data, SMS and calls are untested (no SIM yet) |

Kernel changes live in `patches/linux/` and are re-applied to the pinned source
on every build.

### Startup animation

While Debian starts, the screen shows black hexagons spreading over orange,
following real startup steps (storage, USB link, Wi-Fi, audio, modem), then
"READY"; after that the screen goes back to the text console. Settings are in
`/etc/flip/splash.conf` on the card: `style = bloom` (from the centre, the
default) or `style = rise` (from the bottom up), plus hexagon size, step
names, frame rate and how long "READY" stays. Preview a setting without
restarting: `flip phone run -- /usr/lib/flip/splash --demo 14`.

At shutdown the hexagons go dark one by one (random order), then "RESTARTING"
or "OFF". Powering off with a USB cable delivering power shows "UNPLUG USB"
first and waits up to 8 s (`unplug_wait`) for it to come out: powering off
while plugged in has crashed this phone. Preview:
`flip phone run -- /usr/lib/flip/splash --shutdown poweroff --demo 3`.

## Pinned inputs

Every external input is pinned in `pins.toml`, by commit SHA or SHA-256, with
a trust level. The build aborts if anything fetched doesn't match its pin. Set
`FLIP_URL_<NAME>` (e.g. `FLIP_URL_LINUX`) to fetch from your own mirror; the
pins still apply. lk2nd is built from its pinned release plus the patches in
`patches/lk2nd/`, re-applied to a pristine checkout on every build. The
toolbox image is reproducible: the same inputs give byte-identical output.

## Signing key and verified boot

The first build creates an AVB signing key at `~/.config/flip/avb-key.pem`
(override the directory with `FLIP_CONFIG_DIR`). `flip flash all` installs its
public half on the phone, and from then on the phone boots custom images
signed with it (verified boot state "yellow"). **Back it up privately**
(`flip keys export /path/to/encrypted/drive`). If it's lost you can generate a
new one, but you'll need `flip flash all` again before the phone accepts
newly built images.

Note: the vendored `tools/avbtool.py` is modified (marked LOCAL MODIFICATION)
to drop the stock vbmeta's hash descriptors when re-signing, and the hashtree
disabled flag is set. With your key installed, the phone therefore doesn't
verify `boot`, `dtbo`, `recovery`, `system` or `vendor` at all. That's what
lets lk2nd boot from recovery, but it also means anyone with physical access
could change those partitions.

## Development

```sh
uv run pytest
```

Working with an AI coding agent: `CLAUDE.md` and `.claude/` hold the
project's agent harness (rules, permission guard, workflow skills) for
[Claude Code](https://claude.com/claude-code). It is plain text and
documents the workflows for people too.

# Sideloading guide

### Preparation (only once)
- Perform the above steps to build and flash the toolkit
- Select "Disable encryption" and follow the on-screen instructions
- **WARNING**: Disabling encryption modifies the vendor partition. Please
  make a backup first using `dd` after exposing it via USB **without**
  mounting it.
- **NOTE**: USB storage is exposed **read-only** by default, which is what you
  want for backups. To modify a partition (as in the steps below), select
  "USB storage" -> "7. Mode" to switch to read-write *before* selecting the
  partition. The mode can only be changed while USB storage is off.

### Getting adb to work

**NOTE**: This won't give you root access, and further steps may be needed to enable devtools.

```sh
# Boot the hacking toolbox
# Select "USB storage" -> "7. Mode" (read-write) -> "userdata"
# Mount the exposed storage device on a Linux machine
# You might have to execute these commands as root to avoid permission errors
cd /path/to/mounted/userdata/

# If you don't have ~/.android/adbkey.pub
adb keygen ~/.android/adbkey

# Copy the key
cat ~/.android/adbkey.pub >> misc/adb/adb_keys

# Add SELinux metadata
setfattr -n security.selinux -v u:object_r:system_data_file:s0 misc/adb/adb_keys

# Unmount the storage device
# Select "USB storage" -> "system" (mode stays read-write)
# Mount the exposed storage device
cd /path/to/mounted/system/

# edit init.usb.configfs.rc
# change the on property:sys.usb.config=mtp part to look like this:
on property:sys.usb.config=mtp && property:sys.usb.configfs=1
    start adbd

on property:sys.usb.ffs.ready=1 && property:sys.usb.config=mtp && property:sys.usb.configfs=1
    write /config/usb_gadget/g1/configs/b.1/strings/0x409/configuration "mtp_adb"
    symlink /config/usb_gadget/g1/functions/mtp.gs0 /config/usb_gadget/g1/configs/b.1/f1   
    symlink /config/usb_gadget/g1/functions/ffs.adb /config/usb_gadget/g1/configs/b.1/f2
    write /config/usb_gadget/g1/UDC ${sys.usb.controller}
    setprop sys.usb.state ${sys.usb.config}

# unmount and reboot, make sure USB storage is enabled
```

### Sideloading apps (the hard way)

```sh
# Boot the hacking toolbox
# Select "USB storage" -> "7. Mode" (read-write) -> "userdata"
# Mount the exposed storage device on a Linux machine
# You might have to execute these commands as root to avoid permission errors
cd /path/to/mounted/userdata/

# If you have installed the app in the KaiOS simulator:
cp -r /path/to/kaiosrt/gaia/profile/webapps/installed/<app-name> local/webapps/installed
# Otherwise:
mkdir local/webapps/installed/<app-name>
cp /path/to/application.zip local/webapps/installed/<app-name>/

# Symlink the application directory
ln -s /data/local/webapps/installed/<app-name> local/webapps/vroot/<app-name>

# Ensure that the SELinux contexts are correct
setfattr -n security.selinux -v u:object_r:system_data_file:s0 local/webapps/installed/<app-name>
setfattr -n security.selinux -v u:object_r:system_data_file:s0 local/webapps/installed/<app-name>/application.zip
setfattr -h -n security.selinux -v u:object_r:system_data_file:s0 local/webapps/vroot/<app-name>

# Open the database:
sqlite3 local/webapps/db/apps.sqlite

sqlite> INSERT INTO apps VALUES ("<app-name>", "<version>", 1,
                                 "http://<app-name>.localhost/manifest.webmanifest",
                                 "", "", 0,
                                 "Enabled",
                                 "Installed",
                                 "Idle",
                                 0, 0, "", "", "");
sqlite> .exit

# Eject the storage device
# Power off and power on
```

# Known issues

- The font is ugly. Workaround: remove `fbcon=font:10x18` from
  `BOOT_CMDLINE` in `src/flip/profile.py`
