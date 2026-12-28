# Arrmada iPhone signing renewal

The home signer checks the installed, reviewed Arrmada release hourly and renews it when its
provisioning profile has five days left. The iPhone needs to be reachable on home Wi-Fi.
Open Arrmada and return to the Home Screen once after installing a new build. This gives the server
a matching-build background receipt. A later foreground session delays the upgrade until the app
returns to the background. If the app stopped while open, that receipt stays stale, so the job
ignores it at night (00:00–05:00) with 72 hours left, and at any hour with 24 hours left.

The Arrmada service keeps its own package, state, and helper. It uses the same Apple signing lock,
device pairing, and Home Assistant calendar guard as the existing household jobs. It verifies the
Apple provisioning profile, build, signature, package contents, and effective Keychain access before
an in-place upgrade. Afterward, it checks the installation path and saved-preferences fingerprint.

## Install the service

1. Build the device helper with `cargo build --locked --release --target x86_64-unknown-linux-musl`
   from `device-helper`. Install it and `renew.py` in `/opt/arrmada-renewal`, owned by root.
2. Create root-only `/etc/arrmada-renewal.json` using the existing signer and iPhone pairing.

   | Fields | Value |
   | --- | --- |
   | `bundle_id`, `team_id`, `udid`, `keychain_groups` | Private app and iPhone identity, with the reviewed effective Keychain groups as an array |
   | `pairing_directory`, `pairing_host`, `device_helper` | The existing pairing directory and host label, and the path to the built helper |
   | `signer_api`, `signer_user`, `signer_home`, `signer_executable`, `shared_lock` | Local signer API base, runtime account, state directory, CLI, and shared renewal lock |
   | `apple_roots`, `calendar_token_file` | Apple trust bundle and the path to the existing calendar credential |

3. Install the service and timer in `/etc/systemd/system`. In a private service drop-in, set
   `PYTHONPATH` to the existing calendar, state-write and IPA verification modules, add the existing
   signer service dependency, and allow writes to the signer state directory and shared lock.
   Reload systemd and stage a reviewed release before enabling the timer.

## Stage a reviewed release

After verifying and installing a new signed IPA in place, capture fresh Mac inventory with
`xcrun devicectl device info apps --bundle-id … --device … --json-output …`. Transfer the reviewed
IPA and inventory to the signing server with owner-only access. Run as root:

```sh
export PYTHONPATH=/path/to/existing/signing/modules
python3 /opt/arrmada-renewal/renew.py --stage /path/to/reviewed.ipa /path/to/mac-inventory.json
python3 /opt/arrmada-renewal/renew.py --check
systemctl enable --now arrmada-renewal.timer
```

`--check` confirms the installed package and the iPhone's background receipt without contacting
Apple or installing anything. `systemctl start arrmada-renewal.service` runs a normal due check.
Inspect `/var/lib/arrmada-renewal/status.json` and `last-install.json` for the recorded profile expiry
and upgrade result. If the network fails during signing, the job retries after 3, 6, then 12 hours.
If Apple signing fails for any other reason, the job pauses until the private signing log is reviewed
and the recorded `signing_blocked` field is cleared. A stopped job, or one still waiting with 24 hours
left, sends a phone alert through Home Assistant at most once a day, outside 23:00–07:00 and
Shabbat/Yom Tov. Ambiguous upgrades require reconciliation
unless fresh device inventory proves the previous installation is intact.

## Tests

`python3 test_renew.py` runs offline with stand-ins for the household modules, Apple, and the iPhone.
