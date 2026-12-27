# Flic 2 setup

Gestures: **click → dell**, **double click → mac**, **hold → ps5**.
Each gesture sends an authenticated `POST` to the ZAP service on the Mac.

## What is verified and what is not

- Flic community posts by Flic staff describe the app's **Internet Request**
  action as supporting a chosen HTTP method (incl. POST), custom headers
  (key/value) and an optional body
  ([post 19123](https://community.flic.io/post/19123),
  [post 660](https://community.flic.io/post/660),
  [post 18139](https://community.flic.io/post/18139)).
  This is **forum information, not official documentation**, and has **not
  been verified on the installed iOS app version**. Check it as step 1 below.
- Flic staff state that OAuth2 flows are not possible from the app
  ([post 19954](https://community.flic.io/post/19954)). ZAP uses a static
  bearer header, which is a plain custom header, not OAuth2.
- Users report iOS-specific differences versus the hub/Mac app
  ([post 18406](https://community.flic.io/post/18406),
  [post 18664](https://community.flic.io/post/18664)). Test on the phone.

If the installed app cannot send POST with an `Authorization` header, **do not
disable authentication**: use the iOS Shortcut fallback below.

## Prerequisites on the Mac

1. Give the Mac a fixed LAN address (DHCP reservation in your router).
2. In `~/.config/zap/zap.toml`, set `[server] host = "<MAC_LAN_IP>"`, then
   `launchctl kickstart -k gui/$(id -u)/com.zap.server`.
3. If the macOS firewall is on, allow incoming connections for the venv Python
   (System Settings → Network → Firewall → Options). The prompt may appear on
   first start.
4. From the Mac, check: `curl -s http://<MAC_LAN_IP>:18765/health`
5. From another LAN device (or the iPhone with a REST client), check that a
   switch works:

   ```bash
   curl -X POST http://<MAC_LAN_IP>:18765/api/zap/mac \
     -H "Authorization: Bearer <TOKEN>"
   ```

The token is in `~/.config/zap/token` (`cat` it on the Mac; do not paste it
into chats, notes or screenshots).

## Configuring the button in the Flic app

For each gesture (Click / Double Click / Hold) of the button:

1. Add action → **Internet Request** (may be listed under Tools/Advanced).
2. Method: **POST**
3. URL: `http://<MAC_LAN_IP>:18765/api/zap/dell` (`/mac`, `/ps5` for the others)
4. Headers: key `Authorization`, value `Bearer <TOKEN>` (one space after Bearer)
5. Body: empty. Content type: leave default (ZAP ignores the body).
6. Save, press the button, then on the Mac: `tail -n 5 ~/Library/Logs/zap/zap.log`
   - `status=200` → works
   - `status=401` → header missing or wrong (check spacing/typos)
   - `status=405` → the app sent GET instead of POST
   - nothing logged → network: wrong IP, firewall, iPhone not on the LAN, or
     Local Network permission (below)

## iPhone permissions and limits

- **Local Network**: iOS asks the Flic app for Local Network access the first
  time it reaches a LAN address. If refused: Settings → Privacy & Security →
  Local Network → Flic → on.
- **Wi‑Fi**: the iPhone must be on the same LAN as the Mac (not cellular, not a
  guest network isolated from it).
- **Background / locked**: test with the Flic app in the background and the
  phone locked. Background behavior depends on iOS and the app; it is **not
  guaranteed** here until tested.
- **Bluetooth range**: Flic 2 ↔ iPhone is Bluetooth LE; keep the phone in the
  same room for reliable results.
- **The Mac must be awake** and the service running. ZAP does not change power
  settings. If the Mac sleeps, requests fail until it wakes.

## Fallback: iOS Shortcut

If the Flic app cannot send the header, create three Shortcuts with the action
**Get Contents of URL** (Method POST, Header `Authorization: Bearer <TOKEN>`)
and have the Flic gesture run the Shortcut. Limitations: running a Shortcut
from a locked phone may require unlocking or show a notification instead of
running silently; this adds an interaction step. Test and record the actual
behavior in `hardware-validation.md`.

## Security notes

Plain HTTP on the LAN does not protect the token from someone sniffing the
network. Acceptable on a trusted home network; see README "HTTPS (optional)"
otherwise. Never forward the port on the router or expose it publicly. To
rotate the token: write a new one to `~/.config/zap/token` (chmod 600),
restart the service, and update the Flic actions.
