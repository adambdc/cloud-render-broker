# Cloud ComfyUI video render broker

`crb` runs a short list of image-to-video shots on a cloud ComfyUI provider, one at a time, under a hard
spend cap. By default everything runs on a local fake provider and costs $0. `--live` runs smoke tests on Comfy Cloud,
up to $5 in total. **It is experimental: the Comfy Cloud adapter has not been verified against the live API.**

Needs Python 3.11+ and ffmpeg. There are no Python dependencies.

## Try it

```sh
python3 -m venv .venv
ln -sf ../../scripts/crb .venv/bin/crb      # optional: puts crb in the venv, no install needed
scripts/dry_run.sh                          # full 10-shot fake flow in a throwaway CRB_HOME
.venv/bin/python -m unittest discover -s tests -v
```

`python -m broker.cli` (from this folder), `scripts/crb` and `.venv/bin/crb` are the same program.
`pyproject.toml` also declares a `crb` console script for a normal `pip install`; that needs setuptools.

## Commands

| Command | What it does |
|---|---|
| `crb plan MANIFEST [--job JOB] [--json]` | Validate, check nodes/models/LoRAs, freeze and hash. `--job` adds a new version to an existing job; its spend and attempts carry over. |
| `crb approve JOB --cap N` | Record approval of this exact manifest. Needs a person at a terminal. |
| `crb run JOB [--live]` | Render every shot that is pending or rejected. Safe to run again after a crash. `--live` uses the paid service (experimental). |
| `crb resume JOB` | Record the yes after the $40 pause. Needs a person at a terminal. |
| `crb status [JOB] [--json]` | State, spend, reservations, shots. |
| `crb qa JOB` | Automatic checks and `contact_sheet.png`. If ffmpeg itself does not run or is stopped, it exits 6 and does not judge the shot. |
| `crb review JOB SHOT pass\|fail [--reason ...]` | Human verdict. A failed shot renders again on the next `run`. |
| `crb package JOB [--final]` | `--final` needs every shot accepted and writes `delivery/`. Without it, accepted shots go to `delivery-draft/`. |
| `crb kill JOB [--live]` / `crb kill --all [--live]` | Cancel and confirm. Live jobs need `--live`. A killed job needs a fresh approval. A render that had already finished is not listed as cancelled; the next approved `run` collects it. |
| `crb reconcile JOB --billed USD` | Compare the ledger with the bill. |

Exit codes: 0 ok, 2 invalid manifest or usage, 3 approval needed or $40 pause, 4 cap would be exceeded,
5 provider failure, 6 QA failure, 7 unknown remote state (also: another `crb` is working in this `CRB_HOME`).

**`kill --all --live` stops everything Comfy Cloud lists as running**, including jobs `crb` did not start, such as
work started by hand in the web UI.

## Spend rules

- Each attempt first reserves `(timeout_seconds + startup_seconds) x rate`, before it is submitted.
- It is submitted only if spend + held reservations + this one stays within the effective cap: the lowest of
  the approved cap, the manifest's `cap_usd` and $50 ($5 for `"smoke": true`). Nothing raises these.
- A non-smoke job pauses when that total would reach $40.
- The reservation becomes the actual cost afterwards. If the cost cannot be read, the full reservation stays.
- Three attempts per shot, retries and revisions together.
- If the outcome of a submission is unknown, the job halts with exit 7. It is never resubmitted. If its
  job id was stored, `run` looks it up again. If not, its remote job cannot be identified: use `kill --all` (with
  `--live` for a live job), then approve again; its reservation stays held.
- A timed-out shot is cancelled and the job halts. It is not retried until you run the job again.
- A status check that gets no answer does not stop the run. It is repeated until the shot's time limit, and then the
  shot is cancelled. If the cancel does not get through either, the job halts with exit 7 and the shot may still be
  running: use `crb run JOB --live` or `crb kill JOB --live` once the network is back. The job also halts with exit 7,
  at once, if Comfy Cloud refuses the check, for example because it does not know the job.

## Manifest

JSON; see `examples/vertical-product-spot-10.json`. Every field is required and unknown fields are rejected.
Paths are relative to the manifest. `client_ref` must be opaque: no names, emails or phone numbers.
Changing any value, or any workflow or input file, voids the approval.

Workflows are ComfyUI API format. These placeholders are filled per shot: `{{image}}`, `{{seed}}` (both must be
used), `{{duration_s}}`, `{{fps}}`, `{{frames}}`, `{{width}}`, `{{height}}`, and any other key in the shot's
`inputs`. Input keys that are `image` or end in `_image`, `_video`, `_audio` or `_file` are treated as files.

