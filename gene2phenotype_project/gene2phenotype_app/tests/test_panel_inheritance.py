import json
from concurrent.futures import ThreadPoolExecutor
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest import skipUnless
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.core.management import CommandError, call_command
from django.db import close_old_connections, connection
from django.db.models.deletion import ProtectedError
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from rest_framework.test import APIClient

from gene2phenotype_app.management.commands.datachecks.Panels import (
    check_panel_memberships,
)
from gene2phenotype_app.models import (
    Disease,
    G2PStableID,
    LGDPanel,
    LocusGenotypeDisease,
    Panel,
    Publication,
    User,
    UserPanel,
)
from gene2phenotype_app.serializers.panel import PanelDetailSerializer
from gene2phenotype_app.services.panels import (
    assign_panels,
    merge_panel_memberships,
    missing_parent_memberships,
    reconcile_panel_memberships,
    remove_panel,
    required_panel_ids,
)
from gene2phenotype_app.views.locus_genotype_disease import delete_lgd_record


class PanelFixtureMixin:
    fixtures = [
        f"gene2phenotype_app/fixtures/{name}.json"
        for name in [
            "attribs",
            "source",
            "sequence",
            "locus",
            "ontology_term",
            "disease",
            "g2p_stable_id",
            "cv_molecular_mechanism",
            "locus_genotype_disease",
            "user_panels",
            "lgd_panel",
            "publication",
        ]
    ]

    def setUp(self):
        self.record = LocusGenotypeDisease.objects.get(pk=5)
        self.actor = User.objects.get(email="user5@test.ac.uk")
        self.parent = Panel.objects.create(
            name="Immunology", description="Immune disorders", is_visible=1
        )
        self.child = Panel.objects.create(
            name="Immunodeficiencies",
            description="Cellular and humoral immunodeficiencies",
            is_visible=1,
            parent_panel=self.parent,
        )
        self.other_child = Panel.objects.create(
            name="Immune child",
            description="Another subpanel",
            is_visible=1,
            parent_panel=self.parent,
        )
        self.client = APIClient()
        self.client.force_authenticate(self.actor)

    def active_ids(self, record=None):
        return set(
            LGDPanel.objects.filter(
                lgd=record or self.record, is_deleted=0
            ).values_list("panel_id", flat=True)
        )


