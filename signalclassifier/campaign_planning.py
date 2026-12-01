"""Metadata-only, bounded plans for comparable recording experiments.

Origin unions cover the whole supplied library, including files later omitted
from an experiment.  A plan never manufactures independent generator payloads,
fills short recordings or opens receiver/transmitter hardware.
"""
from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
from collections import Counter, defaultdict

from . import ml
from .decision import _label_level
from .topologies import validate_topology

SPLITS = ("train", "validation", "test")
FACETS = {"scheme", "waveform_family", "modulation", "protocol", "service", "emitter"}


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                    ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def _session_union(entries):
    """Strict session separation also retains cross-session physical aliases."""
    parents = list(range(len(entries)))
    tokens = {}

    def find(index):
        while parents[index] != index:
            parents[index] = parents[parents[index]]
            index = parents[index]
        return index

    for index, entry in enumerate(entries):
        for token in (("physical", entry["group_id"]), ("session", entry["session_group_id"]),
                      ("session", entry.get("metadata_session_group_id", entry["session_group_id"]))):
            if token in tokens:
                parents[find(index)] = find(tokens[token])
            else:
                tokens[token] = index
    components = defaultdict(list)
    for index, entry in enumerate(entries):
        components[find(index)].append(entry)
    for component in components.values():
        group = "session-union-" + _digest(sorted({entry["group_id"] for entry in component}))
        for entry in component:
            entry["group_id"] = group
    return entries


def _manual_assignments(entries, classes, seed, preferred_anchor):
    membership = defaultdict(set)
    for entry in entries:
        membership[entry["group_id"]].add(entry["label"])
    # First satisfy class coverage explicitly. Random whole-library shuffling
    # rarely covers all folds when many classes have exactly three roots.
    by_label = {label: {group for group, labels in membership.items() if label in labels} for label in classes}
    lengths = defaultdict(int)
    for entry in entries:
        lengths[(entry["label"], entry["group_id"])] = max(
            lengths[(entry["label"], entry["group_id"])], min(entry["sample_count"], preferred_anchor))
    assignments = None
    for attempt in range(24):
        candidate = {}
        order = sorted(classes, key=lambda label: (len(by_label[label]), _digest([seed, attempt, label])))
        failed = False
        for label in order:
            missing = [split for split in SPLITS if not any(candidate.get(group) == split for group in by_label[label])]
            for split in missing:
                choices = sorted((group for group in by_label[label] if group not in candidate),
                                 key=lambda group: (-lengths[(label, group)],
                                                    -sum(not any(candidate.get(other) == split for other in by_label[other_label])
                                                         for other_label in membership[group]),
                                                    _digest([seed, attempt, label, split, group])))
                accepted = False
                for group in choices:
                    candidate[group] = split
                    if all(len({candidate[other] for other in groups if other in candidate})
                           + sum(other not in candidate for other in groups) >= 3
                           for groups in by_label.values()):
                        accepted = True
                        break
                    del candidate[group]
                if not accepted:
                    failed = True
                    break
            if failed:
                break
        if not failed:
            assignments = candidate
            break
    if assignments is None:
        # Reuse the established ML splitter as a bounded fallback for coupled
        # roots. Failure stays an explicit omission, never training-only.
        if len(membership) <= 192:
            return ml._assign_groups(membership, classes, seed)
        raise ValueError("Kein vollständiger Gruppen-Split im begrenzten Planer gefunden; Herkunftsgruppen prüfen.")
    for group in sorted(set(membership) - set(assignments)):
        number = int(_digest([seed, group])[:8], 16) % 10
        assignments[group] = "train" if number < 6 else "validation" if number < 8 else "test"
    return assignments


