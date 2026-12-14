# ForgeAxe Hashrate Benchmark

Frequency and voltage benchmark for miners running **Braiins Forge Firmware**
(for example the Forge Axe, 4x BM1370). It steps through settings, measures each
one, and leaves the miner on the best setting that passes every limit.

Single Python file, standard library only (Python 3.8+). Licensed GPL-3.0-or-later.

Not affiliated with or endorsed by Braiins. Braiins and Forge are their trademarks.

## How it measures

- **Readings** come from the miner's Prometheus endpoint, `http://<ip>:8081/metrics`,
  which needs no login: per-chip temperatures, board and PSU temperatures,
  input power, frequency, set voltage, PSU fault flags and the valid nonce counter.
- **Error rate** is measured from work actually done. The valid nonce counter is
  difficulty-1, so `valid hashrate = new valid nonces x 2^32 / seconds`. The
  shortfall against what the chips should produce (`frequency x cores per chip x
  chips`, 2040 cores for BM1370) is the error rate. Every result also prints the
  counting-noise band, so you can tell a real difference from noise.
- **Settings** are applied through the web API (`POST /api/config`), which needs
  the web login. Forge applies a change live in a few seconds, no reboot.

## Login

Changing settings needs the miner's web login. The tool never stores it:

```powershell
$env:FORGE_USER = "your-user"
$env:FORGE_PASSWORD = "your-password"
python forge_benchmark.py 192.168.1.50 --mode efficiency
```

Without the variables it asks for them when it starts. `--check` and `--dry-run`
need no login. The miner only offers plain HTTP, so the login crosses your LAN
unencrypted; run the tool on the same trusted network as the miner.

## Modes

| Mode | What it does |
|---|---|
| `efficiency` | Holds the frequency and lowers voltage step by step until the error rate fails. Good for cutting heat and power. |
| `grid` (default) | At each voltage, raises frequency until the error rate or a temperature limit stops it, then moves up a voltage step. Each new voltage starts at the frequency that failed one step lower, since more voltage only helps there; `--grid-full` measures every combination instead. A heat stop caps frequency for all higher voltages. |
| `--check` | Read-only: measures the current setting once. |
| `--dry-run` | Prints the plan and exits. |

## Safety

- The tool refuses to start unless the miner is running and the start voltage
  and frequency are inside the bounds the miner reports and your `--max-*` limits.
- The original tuning is saved first and put back on Ctrl+C, on any error, or
  if nothing passes. The restore retries for up to 3 minutes, logs in again if
  the session expired, ignores further Ctrl+C while it works, and confirms the
  miner took the setting. If it still fails it prints the setting to put back
  by hand.
- A setting is abandoned the moment the hottest chip passes `--max-chip-temp`
  (default 105 C; Forge itself stops at 110 C), the board passes `--max-pcb-temp`
  (70 C), the PSU passes `--max-psu-temp` (85 C), a PSU fault flag sets, a chip
  drops out, or the miner leaves the running state. A PSU fault, a lost chip or
  a stopped miner ends the whole run instead of trying another setting.
- Missing or unreadable temperatures count as a failure, not a pass: a few
  missed samples are tolerated, then the setting is abandoned.
- After a setting runs too hot the tool waits on the original setting until
  the chips cool down before trying the next one.
- A window where the miner's clock jumped, or that shows more valid work than
  the chips can do, is discarded rather than trusted.
- A passing setting must also average `--thermal-margin` (2 C) under those limits.
- `--soak N` holds the chosen setting for N minutes. If it fails, the next
  passing setting is tried instead of leaving a bad one applied.

## Useful options

```
-v / -f              start voltage (mV) / frequency (MHz), default: current
--voltage-step 10    --frequency-step 25
--max-voltage 1200   --max-frequency 800   --min-voltage 1000
--max-error 2.0      error ceiling, percent
--prefer             hashrate or efficiency (lowest J/TH); default follows --mode
--error-headroom 0.75  prefer settings under 75% of --max-error, so the pick
                     is not one that only just scraped under the ceiling
--warmup 120         seconds after applying before sampling
--benchmark-time 300 sample window per setting, seconds
--soak 0             minutes to verify the chosen setting
```

Results are written to `forge_benchmark_results_<ip>_<time>.json` and `.csv`,
updated after every setting so an interrupted run keeps what it measured.

`--check` assumes BM1370 (2040 cores per chip) unless you pass `--cores-per-chip`.
`--dry-run` plans with generic bounds; a real run uses the miner's own.

## Tests

```powershell
python -m unittest discover tests
```
