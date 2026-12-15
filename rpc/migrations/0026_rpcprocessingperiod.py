# Copyright The IETF Trust 2026, All Rights Reserved

import django.db.models.deletion
import django.utils.timezone
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("rpc", "0025_populate_new_version_pending_blockingreason"),
    ]

    operations = [
        migrations.CreateModel(
            name="RpcProcessingPeriod",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("started", models.DateTimeField(default=django.utils.timezone.now)),
                ("ended", models.DateTimeField(blank=True, null=True)),
                (
                    "rfc_to_be",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="rpc.rfctobe"
                    ),
                ),
            ],
            options={
                "ordering": ["-started"],
                "constraints": [
                    models.UniqueConstraint(
                        condition=models.Q(("ended__isnull", True)),
                        fields=("rfc_to_be",),
                        name="unique_open_rpc_processing_per_rfc",
                        violation_error_message="RPC processing is already on",
                    )
                ],
            },
        ),
    ]