def _quota_plan(entries, assignments, anchor, cap):
    """Every selected file contributes; optional extra windows are bounded."""
    capacities = [min(entry["sample_count"] // anchor, 4_194_304 // anchor, 64, cap) for entry in entries]
    quotas = [1] * len(entries)
    counts = Counter(assignments[entry["group_id"]] for entry in entries)
    sample_limit = ml.MAX_RETAINED_IQ_SAMPLES // anchor

    def can_add(split):
        phase = counts["test"] if split == "test" else counts["train"] + counts["validation"]
        return counts[split] < ml.MAX_SEGMENTS_PER_SPLIT and phase < sample_limit

    if (any(count > ml.MAX_SEGMENTS_PER_SPLIT for count in counts.values())
            or counts["train"] + counts["validation"] > sample_limit or counts["test"] > sample_limit):
        raise ValueError("Ein Fenster je Datei überschreitet das Profilbudget.")
    while True:
        advanced = False
        for index, entry in enumerate(entries):
            split = assignments[entry["group_id"]]
            if quotas[index] < capacities[index] and can_add(split):
                quotas[index] += 1
                counts[split] += 1
                advanced = True
        if not advanced:
            break
    rows = [{"recording_id": entry["id"], "group_id": entry["group_id"],
             "split": assignments[entry["group_id"]],
             "sample_starts": [index * anchor for index in range(quota)]}
            for entry, quota in zip(entries, quotas)]
    value = {"schema_version": 1, "anchor_samples": anchor, "recordings": rows}
    return {**value, "sha256": _digest(value)}, {
        "segments_by_split": {split: counts[split] for split in SPLITS},
        "train_validation_iq_bytes": (counts["train"] + counts["validation"]) * anchor * 8,
        "test_iq_bytes": counts["test"] * anchor * 8,
        "available_segments": sum(capacities), "selected_segments": sum(quotas),
        "capped": sum(quotas) < sum(capacities), "all_selected_recordings_represented": True}


def _recording_config(entry):
    # Keep the actual session in the local input; only the frozen plan carries
    # the potentially larger, library-wide physical union.
    return {"id": entry["id"], "path": entry["metadata_path"], "metadata_path": entry["metadata_path"],
            "label": entry["label"], "verified": True, "group_id": entry["session_group_id"],
            "recording_group_id": entry["recording_group_id"]}


def build_campaign_plan(recordings, topologies, config):
    """Return profiles, explicit omissions and a complete library inventory.

    Inputs are already path-resolved local recording entries and a registry
    snapshot. ``torch_available`` and optional ``available_families`` describe
    caller capabilities. Same-session recording holdout defaults to the explicit
    campaign policy ``True``; ``False`` additionally keeps whole sessions intact.
    Each returned config has one baseline segment length. Its sibling
    ``segment_lengths`` contains the frozen-anchor-compatible HPO choices.
    """
    if not isinstance(config, dict) or not isinstance(recordings, list) or not isinstance(topologies, list):
        raise ValueError("Kampagne benötigt Aufnahme- und Topologielisten sowie eine Konfiguration.")
    allow_same = config.get("allow_same_session", True)
    if type(allow_same) is not bool:
        raise ValueError("allow_same_session muss true oder false sein.")
    lengths = config.get("segment_lengths", [512, 1024, 2048, 4096])
    if (not isinstance(lengths, list) or not 1 <= len(lengths) <= 8
            or any(type(value) is not int or not 256 <= value <= 65536 for value in lengths)):
        raise ValueError("segment_lengths benötigt 1–8 ganze Werte von 256 bis 65536.")
    lengths = sorted(set(lengths))
    seed = config.get("seed", 42)
    if type(seed) is not int or not 0 <= seed <= 2**31 - 1:
        raise ValueError("seed muss eine ganze Zahl von 0 bis 2147483647 sein.")
    sample_cap = config.get("samples_per_class", 64)
    if type(sample_cap) is not int or not 12 <= sample_cap <= 1000:
        raise ValueError("samples_per_class muss eine ganze Zahl von 12 bis 1000 sein.")
    torch_available = config.get("torch_available", importlib.util.find_spec("torch") is not None)
    if type(torch_available) is not bool:
        raise ValueError("torch_available muss true oder false sein.")
    families = config.get("available_families")
    if families is not None and (not isinstance(families, list) or any(not isinstance(value, str) for value in families)):
        raise ValueError("available_families muss eine Liste von Familiennamen sein.")

    exclusions, warnings, inventory, resolved = [], [], [], []
    seen_ids = set()

    def exclude(reason, message, entry=None, **context):
        row = {"reason_code": reason, "message": message, **context}
        if entry is not None:
            row.update(recording_id=entry.get("id"), label=entry.get("label"))
        exclusions.append(row)

    # Inspect unverified and incompatible entries too: they can connect the
    # ancestors or duplicate hashes of two otherwise apparently separate files.
    for index, original in enumerate(recordings):
        entry = copy.deepcopy(original) if isinstance(original, dict) else {}
        identifier = entry.get("id")
        summary = {"input_index": index, "recording_id": identifier, "label": entry.get("label"),
                   "verified": entry.get("verified") is True, "status": "excluded"}
        inventory.append(summary)
        if not isinstance(identifier, str) or not identifier or len(identifier) > 1024 or identifier in seen_ids:
            exclude("invalid_recording_id", "Aufnahme-ID fehlt, ist zu lang oder doppelt.", entry)
            continue
        seen_ids.add(identifier)
        try:
            value = ml._config_recording_inventory(
                {"allow_same_session": True, "respect_generation_splits": True}, [entry])[0]
        except (OSError, ValueError, TypeError, KeyError) as error:
            exclude("unreadable_recording", f"Aufnahme kann nicht sicher inventarisiert werden: {error}", entry)
            continue
        value["_inventory_index"] = index
        resolved.append(value)
    resolved = ml._effective_recording_groups(resolved, True, respect_generation_splits=True)
    if not allow_same:
        resolved = _session_union(resolved)
    buckets = defaultdict(list)
    for entry in resolved:
        summary = inventory[entry["_inventory_index"]]
        summary.update(sample_count=entry["sample_count"], sample_rate=entry["sample_rate"],
                       effective_group_id=entry["group_id"], session_group_id=entry["session_group_id"],
                       recording_group_id=entry["recording_group_id"], generated=entry["generation_present"])
        label = entry.get("label")
        if entry.get("verified") is not True:
            exclude("unconfirmed_label", "Kein bestätigtes Klassenlabel; die Herkunft wurde trotzdem berücksichtigt.", entry)
            continue
        if not isinstance(label, str) or not label.strip() or len(label) > 120:
            exclude("invalid_label", "Bestätigtes Label muss 1–120 Zeichen enthalten.", entry)
            continue
        entry["label"] = label.strip()
        integrity = entry.get("integrity")
        if isinstance(integrity, dict) and any(integrity.get(key) is True for key in ("contains_sample_gaps", "has_sample_gaps")):
            exclude("sample_gaps", "Ausdrücklich gemeldete Samplelücken eignen sich nicht für diesen vollständigen Vergleich.", entry)
            continue
        if entry["sample_count"] < lengths[0]:
            exclude("recording_too_short", f"Weniger als {lengths[0]} Samples; keine Auffüllung mit Ersatzdaten.", entry)
            continue
        if entry["generation_present"]:
            generation = entry.get("generation")
            if (not isinstance(generation, dict) or not isinstance(generation.get("label_facet"), str)
                    or generation.get("label_facet") not in FACETS
                    or not isinstance(generation.get("facets"), dict)
                    or any(key not in FACETS or value is not None and (
                        not isinstance(value, str) or not value.strip() or len(value) > 120)
                           for key, value in generation["facets"].items())
                    or generation["facets"].get(generation["label_facet"]) != entry["label"]
                    or generation.get("reference_kind") != "controlled_generator_reference"
                    or any(not isinstance(generation.get(key), str) or not generation[key].strip() or len(generation[key]) > 1024
                           for key in ("campaign_id", "payload_root_id"))
                    or generation.get("planned_split") not in SPLITS):
                exclude("invalid_generator_provenance", "Generator-Label, Nutzdatenherkunft oder geplante Kohorte ist unvollständig.", entry)
                continue
            axis = generation["label_facet"]
            source = "generator_reference"
        else:
            axis = _label_level(entry["label"], entry.get("label_facet") or entry.get("label_axis") or "custom")
            if not isinstance(axis, str) or axis not in FACETS | {"custom"}:
                exclude("invalid_label_axis", "Unbekannte Aussageebene des bestätigten Labels.", entry)
                continue
            source = "recording_annotations"
        summary.update(label_axis=axis, label_source=source)
        buckets[(source, axis)].append(entry)

    available, raw_by_id = [], {}
    for raw in topologies:
        identifier = raw.get("id") if isinstance(raw, dict) else None
        try:
            topology = validate_topology(raw)
        except (ValueError, TypeError, KeyError) as error:
            exclude("invalid_topology", f"Topologie ist nicht validiert: {error}", topology_id=identifier)
            continue
        identifier = topology["id"]
        if identifier in raw_by_id:
            exclude("duplicate_topology", "Doppelte Topologie-ID im Registry-Snapshot.", topology_id=identifier)
            continue
        raw_by_id[identifier] = raw
        if topology["family"] != "feature_lda" and not torch_available:
            exclude("torch_unavailable", "Neuronale Topologie benötigt die hier nicht verfügbare PyTorch-Installation.", topology_id=identifier)
        elif families is not None and topology["family"] not in families:
            exclude("family_unavailable", "Modellfamilie ist laut Rechnerkonfiguration nicht verfügbar.", topology_id=identifier)
        elif raw.get("available") is False or raw.get("trainable") is False and raw.get("status") != "requires_torch":
            exclude("topology_unavailable", "Topologie ist im Registry-Snapshot ausdrücklich nicht verfügbar.", topology_id=identifier)
        else:
            available.append(topology)
    available.sort(key=lambda topology: topology["id"])

    profiles = []
    for (source, axis), bucket in sorted(buckets.items()):
        roots = defaultdict(set)
        for entry in bucket:
            roots[entry["label"]].add(entry["group_id"])
        for entry in bucket:
            if len(roots[entry["label"]]) < 3:
                exclude("insufficient_independent_groups", "Klasse benötigt mindestens drei globale Herkunftsgruppen; Wiederholungen und feste Nutzdaten zählen zusammen.", entry,
                        independent_groups=len(roots[entry["label"]]), label_axis=axis)
        bucket = [entry for entry in bucket if len(roots[entry["label"]]) >= 3]
        classes = sorted({entry["label"] for entry in bucket})
        if len(classes) < 2:
            for entry in bucket:
                exclude("insufficient_comparable_classes", "Auf dieser Label- und Herkunftsebene bleiben weniger als zwei bewertbare Klassen.", entry, label_axis=axis)
            continue
        if not available:
            for entry in bucket:
                exclude("no_available_topology", "Keine verfügbare validierte Topologie für einen bewertbaren Lauf.", entry)
            continue
        if source == "generator_reference":
            declared = defaultdict(set)
            for entry in bucket:
                declared[entry["group_id"]].add(entry["generation"]["planned_split"])
            conflicts = {group for group, splits in declared.items() if len(splits) != 1}
            for entry in bucket:
                if entry["group_id"] in conflicts:
                    exclude("generator_split_conflict", "Dieselbe globale Herkunft beziehungsweise Sitzung steht in mehreren Generator-Kohorten.", entry)
            bucket = [entry for entry in bucket if entry["group_id"] not in conflicts]
            assignments = {group: next(iter(splits)) for group, splits in declared.items() if group not in conflicts}
        else:
            try:
                assignments = _manual_assignments(bucket, classes, seed, lengths[-1])
            except ValueError as error:
                for entry in bucket:
                    exclude("no_complete_group_split", str(error), entry, label_axis=axis)
                continue
        complete_classes = {label for label in classes if all(
            any(entry["label"] == label and assignments[entry["group_id"]] == split for entry in bucket) for split in SPLITS)}
        for entry in bucket:
            if entry["label"] not in complete_classes:
                exclude("incomplete_class_split", "Klasse ist nicht in allen drei unveränderten Herkunfts-Kohorten vorhanden.", entry)
        bucket = [entry for entry in bucket if entry["label"] in complete_classes]
        classes = sorted(complete_classes)
        if len(classes) < 2:
            for entry in bucket:
                exclude("insufficient_comparable_classes", "Nach der Splitprüfung bleiben weniger als zwei Klassen.", entry)
            continue
        # Reserve metadata space as well as IQ space. Long Unicode IDs may
        # reach the ML plan's 512-KiB bound before its 1000-file bound.
        largest_row = max(len(json.dumps({"recording_id": entry["id"], "group_id": entry["group_id"],
                                         "split": "validation", "sample_starts": [index * lengths[-1] for index in range(min(64, sample_cap))]},
                                        ensure_ascii=False, separators=(",", ":")).encode()) + 1 for entry in bucket)
        metadata_capacity = max(6, (524288 - 1024) // largest_row)
        class_limit = min(64, metadata_capacity // 3)
        class_batches = [classes[start:start + class_limit] for start in range(0, len(classes), class_limit)]
        if len(class_batches[-1]) == 1:
            class_batches[-1].insert(0, classes[0])
        if len(class_batches) > 1:
            warnings.append({"reason_code": "class_subprofiles", "message": "Klassen-/Metadatenbudget erfordert feste Teilprofile; eine einzelne Restklasse erhält eine gekennzeichnete Referenzklasse.", "label_axis": axis})
        for class_batch in class_batches:
            rows = sorted((entry for entry in bucket if entry["label"] in class_batch), key=lambda entry: (entry["label"], entry["id"]))
            represented = set()
            for anchor in reversed(lengths):
                eligible = [entry for entry in rows if entry["sample_count"] >= anchor]
                valid_labels = {label for label in class_batch if all(any(
                    entry["label"] == label and assignments[entry["group_id"]] == split for entry in eligible) for split in SPLITS)}
                targets = [entry for entry in eligible if entry["id"] not in represented and entry["label"] in valid_labels]
                labels = {entry["label"] for entry in targets}
                if len(labels) == 1 and len(valid_labels) >= 2:
                    labels.add(sorted(valid_labels - labels)[0])
                if len(labels) < 2:
                    continue
                targets = [entry for entry in targets if entry["label"] in labels]
                references = []
                for label in sorted(labels):
                    for split in SPLITS:
                        references.append(next(entry for entry in eligible if entry["label"] == label
                                               and assignments[entry["group_id"]] == split))
                reference_ids = {entry["id"] for entry in references}
                rest = [entry for entry in targets if entry["id"] not in reference_ids]
                capacity = min(ml.MAX_RECORDINGS, ml.MAX_RETAINED_IQ_SAMPLES // anchor, metadata_capacity)
                room = capacity - len(references)
                if room < 1:
                    raise ValueError("Interner Profilrahmen lässt keine vollständige Klassenabdeckung zu.")
                file_batches = [rest[start:start + room] for start in range(0, len(rest), room)] or [[]]
                if len(file_batches) > 1:
                    warnings.append({"reason_code": "recording_subprofiles", "message": "Datei-/Speichergrenze erfordert feste Teilprofile mit wiederverwendeten Klassen- und Splitreferenzen.", "label_axis": axis, "anchor_samples": anchor})
                for part in file_batches:
                    selected = sorted(references + part, key=lambda entry: (entry["label"], entry["id"]))
                    plan, quota = _quota_plan(selected, assignments, anchor, sample_cap)
                    comparison_id = "dataset-" + plan["sha256"][:20]
                    profile_topologies = []
                    for topology in available:
                        raw = raw_by_id[topology["id"]]
                        minimum = raw.get("min_segment_length", 256)
                        maximum = raw.get("max_segment_length", 65536)
                        axes = raw.get("supported_label_facets")
                        if (type(minimum) is not int or type(maximum) is not int or not minimum <= anchor <= maximum
                                or axes is not None and (not isinstance(axes, (list, tuple, set)) or axis not in axes)):
                            exclude("topology_incompatible", "Topologie unterstützt den Segmentanker oder die Labelachse dieses Profils nicht.",
                                    topology_id=topology["id"], profile_id=comparison_id, label_axis=axis)
                        else:
                            profile_topologies.append(topology)
                    if not profile_topologies:
                        for entry in selected:
                            exclude("no_available_topology", "Keine verfügbare validierte Topologie passt zu diesem Datenprofil.", entry, profile_id=comparison_id)
                        continue
                    for topology_start in range(0, len(profile_topologies), 50):
                        topology_batch = profile_topologies[topology_start:topology_start + 50]
                        baseline = copy.deepcopy(config)
                        for key in ("torch_available", "available_families", "recordings", "dataset_plan", "topologies", "topology_ids", "topology", "topology_id"):
                            baseline.pop(key, None)
                        baseline.update(source="recordings", evaluation_mode="independent", allow_same_session=allow_same,
                                        respect_generation_splits=False, use_all_recordings=False,
                                        recordings=[_recording_config(entry) for entry in selected], dataset_plan=plan,
                                        segment_length=anchor, segment_lengths=[anchor], seed=seed,
                                        learning_rates=[config.get("learning_rate", .001)], batch_sizes=[config.get("batch_size", 32)],
                                        optimization={"enabled": False}, topologies=copy.deepcopy(topology_batch),
                                        topology_ids=[topology["id"] for topology in topology_batch])
                        baseline = ml._validate_config(baseline)
                        compatible_lengths = [length for length in lengths if length <= anchor and all(
                            raw_by_id[topology["id"]].get("min_segment_length", 256) <= length
                            <= raw_by_id[topology["id"]].get("max_segment_length", 65536) for topology in topology_batch)]
                        identifier = "profile-" + _digest([comparison_id, baseline["topology_ids"], source, axis])[:20]
                        shared = sorted(entry["id"] for entry in references if entry["id"] in represented)
                        omitted = [entry for entry in rows if entry["sample_count"] < anchor]
                        profile_exclusions = [{"recording_id": entry["id"], "label": entry["label"],
                                               "reason_code": "shorter_than_profile_anchor",
                                               "message": f"Kürzer als {anchor} Samples; separat bei kleinerem Anker prüfen."} for entry in omitted]
                        profile_warnings = []
                        if allow_same:
                            profile_warnings.append("Gleiche Aufnahmesitzung ist erlaubt: getrennte Originalaufnahmen sind keine unabhängig geprüften Sitzungen.")
                        if source == "generator_reference":
                            profile_warnings.append("Generator-Sollklassen sind Herkunftswissen, keine unabhängig decodierten Empfangsklassen oder Realweltbewertung.")
                        if shared or len(file_batches) > 1:
                            profile_warnings.append("Teilprofile teilen Referenzaufnahmen; ihre Ergebnisse sind keine unabhängigen Wiederholungen und verschiedene Datenprofile erhalten getrennte Vergleichsgruppen.")
                        if quota["capped"]:
                            profile_warnings.append("Feste Fensterquoten begrenzen Speicher und Segmentzahl; jede ausgewählte Datei bleibt mit mindestens einem Fenster vertreten.")
                        sample_rates = sorted({entry["sample_rate"] for entry in selected})
                        if len(sample_rates) > 1:
                            profile_warnings.append("Abtastraten unterscheiden sich: dieselbe Samplezahl hat unterschiedliche Zeitdauer; tatsächliche Raten bleiben pro Fenster erhalten.")
                        profiles.append({"id": identifier, "name": f"{axis} · {len(labels)} Klassen · N={anchor} · {len(selected)} Dateien",
                                         "comparison_group_id": comparison_id, "config": baseline, "dataset_plan": plan,
                                         "segment_lengths": compatible_lengths, "classes": sorted(labels),
                                         "label_axis": axis, "label_source": source,
                                         "split_source": "generator_cohorts" if source == "generator_reference" else "library_origin_assignment",
                                         "recording_ids": [entry["id"] for entry in selected],
                                         "topology_ids": baseline["topology_ids"], "quota": quota,
                                         "sample_rates": sample_rates,
                                         "shared_reference_recording_ids": shared, "warnings": profile_warnings,
                                         "exclusions": profile_exclusions})
                    represented.update(entry["id"] for entry in selected)
            for entry in rows:
                if entry["id"] not in represented:
                    exclude("no_complete_length_profile", "Kein vollständiger Klassen-/Herkunftssplit bei den gewählten Segmentlängen; keine Nur-trainieren-Ersatzbewertung.", entry, label_axis=axis)

    included = {identifier for profile in profiles for identifier in profile["recording_ids"]}
    used_topologies = {identifier for profile in profiles for identifier in profile["topology_ids"]}
    profiles_by_recording = defaultdict(list)
    for profile in profiles:
        for identifier in profile["recording_ids"]:
            profiles_by_recording[identifier].append(profile["id"])
    for summary in inventory:
        if isinstance(summary["recording_id"], str) and summary["recording_id"] in included and "effective_group_id" in summary:
            summary["status"] = "planned"
        summary["profile_ids"] = profiles_by_recording[summary["recording_id"]] if summary["status"] == "planned" else []
    counts = {"input_recordings": len(recordings), "inventoried_recordings": len(resolved),
              "confirmed_recordings": sum(item.get("verified") for item in inventory),
              "planned_recordings": len(included), "excluded_recordings": len(recordings) - sum(item["status"] == "planned" for item in inventory),
              "profiles": len(profiles), "input_topologies": len(topologies), "available_topologies": len(available),
              "planned_topologies": len(used_topologies), "candidate_experiments": sum(len(profile["topology_ids"]) for profile in profiles),
              "global_origin_groups": len({entry["group_id"] for entry in resolved})}
    reason_counts = dict(sorted(Counter(row["reason_code"] for row in exclusions).items()))
    if counts["excluded_recordings"]:
        warnings.append({"reason_code": "recordings_omitted", "message": f"{counts['excluded_recordings']} Aufnahme(n) sind mit Begründung nicht bewertbar."})
    return {"schema_version": 1, "ready": bool(profiles), "profiles": profiles, "inventory": inventory,
            "exclusions": exclusions, "warnings": warnings, "warning_counts": reason_counts,
            "counts": counts, "allow_same_session": allow_same, "segment_lengths": lengths,
            "ranking_scope": "comparison_group_id", "optimization_top_k": config.get("optimization_top_k", 10),
            "total_time_limit_seconds": None}
