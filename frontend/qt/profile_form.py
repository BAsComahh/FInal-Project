"""Read-only profile rows and appendix descriptions for the Qt unit form."""
from collections.abc import Mapping
import re


def catalog_rows(roster, catalog, values):
    def records(entries):
        return [entry for entry in entries if isinstance(entry, Mapping)] if isinstance(entries, (list, tuple)) else []

    originals = records(catalog.get("source_entries"))
    original = originals[0] if originals else {}
    list_id = catalog.get("list_id", "A")
    payload = roster.payload
    payload = payload.get("lists", {}).get(list_id, {}).get("metadata", payload)
    sources = payload.get("sources") or ()
    index = original.get("source_index", 0)
    source = sources[index] if isinstance(sources, (list, tuple)) and isinstance(index, int) and 0 <= index < len(sources) else {}
    source = source if isinstance(source, Mapping) else {}
    appendix = source.get("appendix", {})
    appendix = appendix if isinstance(appendix, Mapping) else {}

    def row(label, value):
        return ("", label, value, "readonly", None)

    def names(entries):
        return {entry["name"].casefold(): entry for entry in records(entries) if isinstance(entry.get("name"), str)}

    def descriptions(labels, entries):
        lookup = names(entries)
        details = []
        for label in labels:
            key = label.casefold()
            base = re.sub(r"\s*\([^()]*\)$", "", key)
            definition = lookup.get(key) or lookup.get(base + " (n)") or lookup.get(base, {})
            if description := definition.get("description"):
                details.append(f"{label} — {description}")
        return "\n\n".join(details)

    rows = []
    title = catalog.get("unit_name") or catalog.get("name")
    points = values.get("points")
    heading = f"{title}  ·  {points} pts" if title and points is not None else title
    profile = "\n".join(filter(None, (heading, catalog.get("classification"))))
    if profile:
        rows.append(row("Unit profile", profile))
    fmt = lambda value: "—" if value is None else str(value)
    speed = values.get("speed_in")
    speed_text = "—" if speed is None else f"{speed:g}″"
    stat_keys = ("speed_in", "melee", "shooting", "defence", "unit_strength", "attacks", "nerve", "height")
    if any(key in values for key in stat_keys):
        stat_strip = [
            dict(label="Sp", value=speed_text),
            dict(label="Me", value=fmt(values.get("melee"))),
            dict(label="Sh", value=fmt(values.get("shooting"))),
            dict(label="De", value=fmt(values.get("defence"))),
            dict(label="US", value=fmt(values.get("unit_strength"))),
            dict(label="Att", value=fmt(values.get("attacks"))),
            dict(label="Ne", value=fmt(values.get("nerve"))),
            dict(label="Ht", value=fmt(values.get("height"))),
        ]
        rows.append(("", "Combat stats", stat_strip, "stats", None))
    summary, rows = rows, []
    if traits := values.get("traits"):
        rows.append(row("Traits", ", ".join(map(str, traits)) if isinstance(traits, (list, tuple)) else str(traits)))
    weapons = [f"{weapon['name']} ({weapon['range_in']:g} in)" for weapon in records(values.get("weapons"))
               if weapon.get("name") and isinstance(weapon.get("range_in"), (int, float))]
    if weapons:
        rows.append(row("Weapons", "\n".join(weapons)))
    for kind, section, label in (("", "", "Options"), ("spell", "spells", "Spells"),
                                 ("artefact", "artefacts", "Artefacts")):
        entries = names(appendix.get(section, ()))
        options = []
        for option in records(values.get("options")):
            if option.get("kind", "") != kind or not option.get("label"):
                continue
            heading = option["label"]
            if option.get("points") is not None:
                heading = f"{heading} · {option['points']} pts"
            definition = entries.get(str(option.get("name", "")).casefold(), {})
            notes = [f"Range: {definition['range']}" if definition.get("range") else "",
                     definition.get("targets"), definition.get("description")]
            options.append("\n".join(filter(None, (heading, *notes))))
        if options:
            rows.append(row(label, "\n\n".join(options)))
    rules = values.get("special_rules")
    if isinstance(rules, (list, tuple)) and (descriptions_text := descriptions(
            (rule for rule in rules if isinstance(rule, str)), appendix.get("special_rules", ()))):
        rows.append(row("Special rule reference", descriptions_text))
    if orders := [order for order in records(appendix.get("command_orders"))
                  if {"name", "target", "description"} <= order.keys()]:
        rows.append(row("Army command orders", "\n\n".join(
            f"{order['name']} · {order['target']}\n{order['description']}" for order in orders)))
    for label, details in (("Other unit notes", catalog.get("unparsed_details")),
                           ("Army list notes", appendix.get("unparsed_lines"))):
        if isinstance(details, (list, tuple)) and details:
            rows.append(row(label, "\n".join(map(str, details))))
    return summary, rows