class PanelInheritanceTests(PanelFixtureMixin, TestCase):
    def test_child_assigns_parent_and_audits_actor(self):
        review = self.record.date_review
        result = assign_panels(self.record, [self.child], actor=self.actor)
        self.assertEqual(
            {row.panel_id for row in result.changed}, {self.child.pk, self.parent.pk}
        )
        history = LGDPanel.history.filter(
            lgd_id=self.record.pk, panel_id=self.parent.pk
        ).get()
        self.assertEqual(history.history_user_id, self.actor.pk)
        self.assertIn("ancestor", history.history_change_reason)
        self.record.refresh_from_db()
        self.assertEqual(self.record.date_review, review)

    def test_parent_does_not_assign_children(self):
        assign_panels(self.record, [self.parent])
        self.assertNotIn(self.child.pk, self.active_ids())

    def test_both_orders_and_shared_ancestors_are_deduplicated(self):
        result = assign_panels(self.record, [self.child, self.parent, self.other_child])
        self.assertEqual(len(result.changed), 3)
        count = LGDPanel.history.count()
        result = assign_panels(self.record, [self.parent, self.other_child, self.child])
        self.assertEqual(result.changed, [])
        self.assertEqual(LGDPanel.history.count(), count)

    def test_multilevel_hierarchy_survives_names_and_descriptions_changing(self):
        root = Panel.objects.create(name="Root", description="Root", is_visible=1)
        self.parent.parent_panel = root
        self.parent.save()
        Panel.objects.filter(pk=self.child.pk).update(
            name="Renamed child", description="Renamed description"
        )
        Panel.objects.filter(pk=self.parent.pk).update(
            name="Renamed parent", description="Other description"
        )
        assign_panels(self.record, [self.child.pk])
        self.assertTrue(
            {root.pk, self.parent.pk, self.child.pk}.issubset(self.active_ids())
        )

    def test_deleted_parent_and_child_are_restored_without_duplicates(self):
        for panel in [self.parent, self.child]:
            LGDPanel.objects.create(lgd=self.record, panel=panel, is_deleted=1)
        assign_panels(self.record, [self.child], actor=self.actor)
        self.assertEqual(
            LGDPanel.objects.filter(
                lgd=self.record, panel__in=[self.parent, self.child]
            ).count(),
            2,
        )
        self.assertTrue({self.parent.pk, self.child.pk}.issubset(self.active_ids()))

    def test_parent_removal_is_rejected_and_child_removal_retains_parent(self):
        assign_panels(self.record, [self.child])
        with self.assertRaisesMessage(ValidationError, "dependent panel"):
            remove_panel(self.record, self.parent)
        remove_panel(self.record, self.child)
        self.assertIn(self.parent.pk, self.active_ids())
        self.assertNotIn(self.child.pk, self.active_ids())

    def test_transitive_dependency_prevents_removal(self):
        root = Panel.objects.create(name="Root", description="Root", is_visible=1)
        self.parent.parent_panel = root
        self.parent.save()
        assign_panels(self.record, [self.child])
        with self.assertRaisesMessage(ValidationError, "dependent panel"):
            remove_panel(self.record, root)

    def test_last_panel_is_preserved(self):
        only_panel = (
            LGDPanel.objects.filter(lgd=self.record, is_deleted=0).first().panel
        )
        LGDPanel.objects.filter(lgd=self.record).exclude(panel=only_panel).update(
            is_deleted=1
        )
        with self.assertRaisesMessage(ValidationError, "Can not delete panel"):
            remove_panel(self.record, only_panel)

    def test_missing_panels_and_cycles_are_rejected(self):
        with self.assertRaisesMessage(ValidationError, "does not exist"):
            required_panel_ids([-1])
        self.parent.parent_panel = self.child
        with self.assertRaisesMessage(ValidationError, "cycle"):
            self.parent.clean()
        self.parent.save()  # Simulate an unsupported writer bypassing validation.
        with self.assertRaisesMessage(ValidationError, "cycle"):
            assign_panels(self.record, [self.child])
        self.assertEqual(check_panel_memberships()[0].id, "gene2phenotype_app.E601")

    def test_self_parenting_is_rejected_and_parent_deletion_is_protected(self):
        self.parent.parent_panel = self.parent
        with self.assertRaisesMessage(ValidationError, "cycle"):
            self.parent.clean()
        with self.assertRaises(ProtectedError):
            self.parent.delete()

    def test_failed_assignment_rolls_back_memberships_and_history(self):
        count = LGDPanel.history.count()
        real_save = LGDPanel.save

        def fail_on_child(row, *args, **kwargs):
            if row.panel_id == self.child.pk:
                raise RuntimeError("Simulated failure")
            return real_save(row, *args, **kwargs)

        with patch.object(LGDPanel, "save", fail_on_child):
            with self.assertRaisesMessage(RuntimeError, "Simulated failure"):
                assign_panels(self.record, [self.child])
        self.assertNotIn(self.parent.pk, self.active_ids())
        self.assertEqual(LGDPanel.history.count(), count)

    def test_deleted_records_reject_assignments_and_full_deletion_is_allowed(self):
        assign_panels(self.record, [self.child])
        delete_lgd_record(self.record)
        self.assertFalse(self.active_ids())
        with self.assertRaisesMessage(ValidationError, "deleted or missing"):
            assign_panels(self.record, [self.child])

    def test_merge_restores_deleted_target_memberships(self):
        source = (
            LocusGenotypeDisease.objects.filter(is_deleted=0)
            .exclude(pk=self.record.pk)
            .first()
        )
        assign_panels(source, [self.child])
        for panel in [self.child, self.parent]:
            LGDPanel.objects.create(lgd=self.record, panel=panel, is_deleted=1)
        merge_panel_memberships(source, self.record, actor=self.actor)
        self.assertTrue({self.child.pk, self.parent.pk}.issubset(self.active_ids()))
        self.assertTrue(
            {self.child.pk, self.parent.pk}.issubset(self.active_ids(source))
        )

    def test_merge_endpoint_retains_required_parents_on_surviving_record(self):
        source = LocusGenotypeDisease.objects.get(stable_id__stable_id="G2P00002")
        assign_panels(source, [self.child])
        LGDPanel.objects.create(lgd=self.record, panel=self.parent, is_deleted=1)
        LGDPanel.objects.create(lgd=self.record, panel=self.child, is_deleted=1)
        response = self.client.post(
            reverse("merge_records"),
            [
                {
                    "g2p_ids": [source.stable_id.stable_id],
                    "final_g2p_id": self.record.stable_id.stable_id,
                }
            ],
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue({self.parent.pk, self.child.pk}.issubset(self.active_ids()))
        source.refresh_from_db()
        self.assertEqual(source.is_deleted, 1)

    def test_add_endpoint_allows_child_only_curator_and_returns_actual_memberships(
        self,
    ):
        curator = User.objects.get(email="user1@test.ac.uk")
        UserPanel.objects.create(user=curator, panel=self.child)
        self.client.force_authenticate(curator)
        response = self.client.post(
            reverse("lgd_panel", kwargs={"stable_id": self.record.stable_id.stable_id}),
            {"name": self.child.name},
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        names = {row["name"] for row in response.data["panels"]}
        self.assertTrue({self.parent.name, self.child.name}.issubset(names))
        self.assertFalse(
            UserPanel.objects.filter(user=curator, panel=self.parent).exists()
        )
        history = LGDPanel.history.filter(
            lgd_id=self.record.pk, panel_id=self.parent.pk
        ).get()
        self.assertEqual(history.history_user_id, curator.pk)

    def test_explicit_unauthorized_parent_is_rejected(self):
        curator = User.objects.get(email="user1@test.ac.uk")
        UserPanel.objects.create(user=curator, panel=self.child)
        self.client.force_authenticate(curator)
        response = self.client.post(
            reverse("lgd_panel", kwargs={"stable_id": self.record.stable_id.stable_id}),
            {"name": self.parent.name},
            format="json",
        )
        self.assertEqual(response.status_code, 403)
        self.assertNotIn(self.parent.pk, self.active_ids())

    def test_removal_endpoint_explains_dependency(self):
        UserPanel.objects.create(user=self.actor, panel=self.parent)
        assign_panels(self.record, [self.child])
        response = self.client.patch(
            reverse(
                "lgd_panel_detail",
                kwargs={
                    "stable_id": self.record.stable_id.stable_id,
                    "panel": self.parent.name,
                },
            )
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn(self.child.name, response.data["error"])

    def test_parent_stats_count_each_record_once(self):
        assign_panels(self.record, [self.child, self.other_child])
        self.assertEqual(
            PanelDetailSerializer().calculate_stats(self.parent)["total_records"], 1
        )

    def test_record_creation_assigns_complete_selection_once(self):
        from gene2phenotype_app.serializers import LocusGenotypeDiseaseSerializer

        for index, selection in enumerate(
            [
                [self.child.description, self.parent.description],
                [self.parent.description, self.child.description],
            ]
        ):
            with self.subTest(selection=selection):
                stable_id = G2PStableID.objects.create(stable_id=f"G2PINHERIT{index}")
                disease = Disease.objects.create(name=f"Panel inheritance test {index}")
                data = {
                    "stable_id": stable_id,
                    "locus": self.record.locus.name,
                    "allelic_requirement": self.record.genotype.value,
                    "confidence": self.record.confidence.value,
                    "panels": selection,
                    "mechanism": self.record.mechanism,
                    "mechanism_support": self.record.mechanism_support,
                }
                record, _ = LocusGenotypeDiseaseSerializer(
                    context={"user": self.actor}
                ).create(
                    data,
                    disease,
                    [
                        {
                            "pmid": Publication.objects.first().pmid,
                            "number_of_families": 1,
                            "consanguinity": "unknown",
                            "ancestry": None,
                            "affected_individuals": 1,
                        }
                    ],
                )
                self.assertEqual(
                    self.active_ids(record), {self.parent.pk, self.child.pk}
                )
                self.assertEqual(LGDPanel.history.filter(lgd_id=record.pk).count(), 2)

    def test_record_panel_visibility_uses_stored_memberships(self):
        from gene2phenotype_app.serializers import LocusGenotypeDiseaseSerializer

        self.child.is_visible = 0
        self.child.save()
        assign_panels(self.record, [self.child])
        public = LocusGenotypeDiseaseSerializer().get_panels(self.record.pk)
        private = LocusGenotypeDiseaseSerializer(
            context={"user": self.actor}
        ).get_panels(self.record.pk)
        self.assertIn(self.parent.name, {row["name"] for row in public})
        self.assertNotIn(self.child.name, {row["name"] for row in public})
        self.assertIn(self.child.name, {row["name"] for row in private})


class PanelMaintenanceTests(PanelFixtureMixin, TestCase):
    def run_command(self, name, *args, **kwargs):
        output = StringIO()
        call_command(name, *args, stdout=output, **kwargs)
        return output.getvalue()

    def test_configuration_dry_run_and_apply_use_ids_and_log_actor(self):
        self.child.parent_panel = None
        self.child.save()
        LGDPanel.objects.create(lgd=self.record, panel=self.child)
        output = self.run_command(
            "set_panel_parent", child_id=self.child.pk, parent_id=self.parent.pk
        )
        self.assertIn("Dry run", output)
        self.child.refresh_from_db()
        self.assertIsNone(self.child.parent_panel_id)
        with TemporaryDirectory() as directory:
            report = Path(directory) / "configuration.jsonl"
            self.run_command(
                "set_panel_parent",
                child_id=self.child.pk,
                parent_id=self.parent.pk,
                apply=True,
                actor_id=self.actor.pk,
                report=str(report),
            )
            entry = json.loads(report.read_text())
            self.assertEqual(entry["actor_id"], self.actor.pk)
            self.assertEqual(entry["parent_id"], self.parent.pk)
        self.child.refresh_from_db()
        self.assertEqual(self.child.parent_panel_id, self.parent.pk)

    def test_configuration_rejects_cycles_missing_ids_and_invalid_actor(self):
        with self.assertRaisesMessage(CommandError, "cycle"):
            self.run_command(
                "set_panel_parent", child_id=self.parent.pk, parent_id=self.child.pk
            )
        with self.assertRaisesMessage(CommandError, "does not exist"):
            self.run_command("set_panel_parent", child_id=-1, parent_id=self.parent.pk)
        with self.assertRaisesMessage(CommandError, "active superuser"):
            self.run_command(
                "set_panel_parent",
                child_id=self.child.pk,
                parent_id=self.parent.pk,
                apply=True,
                actor_id=1,
                report="unused.jsonl",
            )

    def test_apply_requires_actor_and_report(self):
        with self.assertRaisesMessage(CommandError, "requires --actor-id and --report"):
            self.run_command("backfill_panel_memberships", apply=True)

    def test_backfill_restores_parent_preserves_dates_and_is_repeatable(self):
        LGDPanel.objects.create(lgd=self.record, panel=self.child)
        old_parent = LGDPanel.objects.create(
            lgd=self.record, panel=self.parent, is_deleted=1
        )
        review = self.record.date_review
        output = self.run_command("backfill_panel_memberships", batch_size=1)
        self.assertIn("1 ancestor memberships", output)
        old_parent.refresh_from_db()
        self.assertEqual(old_parent.is_deleted, 1)
        self.assertEqual(check_panel_memberships()[0].id, "gene2phenotype_app.E602")
        with TemporaryDirectory() as directory:
            report = Path(directory) / "backfill.jsonl"
            self.run_command(
                "backfill_panel_memberships",
                apply=True,
                actor_id=self.actor.pk,
                report=str(report),
            )
            self.assertEqual(
                json.loads(report.read_text())["restored_panel_ids"], [self.parent.pk]
            )
            self.assertIn(
                "0 records, 0 ancestor memberships",
                self.run_command("backfill_panel_memberships"),
            )
            with self.assertRaisesMessage(CommandError, "Cannot create report"):
                self.run_command(
                    "backfill_panel_memberships",
                    apply=True,
                    actor_id=self.actor.pk,
                    report=str(report),
                )
        self.record.refresh_from_db()
        self.assertEqual(self.record.date_review, review)
        self.assertEqual(check_panel_memberships(), [])

    def test_backfill_creates_missing_parents_and_skips_deleted_children_and_records(
        self,
    ):
        LGDPanel.objects.create(lgd=self.record, panel=self.child)
        deleted_record = LocusGenotypeDisease.objects.get(pk=6)
        LocusGenotypeDisease.objects.filter(pk=deleted_record.pk).update(is_deleted=1)
        LGDPanel.objects.create(lgd=deleted_record, panel=self.child)
        LGDPanel.objects.create(
            lgd=LocusGenotypeDisease.objects.get(pk=4), panel=self.child, is_deleted=1
        )
        self.assertEqual(
            list(missing_parent_memberships()),
            [(self.record.pk, self.record.stable_id.stable_id, [self.parent.pk])],
        )
        with TemporaryDirectory() as directory:
            report = Path(directory) / "backfill.jsonl"
            self.run_command(
                "backfill_panel_memberships",
                apply=True,
                actor_id=self.actor.pk,
                report=str(report),
            )
            self.assertEqual(
                json.loads(report.read_text())["created_panel_ids"], [self.parent.pk]
            )
        self.assertNotIn(self.parent.pk, self.active_ids(deleted_record))

    def test_reparenting_adds_new_ancestors_and_keeps_old_membership(self):
        assign_panels(self.record, [self.child])
        new_parent = Panel.objects.create(
            name="New parent", description="New parent", is_visible=1
        )
        self.child.parent_panel = new_parent
        self.child.clean()
        self.child.save()
        reconcile_panel_memberships(self.record, actor=self.actor)
        self.assertTrue(
            {self.parent.pk, new_parent.pk, self.child.pk}.issubset(self.active_ids())
        )


@skipUnless(connection.vendor == "mysql", "Concurrency requires MySQL row locks")
class PanelConcurrencyTests(PanelFixtureMixin, TransactionTestCase):
    def run_concurrently(self, *operations):
        barrier = Barrier(len(operations))

        def run(operation):
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                operation()
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=len(operations)) as executor:
            results = list(executor.map(run, operations))
        return results

    def test_concurrent_child_assignment_and_parent_removal_preserve_invariant(self):
        assign_panels(self.record, [self.parent])

        def remove():
            try:
                remove_panel(self.record, self.parent)
            except ValidationError:
                pass  # The child may already require this parent.

        self.run_concurrently(lambda: assign_panels(self.record, [self.child]), remove)
        self.assertTrue({self.child.pk, self.parent.pk}.issubset(self.active_ids()))

    def test_concurrent_assignments_do_not_duplicate_memberships(self):
        self.run_concurrently(
            lambda: assign_panels(self.record, [self.child]),
            lambda: assign_panels(self.record, [self.other_child]),
        )
        self.assertEqual(
            LGDPanel.objects.filter(lgd=self.record, panel=self.parent).count(), 1
        )
        self.assertTrue(
            {self.child.pk, self.other_child.pk, self.parent.pk}.issubset(
                self.active_ids()
            )
        )