`formats/*.yaml` hold the per-format limits. They are written as JSON, which is valid YAML, so no parser is needed.

## Data

Job data is in `CRB_HOME` (default `~/.cloud-render-broker`): `ledger.sqlite3`, `jobs/`, `logs/crb.log`, and
`fake_provider/`. To make the fake provider misbehave, write `fake_provider/scenario.json`, for example
`{"s01": ["fail", "success"], "s02": "hang"}`. The behaviours are listed in `broker/providers/fake.py`.

**Test approvals:** `CRB_TEST_APPROVE=1` skips the terminal check for `approve` and `resume`, only when `CRB_HOME`
is set and is inside `/tmp` or `/var/folders`. The approval is recorded with method `test`.

## Live smoke test (experimental)

The Comfy Cloud adapter is written from the published API specs and is unverified against the live API. See
[what is not confirmed yet](#not-yet-confirmed-against-the-real-service).

**Limits.** `--live` accepts only manifests with `"smoke": true` and `"provider": "comfy_cloud"`, capped at $5 per
job. All live jobs in the ledger together, spend plus held reservations, also stay within $5 (exit 4). Live runs
use the default `~/.cloud-render-broker` ledger only, so changing `CRB_HOME` cannot reset that total. A job is
either live or simulated: to go live after a fake run, plan the manifest again as a new job.

**Key.** Set `COMFY_CLOUD_API_KEY` in one of these places. The first one found is used, and only with `--live`:

1. the environment
2. `.env` in this folder, as a `COMFY_CLOUD_API_KEY=...` line (the file is git-ignored)
3. macOS Keychain, service `comfy-cloud-api`

**1. Render one clip.** It reserves $0.64 per attempt: 660 s at $3.49/hr.

```sh
unset CRB_HOME
crb plan examples/smoke-wan22-i2v/manifest.json    # prints JOB; no network
crb approve JOB --cap 5                            # needs a person at a terminal
crb run JOB --live                                 # first checks nodes and models on Comfy Cloud, which is free
crb qa JOB
crb reconcile JOB --billed USD                     # once the bill shows it
```

**2. Cancel one on purpose.** Plan and approve the same manifest again, which gives a new JOB. Then:

```sh
crb run JOB --live       # terminal A
crb status JOB --json    # terminal B: wait until the attempt's state is "submitted"
crb kill JOB --live      # terminal B: cancels, confirms, prints the result
```

Run A then ends with exit 5. Compare the bill with `crb status` to see whether billing stopped at the cancel.
Without `--live`, `kill` still marks a live job killed, and a run in progress then cancels it, but `kill` itself
cannot confirm that and exits 7. If the broker crashed between submitting and saving the job id, use
`crb kill --all --live`; it also stops work started in the Comfy Cloud web UI.

**A failed still upload** stops the run with exit 5 before any job is created. Its reservation is released, but it
counts as one of the shot's three attempts.

### The smoke workflow

`examples/smoke-wan22-i2v/workflow_api.json` is Comfy's official Wan2.2 14B image-to-video template, converted to
API format.

<!-- Source of examples/smoke-wan22-i2v/workflow_api.json, fetched 2026-12-22:
https://raw.githubusercontent.com/Comfy-Org/workflow_templates/main/templates/video_wan2_2_14B_i2v.json -->
Source: <https://raw.githubusercontent.com/Comfy-Org/workflow_templates/main/templates/video_wan2_2_14B_i2v.json>
(fetched 2026-12-22)

- Node ids, node types, model files, sampler settings and the negative prompt come from the template.
- The template has a switch for its 4-step lightx2v LoRAs, off by default. Here it is **on**, to cut GPU time. The
  switch and math helper nodes are replaced by the values they produce.
- Size is 720x1280 instead of 640x640, and length is 49 frames instead of 81. At 16 fps that is 3.0625 s. Wan makes
  4n+1 frames, so a duration of exactly 3 s is not possible.
- `still.png` is a drawn placeholder made with ffmpeg.

### Not yet confirmed against the real service

- The adapter follows the published API specs but has only run against a mock.
- The missing-model check expects `/api/object_info` to list model files inside the loader nodes. If Comfy Cloud
  lists them elsewhere, the run stops with exit 2 before spending anything.
- 720x1280 in 4 steps should fit in 600 s, but that is untimed. A timeout is cancelled and the job halts.
- The template's `auto` video format gives H.264 MP4 in current ComfyUI source; Comfy Cloud may run another version.
- Cost counts `metrics.execution_ms` only. Whether startup is billed too needs a real bill. If the figure is
  missing, the full reservation stays held.
- v1 listing shows no `crb` attempt id, so a job whose id was lost cannot be matched. The fake provider behaves the
  same way.
