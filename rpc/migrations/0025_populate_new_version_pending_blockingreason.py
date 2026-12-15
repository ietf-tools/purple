# Copyright The IETF Trust 2026, All Rights Reserved

from django.db import migrations


def forward(apps, schema_editor):
    BlockingReason = apps.get_model("rpc", "BlockingReason")
    BlockingReason.objects.get_or_create(
        slug="label_new_version_pending", defaults={"name": "New Version Pending"}
    )


def reverse(apps, schema_editor):
    BlockingReason = apps.get_model("rpc", "BlockingReason")
    BlockingReason.objects.filter(slug="label_new_version_pending").delete()


class Migration(migrations.Migration):
    dependencies = [
        ("rpc", "0024_release_held_assignments"),
    ]
    operations = [migrations.RunPython(forward, reverse)]
