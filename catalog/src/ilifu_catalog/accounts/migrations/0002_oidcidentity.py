# A separate migration rather than a regenerated `0001_initial`, and the
# distinction is a failure mode, not tidiness. Django records applied
# migrations by `(app_label, name)`, so a database that ran the old
# `0001_initial` (which created `UserProfile` alone) would answer "No
# migrations to apply" to a rewritten one — `accounts_oidcidentity` is never
# created, every OIDC login 500s on the missing relation, and the public
# screens keep working, so nothing announces it. `makemigrations --check`
# cannot catch that either: it compares migration state to the *models*,
# which agree; only the database is behind. The `software` collapse folded
# many migrations into one and was worth a recreate while nothing is
# deployed; this is one additive `CreateModel`, so an ordinary `0002`
# reaches the identical end state on a fresh database while letting every
# existing one migrate cleanly.

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('accounts', '0001_initial'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='OIDCIdentity',
            fields=[
                (
                    'id',
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name='ID'
                    ),
                ),
                ('subject', models.CharField(max_length=255, unique=True)),
                (
                    'user',
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name='oidc_identity',
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                'verbose_name_plural': 'OIDC identities',
            },
        ),
    ]
