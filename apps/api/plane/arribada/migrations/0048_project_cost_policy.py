# Copyright (c) 2026-present Arribada Initiative and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

"""How a project's labour is costed: two defaulted columns, no `RunPython`.

`cost_count_unestimated` (default False) and `cost_spent_basis` (default
"finished") on `arribada_project_schedule`. The first default CHANGES A FIGURE on
deploy, on purpose: a dated work item with no recorded effort stops being costed
from its calendar window, so every project's labour total falls to what somebody
actually estimated or recorded. A lead who wants the old reading turns the switch
on for their project.

A code-only rollback strands nothing: the previous image never reads either
column, and the row keeps every value it had.
"""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("arribada", "0047_mcp_plan_grant"),
        ("db", "0121_alter_estimate_type"),
    ]

    operations = [
        migrations.AddField(
            model_name="projectschedule",
            name="cost_count_unestimated",
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name="projectschedule",
            name="cost_spent_basis",
            field=models.CharField(
                choices=[
                    ("finished", "Finished work"),
                    ("recorded", "Recorded actuals only"),
                ],
                default="finished",
                max_length=16,
            ),
        ),
    ]
