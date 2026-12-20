from django.db import migrations, models
from django.db.models.deletion import CASCADE


def restrict_job_link_errors(apps, schema_editor):
    if schema_editor.connection.vendor != 'postgresql':
        return

    schema_editor.execute('ALTER TABLE app_dashboard_joblinkerror ENABLE ROW LEVEL SECURITY')
    schema_editor.execute('REVOKE ALL ON TABLE app_dashboard_joblinkerror FROM PUBLIC')
    with schema_editor.connection.cursor() as cursor:
        cursor.execute("SELECT rolname FROM pg_roles WHERE rolname IN ('anon', 'authenticated')")
        roles = [row[0] for row in cursor.fetchall()]
    for role in roles:
        schema_editor.execute(
            f'REVOKE ALL ON TABLE app_dashboard_joblinkerror FROM {schema_editor.quote_name(role)}',
        )


class Migration(migrations.Migration):
    dependencies = [('app_dashboard', '0008_targetdomain_is_proxy_enabled')]

    operations = [
        migrations.CreateModel(
            name='JobLinkError',
            fields=[
                ('job_link', models.OneToOneField(
                    on_delete=CASCADE, primary_key=True, related_name='extract_error',
                    serialize=False, to='app_dashboard.joblink',
                )),
                ('evidence', models.JSONField()),
            ],
        ),
        migrations.RunPython(restrict_job_link_errors, migrations.RunPython.noop),
    ]
