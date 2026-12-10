# MeshFu Loom Voice

A plugin for [MeshFu Loom](https://github.com/meshfu-hq/meshfu-loom): voice calls over Reticulum with Sideband,
MeshChatX, Columba and `rnphone` users, through LXST. The browser is the microphone and speaker.

## Install

Version 0.98, a testing preview released with MeshFu 0.98. Install [MeshFu Loom](https://github.com/meshfu-hq/meshfu-loom)
first, then this plugin from its release on GitHub (neither is on PyPI yet):

    pip install https://github.com/meshfu-hq/meshfu-loom-voice/releases/download/v0.98.0/meshfu_loom_voice-0.98.0-py3-none-any.whl

## LXST is installed separately

LXST, Reticulum's voice and streaming library, is licensed CC BY-NC-ND 4.0 (no derivatives, no commercial use
without its author's permission). This package does not include it, change it or depend on it in its metadata.
Install it yourself, beside Loom, if its license suits your use:

    pip install lxst

In MeshFu, an administrator gets it with one press: Plugins, Parts to get, LXST (its license is shown first; the
tested version is downloaded from PyPI and checked). Without LXST the plugin says so and stays off.

## Use

Switch on "Voice" under Settings, Plugins, and restart. In the Voice tab:

- **Who may call**: nobody (the start), favourites, or anyone. While nobody may call, the phone is not announced.
  Calling out works either way.
- **Call** a person by their address. The codec follows the way to them: Codec2 when it is slow (a LoRa radio),
  Opus otherwise, unless a profile is chosen.
- **Answer**, **hang up** and **mute** in the tab. The browser asks for the microphone; browsers give it only to
  pages over https (or on this computer).

## Voice rooms (Partyline)

With Partyline installed beside Loom (`pip install partyline`, public domain), the Voice tab also joins Partyline
servers: group voice rooms, like a radio net. Servers are found by their announces or joined by address. Push to talk
is the start (hold the button or the space bar); "when I speak" and "open microphone" are the other modes. Partyline
needs a link of more than about 6 kbit/s, so not a slow LoRa setting.

## Hosting a voice room server

"Host a voice room server" (off at first) runs a Partyline server in the node, on an identity of its own: rooms with
a codec each (Opus for fast links, Codec2 down to 700 bit/s), an optional password, announced every hour. Anyone on
the mesh joins it with Partyline, Loom or MeshFu; the node's own user joins it from "Voice rooms" (in-process, as
Partyline's dial-in callers join).

## Voicemail

Off at first. When on, a call that rings unanswered for a while (25 s at first) is answered by the node: a greeting
plays (two short tones, or a WAV you give: 16-bit mono, 48 kHz, up to 30 s), and what the caller says is kept, up to a
minute at first. Messages are listed, played and deleted in the Voice tab.

Audio between browser and node: 16-bit mono PCM at 48 kHz over the WebSocket `/api/plugins/voice/audio?token=...`.
