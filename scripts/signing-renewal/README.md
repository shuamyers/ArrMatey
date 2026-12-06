# Arrmada iPhone signing renewal

The home signer checks the installed, reviewed Arrmada release hourly and renews it when its
provisioning profile has five days left. The iPhone needs to be reachable on home Wi-Fi.
Open Arrmada and return to the Home Screen once after installing a new build. This gives the server
a matching-build background receipt. A later foreground session prevents the upgrade until the app
returns to the background.

The Arrmada service keeps its own package, state, and helper. It uses the same Apple signing lock,
device pairing, and Home Assistant calendar guard as the existing household jobs. It verifies the
Apple provisioning profile, build, signature, package contents, and effective Keychain access before
an in-place upgrade. Afterward, it checks the installation path and saved-preferences fingerprint.

## Install the service

1. Build the device helper with `cargo build --locked --release --target x86_64-unknown-linux-musl`
   from `device-helper`. Install it and `renew.py` in `/opt/arrmada-renewal`, owned by root.
2. Create root-only `/etc/arrmada-renewal.json` with string fields `bundle_id`, `team_id`, and
   `udid` from the existing private app and device configuration. Add a `keychain_groups` array
   matching the effective access groups of the previously reviewed app. The installed IPTV phone tooling
   provides the calendar, atomic state-write and package verification modules on the service's
   `PYTHONPATH`.
3. Install the service and timer in `/etc/systemd/system` and reload systemd. Stage a reviewed release
   before enabling the timer.

## Stage a reviewed release

After verifying and installing a new signed IPA in place, capture fresh Mac inventory with
`xcrun devicectl device info apps --bundle-id … --device … --json-output …`. Transfer the reviewed
IPA and inventory to the signing server with owner-only access. Run as root:

```sh
export PYTHONPATH=/opt/iptv-phone-signing/lib:/opt/iptv-phone-signing
python3 /opt/arrmada-renewal/renew.py --stage /path/to/reviewed.ipa /path/to/mac-inventory.json
python3 /opt/arrmada-renewal/renew.py --check
systemctl enable --now arrmada-renewal.timer
```

`--check` confirms the installed package and the iPhone's background receipt without contacting
Apple or installing anything. `systemctl start arrmada-renewal.service` runs a normal due check.
Inspect `/var/lib/arrmada-renewal/status.json` and `last-install.json` for the recorded profile expiry
and upgrade result. If Apple signing fails, the job pauses until the private signing log is reviewed
and the recorded `signing_blocked` field is cleared. Ambiguous upgrades require reconciliation
unless fresh device inventory proves the previous installation is intact.
