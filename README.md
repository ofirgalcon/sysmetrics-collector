# sysmetrics collector

Apple Silicon only. A root LaunchDaemon runs one snapshot every 5 minutes and appends it to a local SQLite database. History is kept for 15 days.

This is the collector only. It does not upload to MunkiReport.

## Install

Local:

```sh
sudo ./install.sh
```

Fleet package (Munki / Jamf):

```sh
./package/build.sh
sudo installer -pkg package/build/sysmetrics-*.pkg -target /
```

Output is `package/build/sysmetrics-<SCRIPT_VERSION>.pkg`, signed with the first **Developer ID Installer** identity in the keychain when available (`SIGN_IDENTITY=…` to choose, `SIGN_IDENTITY=none` to skip). If Apple’s timestamp server is unreachable, the build signs without a timestamp. Payload is the collector only (script, LaunchDaemon, newsyslog). Prefer Apple Silicon scope in Munki/Jamf. Depend on the MunkiReport client so `munkireport-python3` is present; postinstall falls back to `/usr/bin/python3` if needed.

Notarize (run in Terminal.app so Apple TSA / notary are reachable):

```sh
export NOTARY_KEYCHAIN_PROFILE=your-profile   # from: xcrun notarytool store-credentials
# export SIGN_IDENTITY='Developer ID Installer: Your Name (TEAMID)'  # if TSA re-sign needed
./package/notarize.sh
```

Installed paths:

- `/usr/local/munkireport/sysmetrics/sysmetrics_collect.py`
- `/Library/MunkiReport/sysmetrics/sysmetrics.sqlite`
- `/Library/LaunchDaemons/com.github.munkireport.sysmetrics.plist`
- `/var/log/sysmetrics.log`
- `/etc/newsyslog.d/com.github.munkireport.sysmetrics.conf`

## What one row stores

| Column | Meaning |
| --- | --- |
| `ts` | Unix time of the sample |
| `sample_kind` | `snapshot` |
| `cpu_user`, `cpu_sys`, `cpu_idle` | Percent over about 1 second. Nice is included in user. |
| `load_avg`, `load_avg_5`, `load_avg_15` | Load averages |
| `mem_used_pct`, `mem_used_mb` | Active + wired + compressor-occupied RAM |
| `compressed_mb` | RAM occupied by the compressor |
| `swap_mb` | Swap used |
| `disk_r_bytes`, `disk_w_bytes` | Sum of physical `IOBlockStorageDriver` counters. Apple disk images are left out. |
| `disk_r_bps`, `disk_w_bps` | Bytes/sec over the previous interval when it is 10 minutes or less. Empty on the first row and after a longer gap. |
| `net_in_bytes`, `net_out_bytes` | Sum of link-level counters except `lo0` and tunnel, bridge, and Apple peer interfaces (`utun`, `bridge`, `gif`, `stf`, `anpi`, `ap`, `awdl`, `llw`) |
| `net_in_bps`, `net_out_bps` | Bytes/sec over the previous interval when it is 10 minutes or less. Empty on the first row and after a longer gap. |
| `gpu_busy` | GPU busy percent (not the 0–1 fraction stored by `usage_stats`) |
| `package_watts` | CPU+GPU package power |
| `cpu_watts`, `gpu_watts`, `ane_watts` | CPU, GPU, and Neural Engine power |
| `mem_pressure` | Memory pressure percent, 0–100. Empty on collector versions before 5. |
| `thermal_pressure` | `Nominal`, `Moderate`, `Heavy`, `Trapping`, or `Sleeping` |

GPU, watts, and thermal come from one 1-second `powermetrics` sample and need root. The other fields are still stored if that command fails.

## Inspect

```sh
sudo sqlite3 -header -column /Library/MunkiReport/sysmetrics/sysmetrics.sqlite \
  "SELECT datetime(ts,'unixepoch','localtime') AS ts,
          printf('%.1f', cpu_user) AS user,
          printf('%.1f', cpu_sys) AS sys,
          printf('%.1f', gpu_busy) AS gpu,
          printf('%.1f', mem_used_pct) AS mem,
          disk_r_bps AS disk_r,
          net_in_bps AS net_in,
          printf('%.2f', package_watts) AS watts,
          thermal_pressure AS thermal
   FROM samples ORDER BY ts DESC LIMIT 20;"
```

For a boxed table instead: swap `-header -column` for `-box`.

`SYSMETRICS_DB` overrides the database path. `SYSMETRICS_RETENTION_DAYS` overrides retention (default 15).

## Uninstall

```sh
sudo ./uninstall.sh
```

## MunkiReport module

Uploading and graphing history is a separate Composer module:

- https://github.com/ofirgalcon/sysmetrics

