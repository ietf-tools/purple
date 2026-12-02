# Copyright The IETF Trust 2026, All Rights Reserved

from django.db import migrations, models
from django.db.models import OuterRef, Subquery


def clear_requested_before_final_review(apps, schema_editor):
    """Clear the request date of pending approvals on documents not in Final Review."""
    FinalApproval = apps.get_model("rpc", "FinalApproval")
    HistoricalAssignment = apps.get_model("rpc", "HistoricalAssignment")
    in_final_review = HistoricalAssignment.objects.filter(
        role__slug="final_review_editor", history_type="+"
    ).values("rfc_to_be_id")
    FinalApproval.objects.filter(
        approved__isnull=True, rfc_to_be__disposition__slug="in_progress"
    ).exclude(rfc_to_be_id__in=in_final_review).update(requested=None)


def restore_requested_from_history(apps, schema_editor):
    FinalApproval = apps.get_model("rpc", "FinalApproval")
    HistoricalFinalApproval = apps.get_model("rpc", "HistoricalFinalApproval")
    last_recorded = (
        HistoricalFinalApproval.objects.filter(
            id=OuterRef("pk"), requested__isnull=False
        )
        .order_by("-history_date")
        .values("requested")[:1]
    )
    FinalApproval.objects.filter(requested__isnull=True).update(
        requested=Subquery(last_recorded)
    )


class Migration(migrations.Migration):
    dependencies = [
        ("rpc", "0020_notification_repo_event_types"),
    ]

    operations = [
        migrations.AlterField(
            model_name="finalapproval",
            name="requested",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AlterField(
            model_name="historicalfinalapproval",
            name="requested",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.RunPython(
            clear_requested_before_final_review, restore_requested_from_history
        ),
    ]
