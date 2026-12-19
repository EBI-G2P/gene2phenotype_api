"""Panel membership rules. All membership writers must lock the LGD row first.

Hierarchy changes require a maintenance window with membership writers paused.
Normal assignment never grants UserPanel permissions or modifies draft selections.
"""

from dataclasses import dataclass
from itertools import groupby

from django.core.exceptions import ValidationError
from django.db import transaction

from ..models import LGDPanel, LocusGenotypeDisease, Panel, User


def required_panel_ids(panel_ids, panels=None):
    """Return requested IDs and their ancestors, rejecting missing IDs and cycles."""
    panels = Panel.objects.in_bulk() if panels is None else panels
    required = set()
    for panel_id in panel_ids:
        seen = set()
        while panel_id is not None:
            if panel_id in seen:
                raise ValidationError(f"Panel hierarchy contains a cycle at panel ID {panel_id}.")
            if panel_id not in panels:
                raise ValidationError(f"Panel ID {panel_id} does not exist.")
            seen.add(panel_id)
            required.add(panel_id)
            panel_id = panels[panel_id].parent_panel_id
    return required


def _save_membership(membership, actor, reason):
    if isinstance(actor, str):
        actor = User.objects.get(email=actor)
    if actor is not None:
        membership._history_user = actor
    membership._change_reason = reason
    membership.save()


def _lock_record(lgd):
    try:
        return LocusGenotypeDisease.objects.select_for_update().get(pk=lgd.pk, is_deleted=0)
    except LocusGenotypeDisease.DoesNotExist:
        raise ValidationError("Cannot change panels of a deleted or missing record.")


@dataclass
class AssignmentResult:
    memberships: list
    changed: list


@transaction.atomic
def assign_panels(
    lgd, panels, *, actor=None, reason=None, reject_existing=False,
    relevance_by_panel=None,
):
    """Ensure the requested memberships and ancestors, restoring soft deleted rows."""
    record = _lock_record(lgd)
    requested = {getattr(panel, "pk", panel) for panel in panels}
    hierarchy = Panel.objects.in_bulk()
    required = required_panel_ids(requested, hierarchy)
    existing = {row.panel_id: row for row in LGDPanel.objects.filter(lgd=record)}
    if reject_existing:
        for panel_id in sorted(requested):
            if panel_id in existing and not existing[panel_id].is_deleted:
                raise ValidationError(
                    f"G2P entry {record.stable_id.stable_id} is already linked to panel {hierarchy[panel_id].name}"
                )
    changed = []
    for panel_id in sorted(required):
        row = existing.get(panel_id)
        if row is not None and not row.is_deleted:
            continue
        if row is None:
            row = LGDPanel(
                lgd=record, panel_id=panel_id,
                relevance_id=(relevance_by_panel or {}).get(panel_id),
            )
        row.is_deleted = 0
        change_reason = reason or (
            "Panel assigned" if panel_id in requested else "Required ancestor of assigned panel"
        )
        _save_membership(row, actor, change_reason)
        changed.append(row)
    return AssignmentResult(
        list(LGDPanel.objects.filter(lgd=record, is_deleted=0).select_related("panel").order_by("panel_id")),
        changed,
    )


@transaction.atomic
def remove_panel(lgd, panel, *, actor=None):
    record = _lock_record(lgd)
    memberships = list(LGDPanel.objects.filter(lgd=record, is_deleted=0).select_related("panel"))
    stable_id = record.stable_id.stable_id
    if len(memberships) == 1:
        raise ValidationError(f"Can not delete panel '{panel.name}' for ID '{stable_id}'")
    selected = next((row for row in memberships if row.panel_id == panel.pk), None)
    if selected is None:
        raise ValidationError(f"Panel '{panel.name}' does not exist for ID '{stable_id}'")
    hierarchy = Panel.objects.in_bulk()
    for row in memberships:
        if row.panel_id != panel.pk and panel.pk in required_panel_ids([row.panel_id], hierarchy):
            raise ValidationError(
                f"Cannot remove panel '{panel.name}' while record '{stable_id}' belongs to dependent panel '{row.panel.name}'."
            )
    selected.is_deleted = 1
    _save_membership(selected, actor, "Panel removed")
    return selected


@transaction.atomic
def merge_panel_memberships(source, target, *, actor=None):
    """Merge active memberships, including relevance and soft deleted targets."""
    # Lock both records in the same order before inspecting either membership set.
    locked = list(LocusGenotypeDisease.objects.select_for_update().filter(
        pk__in=[source.pk, target.pk], is_deleted=0,
    ).order_by("pk"))
    if len(locked) != (1 if source.pk == target.pk else 2):
        raise ValidationError("Cannot merge panels of a deleted or missing record.")
    if source.pk == target.pk:
        return reconcile_panel_memberships(target, actor=actor)
    source_rows = list(LGDPanel.objects.filter(lgd=source, is_deleted=0))
    # Existing rows retain relevance, including on restoration. New rows inherit it.
    return assign_panels(
        target,
        list(LGDPanel.objects.filter(lgd=target, is_deleted=0).values_list("panel_id", flat=True))
        + [row.panel_id for row in source_rows],
        actor=actor, reason="Panel memberships merged",
        relevance_by_panel={row.panel_id: row.relevance_id for row in source_rows},
    )


@transaction.atomic
def reconcile_panel_memberships(lgd, *, actor=None, reason="Required ancestor backfill"):
    record = _lock_record(lgd)
    active = LGDPanel.objects.filter(lgd=record, is_deleted=0).values_list("panel_id", flat=True)
    return assign_panels(record, list(active), actor=actor, reason=reason)


def missing_parent_memberships(panels=None, *, chunk_size=1000):
    """Yield (record ID, stable ID, missing panel IDs) for active records only."""
    hierarchy = Panel.objects.in_bulk() if panels is None else panels
    # Validate even panels with no current memberships.
    required_panel_ids(hierarchy, hierarchy)
    rows = LGDPanel.objects.filter(is_deleted=0, lgd__is_deleted=0).order_by("lgd_id").values_list(
        "lgd_id", "lgd__stable_id__stable_id", "panel_id",
    )
    for record_id, group in groupby(rows.iterator(chunk_size=chunk_size), key=lambda row: row[0]):
        memberships = list(group)
        active = {row[2] for row in memberships}
        missing = required_panel_ids(active, hierarchy) - active
        if missing:
            yield record_id, memberships[0][1], sorted(missing)
