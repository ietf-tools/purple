# Copyright The IETF Trust 2026, All Rights Reserved

from django.db import migrations

STD_LEVEL_NAMES = [
    ("bcp", "Best Current Practice"),
    ("ds", "Draft Standard"),
    ("exp", "Experimental"),
    ("hist", "Historic"),
    ("inf", "Informational"),
    ("ps", "Proposed Standard"),
    ("std", "Internet Standard"),
    ("unkn", "Unknown"),
]


def forward(apps, schema_editor):
    StdLevelName = apps.get_model("rpc", "StdLevelName")
    # Existing databases already have rows fetched from datatracker; keep them.
    for slug, name in STD_LEVEL_NAMES:
        StdLevelName.objects.get_or_create(slug=slug, defaults={"name": name})


def reverse(apps, schema_editor):
    # Rows may predate this migration and be referenced, so they are kept.
    pass


class Migration(migrations.Migration):
    dependencies = [
        ("rpc", "0020_notification_repo_event_types"),
    ]

    operations = [migrations.RunPython(forward, reverse)]
