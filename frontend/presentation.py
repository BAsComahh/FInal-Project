"""Window-local selection; never owns tracking, facing or Missing state."""


def unit_removed(state, unit_id):
    unit = state.units.units.get(unit_id)
    if unit is None:
        return False
    defaults = state.units.types[unit["type_id"]].get("attributes", {})
    return unit["attributes"].get("removed", defaults.get("removed")) is True


def can_recover_unit(state, unit_id):
    tracking = state.tracking.get(unit_id)
    return (state.stage == "playback" and state.tracker_name == "edgetam" and state.tracker_initialized
            and not state.model_failed and tracking is not None and tracking.active and tracking.status == "failed"
            and tracking.recovery_phase not in ("queued", "searching"))


def live_units(state):
    rows = {"A": [], "B": []}
    removed = []
    if state.stage == "playback":
        prediction = state.current.prediction or {}
        for obj, unit_id in state.units.bindings.items():
            unit = state.units.units[unit_id]
            catalog = state.units.types[unit["type_id"]]
            side = catalog.get("list_id", "A")
            name = catalog.get("classification") or catalog.get("unit_name") or catalog.get("name") or unit["type_id"]
            row = dict(unitId=unit_id, name=name, side=side, severity="normal", statusText="Tracking",
                       details="", canRecover=False)
            if unit_removed(state, unit_id):
                removed.append({**row, "severity": "removed", "statusText": "Removed"})
                continue
            tracking = state.tracking.get(unit_id)
            issues = unit_uncertainties(state, obj)
            if tracking is not None and not tracking.active:
                row.update(statusText="Routed")
            elif tracking is not None and tracking.status == "failed":
                recoverable = can_recover_unit(state, unit_id)
                if tracking.manual_recovery_required:
                    label = "Restored · Mark to recover" if recoverable else "Restored · Missing position"
                elif tracking.recovery_phase in ("queued", "searching"):
                    label = "Missing · Automatic search"
                else:
                    label = "Missing · Recover" if recoverable else "Missing"
                row.update(severity="danger", statusText=label, canRecover=recoverable,
                           details=tracking.recovery_note or issues.get("mask", ""))
            else:
                attention = []
                if obj in prediction.get("unavailable_ids", ()):
                    attention.append("Mask missing")
                if obj not in prediction.get("trays", {}):
                    attention.append("Tray missing")
                if "facing" in issues:
                    attention.append(f"Facing {issues['facing'].lower()}")
                if attention:
                    row.update(severity="warning", statusText=" · ".join(attention))
            rows[side].append(row)
    return dict(rowsA=rows["A"], rowsB=rows["B"], removedRows=removed, removedCount=len(removed),
                totalCount=len(rows["A"]) + len(rows["B"]) + len(removed), generation=state.source_ref.generation)


def unit_uncertainties(state, object_id):
    """Attention flags, independent of the algorithm's retained provenance."""
    prediction = state.current.prediction or {}
    unit_id = state.units.bindings.get(object_id)
    tracking = state.tracking.get(unit_id)
    if (object_id in prediction.get("inactive_ids", ()) or
            tracking is not None and (not tracking.active or tracking.status == "pending")):
        return {}
    issues = {}
    if tracking is not None and tracking.status == "failed":
        phase = tracking.recovery_phase
        if tracking.recovery_update_error:
            issues["mask"] = f"Recovery failed: {tracking.recovery_update_error}"
            if phase == "review":
                issues["mask"] += " · Candidate ready for review"
        elif phase in ("queued", "searching"):
            return {}
        elif phase == "review":
            issues["mask"] = "Candidate ready for review"
        elif tracking.visibility is False:
            issues["mask"] = "Estimated"
        if ("mask" in issues and tracking.recovery_note and
                (not tracking.recovery_update_error or tracking.recovery_update_error not in tracking.recovery_note)):
            issues["mask"] += f" · {tracking.recovery_note}"
    if not state.rules.track_facing:
        return issues
    front = state.rules.fronts.get(object_id)
    if (front is None or object_id in prediction.get("unavailable_ids", ()) or
            tracking is not None and tracking.status == "failed"):
        issues["facing"] = "Unknown"
    else:
        phase = front.get("appearance", {}).get("recovery_phase")
        if phase in ("pending", "failed", "waiting"):
            label = "recovery failed" if phase == "failed" else phase
            issues["facing"] = f"Estimated · {label}"
        elif phase != "tracking" and front.get("source") != "manual":
            issues["facing"] = "Estimated · unchecked"
    return issues
