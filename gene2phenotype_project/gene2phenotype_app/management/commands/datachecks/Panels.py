from django.core.checks import Error
from django.core.exceptions import ValidationError

from gene2phenotype_app.models import Panel
from gene2phenotype_app.services.panels import missing_parent_memberships, required_panel_ids


def check_panel_memberships():
    hierarchy = Panel.objects.in_bulk()
    errors = []
    for panel in hierarchy.values():
        try:
            required_panel_ids([panel.pk], hierarchy)
        except ValidationError as error:
            errors.append(Error(
                f"Invalid hierarchy for panel {panel.pk} ({panel.name}): {'; '.join(error.messages)}",
                id="gene2phenotype_app.E601",
            ))
    if errors:
        return errors
    for record_id, stable_id, missing in missing_parent_memberships(hierarchy):
        labels = ", ".join(f"{pk} ({hierarchy[pk].name})" for pk in missing)
        errors.append(Error(
            f"Record {stable_id} (ID {record_id}) lacks required ancestor memberships: {labels}",
            hint="Run backfill_panel_memberships after reviewing its dry run.",
            id="gene2phenotype_app.E602",
        ))
    return errors
