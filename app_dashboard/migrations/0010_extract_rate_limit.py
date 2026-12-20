from django.db import migrations, models
from django.db.models.deletion import CASCADE


def restrict_rate_limits(apps, schema_editor):
    if schema_editor.connection.vendor != 'postgresql':
        return
    schema_editor.execute('ALTER TABLE app_dashboard_extractratelimit ENABLE ROW LEVEL SECURITY')
    schema_editor.execute('REVOKE ALL ON TABLE app_dashboard_extractratelimit FROM PUBLIC')
    with schema_editor.connection.cursor() as cursor:
        cursor.execute("SELECT rolname FROM pg_roles WHERE rolname IN ('anon', 'authenticated')")
        roles = [row[0] for row in cursor.fetchall()]
    for role in roles:
        schema_editor.execute(
            f'REVOKE ALL ON TABLE app_dashboard_extractratelimit FROM {schema_editor.quote_name(role)}',
        )


class Migration(migrations.Migration):
    dependencies = [('app_dashboard', '0009_joblinkerror')]

    operations = [
        migrations.CreateModel(
            name='ExtractRateLimit',
            fields=[
                ('domain', models.OneToOneField(
                    on_delete=CASCADE, primary_key=True, related_name='extract_rate_limit',
                    serialize=False, to='app_dashboard.targetdomain',
                )),
                ('retry_at', models.DateTimeField()),
                ('consecutive_responses', models.PositiveSmallIntegerField()),
            ],
        ),
        migrations.AddField(
            model_name='joblinkerror', name='retry_at', field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name='joblinkerror', name='rate_limit_retries',
            field=models.PositiveSmallIntegerField(default=0, db_default=0),
        ),
        migrations.RunPython(restrict_rate_limits, migrations.RunPython.noop),
    ]
