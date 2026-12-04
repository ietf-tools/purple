# Copyright The IETF Trust 2026, All Rights Reserved

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("rpc", "0021_finalapproval_requested_until_final_review"),
    ]

    operations = [
        migrations.AlterField(
            model_name="historicalrfctobe",
            name="iana_status",
            field=models.CharField(
                blank=True,
                choices=[
                    ("no_actions", "This document has no IANA actions"),
                    ("not_completed", "IANA has not completed actions in draft"),
                    ("completed", "IANA has completed actions in draft"),
                ],
                default="not_completed",
                help_text="Current status of IANA actions for this document",
                max_length=32,
                null=True,
            ),
        ),
        migrations.AlterField(
            model_name="rfctobe",
            name="iana_status",
            field=models.CharField(
                blank=True,
                choices=[
                    ("no_actions", "This document has no IANA actions"),
                    ("not_completed", "IANA has not completed actions in draft"),
                    ("completed", "IANA has completed actions in draft"),
                ],
                default="not_completed",
                help_text="Current status of IANA actions for this document",
                max_length=32,
                null=True,
            ),
        ),
    ]
