# Arm C short-sample harness

Run from the project root on local Windows with the project Python environment. The harness uses the current offline runner and starts a fresh EdgeTAM session from a derived registration. It runs Arm C by default. Select Arm 2 with `--arm 2` or run both arms sequentially from the same seed and at the same frames with `--arm both`. Both arms use nominal gating from the bound physical footprints, automatic recovery overlap 0.20, retry delays of 10, 30 and 60 source seconds, and a 60-second review candidate TTL. Arm C enables dormant-stop and Arm 2 disables it. A missing verifiable footprint leaves the nominal area unknown. The registered mask area is used separately by the existing recovery scale check.

## Primary case

B9.1 (object 20) intrudes on A8.1 (object 5) in the historical Arm C archive. The window spans archive +2300 through +2340, with source seed frame 354000 at 5900 s in the MP4. On the full frozen A8.1 seed tray, the archived A8.1 and B9.1 masks cover 96.28% and 0.84% at +2300. At +2332, their coverage is 0% and 94.79%, and A8.1 has no available published mask.

Use these PowerShell commands from the project root. Each invocation needs a new output directory.

```powershell
$video = 'inputs/Ja5-2RIOBXU_full.mp4'
$archive = 'outputs/icf-step3abc-nominal-dormantstop-6537s/arm_step3abc_nominal_dormantstop'
$primary = @($video, '--archive', $archive, '--seed-second', '2300', '--end-second', '2340', '--victim', 'A8.1', '--other', 'B9.1')

python -m tools.short_sample @primary --output-dir outputs/short-sample-primary-prepare --dry-prepare
python -m tools.short_sample @primary --output-dir outputs/short-sample-primary
python -m tools.short_sample @primary --output-dir outputs/short-sample-primary-pair --arm both
```

Dry prepare performs CPU decoding and archive checks without loading models. The second command prepares and verifies a new registration, then runs Arm C. The third command runs the optional pair. Both commands use the standard device selection unless an explicit `--device` is supplied. For a GPU run on the project machine, use the device verified to be the AMD Radeon RX 7900 XT in the active Python environment.

## Screenshot case

`issues/Arm C/B4.1 eating A4.1.png` corresponds to archive +4052, MP4 frame 459120 at 7652 s. Use A4.1 (object 7) as the tray owner and B4.1 (object 23) as the other mask. Start at +4000, source frame 456000, and include +4055. At +4052, the archived A4.1 mask still covers 95.53% of its frozen seed tray and B4.1 covers 3.89%. This window shows weak intrusion by the fixed-tray measure.

```powershell
$issue = @($video, '--archive', $archive, '--seed-second', '4000', '--end-second', '4055', '--victim', 'A4.1', '--other', 'B4.1')

python -m tools.short_sample @issue --output-dir outputs/short-sample-issue-prepare --dry-prepare
python -m tools.short_sample @issue --output-dir outputs/short-sample-issue
python -m tools.short_sample @issue --output-dir outputs/short-sample-issue-arm2 --arm 2
```

## Window and seed checks

`--seed-second` and `--end-second` are inclusive offsets on the historical archive. The difference must be 1–60 source seconds. A 60-second window has 61 samples including the seed, and model inference can take longer than 60 seconds of wall time. The historical frames must line up exactly with the runner’s seed-relative 1 Hz schedule. `--victim` identifies the owner of the accepted seed tray and `--other` identifies the other mask to measure on that tray.

Preparation verifies the MP4 byte length and SHA-256, exact source frame and time, calibration version, homography, and actual source and rectified dimensions. It checks direct and sequential decoding at the seed. It retains all available nonempty published masks in original relative registration order, with each retained numeric object ID, unit ID, and type unchanged. Both target seed masks and the victim’s accepted seed tray are required. The report records omitted IDs and the nominal areas available from the physical roster dimensions. The current registration reader must restore the written frame, masks, order, identities and calibration exactly.

The derived registration rebuilds seed and matcher references from that frame and its retained masks. Each run starts with fresh tracker memory, geometry fitting, motion history, and recovery episodes. The original tracker state and matcher gallery are unavailable to the short runs. Historical coverage indicates where to inspect the original failure. Whether a fresh short run reproduces it is an experimental result. Pixel logits before and after competition are outside this harness.

## Compare and replay

`prepare.json` records the historical rows, the verified seed registration path, frozen tray corners, omitted IDs, and exact Qt archive paths. After the selected runs finish, `comparison.json` contains historical measurements and the actual measurements from each selected arm in the same rows, keyed by absolute source frame and video timestamp. It includes individual mask and tray availability and the availability of each pair. Coverage is the fraction of the frozen full seed tray raster, with its corners rounded to the nearest pixel, covered by each available published mask, with zero for an unavailable mask. Review the source and the paired masks together to distinguish intrusion from actual piece movement.

Each arm’s propagation telemetry is under `telemetry/arm_c` or `telemetry/arm_2`. A dormant stop is observed only when a successful main EdgeTAM propagation records dormant exclusions that are absent from both its attempted and completed object IDs. The fresh retry deadlines are +10, +40 and +100 seconds after failure. A fresh run capped at 60 seconds cannot exhaust this full schedule. Treat a missing stop event as lack of observed activation.

