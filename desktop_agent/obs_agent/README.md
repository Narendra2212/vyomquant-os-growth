# OBS connector agent

Runs on **your Windows workstation**, next to OBS Studio. It connects outbound to Growth OS over
HTTPS, performs a fixed list of recording operations on your local OBS, and uploads finished
recordings into the Growth OS media library.

It is not a server component. Growth OS runs perfectly well with no agent enrolled; the Creative
Studio simply reports that no workstation has been enrolled yet.

## Why it works this way

OBS listens on `127.0.0.1:4455` and has access to a capture of your screen and microphone. For a
server in another country to "control OBS" it would need an inbound route to this machine —
either port 4455 exposed to the internet or a tunnel — and that turns a local recorder into a
remotely operable one.

So the direction is inverted. Nothing reaches into your machine. This agent reaches out, asks
whether there is anything to do, and does only what is on a fixed list. Four things follow:

- **Port 4455 is never exposed.** Only a process on this machine needs it.
- **The OBS WebSocket password never leaves this machine.** Growth OS has no field, column or
  parameter for it. It is stored in Windows Credential Manager and used locally to compute the
  obs-websocket authentication string.
- **Growth OS cannot record your screen on demand.** It can queue a command; this agent decides
  whether to collect it. Closing the agent ends that completely.
- **The command list is enforced here, not only on the server.** Even a compromised Growth OS
  cannot make this agent change an input, a filter, an encoder, a hotkey or an output path,
  because this agent has no code that does those things.

## What it can do

| Operation | What it does in OBS |
|---|---|
| `connect` / `disconnect` | Open or close the local OBS WebSocket connection |
| `status` | Read version, current scene, recording state and duration |
| `start` / `stop` | Start or stop recording; report the file OBS wrote |
| `pause` / `resume` | Pause or resume, where the OBS output supports it |
| `list_scenes` | Read the scene names in your profile |
| `switch_scene` | Switch to a scene **an administrator has authorised by name** |

It does **not** change your OBS configuration. Recording templates chosen in the Creative Studio
are recorded as metadata against the recording; the agent reports whether the suggested scene
exists and otherwise leaves your setup alone.

## Install

Python 3.11 or newer.

```powershell
cd desktop_agent\obs_agent
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

## Set up OBS

1. OBS → **Tools → WebSocket Server Settings**.
2. Tick **Enable WebSocket server**.
3. Leave **Server Port** at `4455`.
4. Keep **Enable Authentication** ticked and copy the generated password.

Do not forward port 4455 through your router or firewall. Nothing outside this machine needs it.

## Enrol this workstation

In Growth OS, an administrator opens **Creative studio → OBS recording** and presses *Mint an
enrolment code*. The code is shown once, is valid for 30 minutes, and can be used once.

```powershell
python -m obs_agent enrol --server https://growth.example.com --code <code>
python -m obs_agent set-password
```

`set-password` prompts, so the password does not land in your shell history. Both secrets go to
Windows Credential Manager.

An administrator must then **approve** the device in Growth OS. Until they do, the agent
heartbeats and receives no commands — that is deliberate, so running this agent against someone
else's Growth OS grants nothing.

## Run it

```powershell
python -m obs_agent status   # check configuration and probe OBS
python -m obs_agent run      # poll for commands until Ctrl-C
```

Leave `run` going while you record. When a `stop` command completes, the agent uploads the
recording automatically.

To upload a recording you made yourself, with the OBS hotkey rather than from the dashboard:

```powershell
python -m obs_agent upload "D:\recordings\2026-03-04 14-21-55.mkv"
```

## Uploads

Recordings are large, so uploads are chunked and resumable:

1. The agent hashes the file and declares the digest and size.
2. If Growth OS already has that file, it says so and nothing is transferred.
3. Otherwise chunks are sent in order. An interrupted upload resumes from where it stopped;
   re-running the same command is safe.
4. On completion the server verifies the digest and only then stores the file, through the same
   validation every media upload goes through.

`.mkv` is accepted, so you do not need to change OBS's default container. That default exists
for a good reason: an `.mp4` truncated by a crash is unplayable, while an `.mkv` is still
readable up to the point it stopped.

## Settings

`%APPDATA%\VyomQuantGrowthOS\obs_agent.json` holds non-secret settings:

| Key | Default | Meaning |
|---|---|---|
| `server_url` | — | Growth OS base URL. Must be `https://` unless loopback |
| `obs_host` | `127.0.0.1` | Must resolve to loopback; anything else is refused |
| `obs_port` | `4455` | OBS WebSocket port |
| `poll_seconds` | `5` | Command poll interval; the server may raise it |
| `chunk_bytes` | `8388608` | Upload chunk size; the server caps it |
| `verify_tls` | `true` | Leave on. Turning it off warns on every request |
| `recording_dir` | — | Where OBS saves, for finding files to upload |
| `allow_unauthenticated_obs` | `false` | Opt-in for an OBS with authentication disabled |

Secrets are **not** in that file. They are in Credential Manager under
`VyomQuant Growth OS - OBS agent`. If `keyring` is not installed the agent falls back to a
permission-restricted file and warns on every write — install `keyring` instead.

## Revoking a workstation

An administrator presses *Revoke* in Growth OS. The device's token digest is cleared, its queued
commands are expired, and the next agent request is refused. Nothing needs to be done on this
machine, though you should also stop the agent and delete the stored token:

```powershell
python -m obs_agent set-password --password ""   # clears the OBS password
```

## Troubleshooting

**"Nothing is listening on 127.0.0.1:4455"** — OBS is closed, or its WebSocket server is not
enabled. See *Set up OBS*.

**"OBS requires a WebSocket password and none is configured"** — run
`python -m obs_agent set-password`.

**"This OBS has WebSocket authentication disabled"** — enable authentication in OBS. The agent
refuses an unauthenticated OBS because any process on this machine could otherwise drive it. If
you genuinely need to override this, set `allow_unauthenticated_obs` to `true` in the settings
file.

**"Growth OS rejected this device"** — it is awaiting approval, or it has been revoked. Ask an
administrator; enrol again if it was revoked.

**"not in the scenes an administrator authorised"** — scene switching is refused unless an
administrator lists the permitted scene names for this device. The default is none.
