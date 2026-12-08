"""Application settings edited before starting the video frontend."""

from pathlib import Path

# Source-video seconds of consecutive missing-mask observations before failure.
TRACKING_DISAPPEARANCE_SECONDS = 10.0
CL06_MIN_AREA_RATIO = 0.25
CL06_MAX_AREA_RATIO = 3.00
D05_RECOVERY_CONSECUTIVE_OBSERVATIONS = 3
DEFAULT_TRACKER = "edgetam"
DEFAULT_INFERENCE_FPS = 1
DEFAULT_TRAY_SEARCH = "adaptive"

# Inclusive area-ratio bounds for retaining ordinary EdgeTAM memory.
EDGETAM_MEMORY_GATE_MIN_AREA_RATIO = 0.85
EDGETAM_MEMORY_GATE_MAX_AREA_RATIO = 1.40

# Static-unit in-place gating and per-object temporal memory freezing (Live EdgeTAM default, 2026-12-08).
STATIC_UNIT_REUSE_ENABLED = True
STATIC_REUSE_MIN_GRAY_STD = 8.0
STATIC_REUSE_MIN_CORRELATION = 0.85
STATIC_REUSE_RESIDUAL_THRESHOLD = 15.0
STATIC_REUSE_MAX_CHANGED_FRACTION = 0.10
STATIC_REUSE_HEARTBEAT_INTERVAL = 0
STATIC_REUSE_NEIGHBOR_MARGIN_PX = 24
STATIC_REUSE_NEIGHBOR_MODES = ("off", "visual_1hop")
STATIC_REUSE_NEIGHBOR_MODE = "off"

# Fixed photo cores protect published masks in ordinary Live EdgeTAM.
EDGETAM_TRAY_CORE_GUARD_ENABLED = True
EDGETAM_TRAY_CORE_INSET_PX = 4
EDGETAM_TRAY_CORE_EXPIRY_SECONDS = 40.0
EDGETAM_TRAY_CORE_MIN_GRAY_STD = 8.0
EDGETAM_TRAY_CORE_MIN_CORRELATION = 0.65
EDGETAM_TRAY_CORE_RESIDUAL_THRESHOLD = 18.0
EDGETAM_TRAY_CORE_MAX_CHANGED_FRACTION = 0.25
EDGETAM_TRAY_CORE_CHALLENGER_MIN_COVERAGE = 0.60
EDGETAM_TRAY_CORE_RELOCATION_MAX_COVERAGE = 0.25
EDGETAM_TRAY_CORE_RELOCATION_MIN_OUTSIDE = 0.50

# Trial mask-stability gates, relative to the last actual rectangle fit.
TRAY_STABLE_CENTROID_PCT = 5.0
TRAY_STABLE_MIN_MASK_IOU = 0.90
TRAY_FAILED_RETRY_SECONDS = 5.0

# User-selected experimental retrieval thresholds, not calibrated probabilities.
AUTO_RECOVERY_ENABLED = True  # EdgeTAM only; other trackers keep their failure display.
AUTO_RECOVERY_SIMILARITY = 0.70
AUTO_RECOVERY_MARGIN = 0.10
AUTO_RECOVERY_MIN_AREA_RATIO = 0.60
AUTO_RECOVERY_MAX_AREA_RATIO = 2.00
AUTO_RECOVERY_PROMPT = "miniature"
AUTO_RECOVERY_DETECTION_THRESHOLD = 0.30
# Trial overlap guard for manual/reviewed recovery commits; minor edge contact below this ratio is trimmed.
RECOVERY_OVERLAP_REJECT_RATIO = 0.20
# Automatic recovery overlap guard (2026-12-02): trim minor edge contact strictly below this ratio; 0.0 enforces strict 1-px rejection.
AUTO_RECOVERY_OVERLAP_REJECT_RATIO = 0.20

# Experimental tray-motion event thresholds, measured in geometry-source time.
MOTION_POSITION_TOLERANCE_MM = 30.0
MOTION_ROTATION_TOLERANCE_DEG = 30.0
MOTION_SETTLE_SECONDS = 5.0
MOTION_POSITION_SETTLE_MM = 4.0
MOTION_ROTATION_SETTLE_DEG = 4.0
MOTION_MAX_SETTLE_GAP_SECONDS = 3.0
MOTION_MIN_SETTLE_SAMPLES = 3

MOTION_PARAMETERS = dict(position_tolerance_mm=MOTION_POSITION_TOLERANCE_MM,
                         rotation_tolerance_deg=MOTION_ROTATION_TOLERANCE_DEG,
                         settle_seconds=MOTION_SETTLE_SECONDS, position_settle_mm=MOTION_POSITION_SETTLE_MM,
                         rotation_settle_deg=MOTION_ROTATION_SETTLE_DEG,
                         max_settle_gap_seconds=MOTION_MAX_SETTLE_GAP_SECONDS,
                         min_settle_samples=MOTION_MIN_SETTLE_SAMPLES)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUTPUT_DIR = PROJECT_ROOT / "outputs/sam3_registration"
FACING_TRACKING_ENABLED = False  # Retain D32 code; current runtime does not use facing.
DVMNET_FACING_ENABLED = True
DVMNET_FACING_CACHE = PROJECT_ROOT / "outputs/model_cache/dvmnet"
# Trial ambiguity guard between tray-edge angular errors; not model confidence.
FACING_EDGE_MARGIN_DEG = 20.0
# Trial lightweight checks; these are not calibrated identity/direction probabilities.
FACING_CHECK_MIN_SIMILARITY = 0.35
FACING_CHECK_ALTERNATIVE_MARGIN = 0.15
FACING_CHECK_CONSECUTIVE = 2
FACING_CHECK_MIN_COVERAGE = 0.25
FACING_RETRY_APPEARANCE_CHANGE = 0.12
FACING_RETRY_MIN_SECONDS = 2.0  # Geometry-source time; new appearance is also required.
DEFAULT_UNITS = PROJECT_ROOT / "inputs/units.video_estimate.json"
DEFAULT_BOARD_SIZE_IN = (72, 48)