Open the historical result and the selected arm results in Qt’s read-only Timeline. The new timelines start at the chosen seed, so primary archive +2332 is +32 s in both new results. Add `--offline` with the full result directory and keep its samples, manifest and history together.

```powershell
python -m frontend.qt $video --offline $archive
python -m frontend.qt $video --offline outputs/short-sample-primary/arm_c
python -m frontend.qt $video --offline outputs/short-sample-primary-pair/arm_c
python -m frontend.qt $video --offline outputs/short-sample-primary-pair/arm_2
python -m frontend.qt $video --offline outputs/short-sample-issue/arm_c
python -m frontend.qt $video --offline outputs/short-sample-issue-arm2/arm_2
```

The screenshot frame at archive +4052 is +52 s in the new screenshot-case runs. That output reports the same fixed-tray metric as the primary case.


## Continue from an original-session checkpoint

Use this workflow to carry the actual EdgeTAM memory and recovery state into a short branch. The forward run starts at the original registration frame, 216000. Each completed offset uses the original 1 Hz grid. A single forward run can save several checkpoints. For an initial acceptance run, capture +10, branch through +12, compare through frame 216720, and open the branch in native replay before starting the longer capture.

```powershell
$video = 'inputs/Ja5-2RIOBXU_full.mp4'
$reg = 'outputs/sam3_registration/frame_bf6500bef153'
$armC = @($video, '--registration', $reg, '--tracker', 'edgetam',
  '--memory-gate', 'nominal', '--auto-recovery-overlap', '0.20',
  '--auto-recovery-retry-delays', '10,30,60', '--review-candidate-ttl', '60',
  '--dormant-stop-propagation')

python -m application.offline @armC --seconds 12 --checkpoint-at 10 --output-dir outputs/arm-c-preflight
python -m application.offline @armC --seconds 2 --resume-checkpoint outputs/arm-c-preflight/checkpoints/checkpoint-000010 --output-dir outputs/arm-c-preflight-fork
python -m application.offline_checkpoint compare outputs/arm-c-preflight outputs/arm-c-preflight-fork --end-frame 216720
python -m application.offline_checkpoint replay outputs/arm-c-preflight-fork
python -m frontend.qt $video --offline outputs/arm-c-preflight-fork
```

If the original registration needs the existing cross-decoder tolerance, add `--registration-frame 216000 --registration-video-sha256 SHA256` to the forward command, using the independently verified original MP4 digest. Resume checks the same MP4 content and the exact decoded checkpoint frame. Use the same Python environment, model assets, and device settings for forward and resumed runs. Checkpoint runs accept the pinned default EdgeTAM model or an explicit local tracker snapshot. SAM3 and DINO use the resolved local snapshots. Add an explicit `--device` to `$armC` when needed.

After preflight, the investigated windows can share a single original-prefix run. The branch shown here covers the primary B9.1/A8.1 case.

```powershell
python -m application.offline @armC --seconds 4068 --output-dir outputs/arm-c-forward `
  --checkpoint-at 10 --checkpoint-at 190 --checkpoint-at 380 --checkpoint-at 720 `
  --checkpoint-at 1600 --checkpoint-at 2300 --checkpoint-at 3300 --checkpoint-at 3950

python -m application.offline @armC --seconds 40 --resume-checkpoint outputs/arm-c-forward/checkpoints/checkpoint-002300 --output-dir outputs/arm-c-fork-2300
python -m application.offline_checkpoint compare outputs/arm-c-forward outputs/arm-c-fork-2300 --end-frame 356400
python -m application.offline_checkpoint replay outputs/arm-c-fork-2300
python -m frontend.qt $video --offline outputs/arm-c-fork-2300
```

The +2300 checkpoint records source frame 354000. Branch sample 0 shows that observation without inference or a duplicate history record. The first new inference is on source frame 354060. The original +2332 incident is at branch +32, source frame 355920. Branch duration counts new samples on the original grid. The checkpoint and both result directories need to stay intact. Load only checkpoints from a trusted run because the checked payload uses Python pickle.

On Windows, capture reserves the final checkpoint directory and publishes `checkpoint.json` after writing and checksumming the payload. An interrupted save can leave a reserved directory without the final manifest. Inspect that directory for diagnosis and use a fresh output directory for another capture.

The checkpoint carries retained temporal memories and current automatic review offers, including shared offers. Each branch has a private history copy from sequence 1 and can replay completed steps that predate the branch. The compare command checks every expected frame in the inclusive range from the checkpoint to `--end-frame`. It requires nonempty masks and compares object order and mask bits, trays, tracking, policy events and the committed SQLite observation, calibration, unit and motion rows. The logical cutoffs exclude administrative close writes. The replay check decodes the registration image and recorded step images. Add `--require-straddling` for a branch known to complete a movement whose selected screenshot was captured before or at the checkpoint.

The commands reproduce the historical Arm C settings. Six runtime files differ between the historical 3771744 run and the current build. A successful comparison establishes parity between this build’s uninterrupted and resumed runs. Compare the same absolute frames with the 3771744 archive separately to determine whether the historical issue recurs.
