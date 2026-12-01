# Copyright The IETF Trust 2026, All Rights Reserved

from django.db import migrations

STREAM_NAMES = [
    ("editorial", "Editorial", "Editorial"),
    ("iab", "IAB", "Internet Architecture Board (IAB)"),
    ("ietf", "IETF", "Internet Engineering Task Force (IETF)"),
    ("irtf", "IRTF", "Internet Research Task Force (IRTF)"),
    ("ise", "Independent", "Independent Submission"),
    ("legacy", "Legacy", "Legacy"),
]


def forward(apps, schema_editor):
    StreamName = apps.get_model("rpc", "StreamName")
    # Existing databases already have rows fetched from datatracker; keep them.
    for slug, name, desc in STREAM_NAMES:
        StreamName.objects.get_or_create(
            slug=slug, defaults={"name": name, "desc": desc}
        )


def reverse(apps, schema_editor):
    # Rows may predate this migration and be referenced, so they are kept.
    pass


class Migration(migrations.Migration):
    dependencies = [
        ("rpc", "0021_populate_stdlevelnames"),
    ]

    operations = [migrations.RunPython(forward, reverse)]
