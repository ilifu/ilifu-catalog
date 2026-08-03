"""Flip stored ``'dark'`` themes to ``''`` — "no explicit choice".

Until 0003 the column defaulted to ``'dark'``, so every profile row created
by the signal literally stored that name whether or not its user ever opened
the theme menu — a deliberate pick and the old default are indistinguishable
in the data. The product call, made when the default became ``idia``: rows
saying ``'dark'`` move to the new default, and anyone who really wants the
terminal theme picks it again (one menu click). From 0003 onward
``set_theme`` is the only writer of theme names, so a stored ``'dark'``
once again means a deliberate pick — this migration is safe to run exactly
once, at the boundary, and must not be reused as a general reset.
"""

from django.db import migrations


def unset_dark(apps, schema_editor):
    user_profile = apps.get_model('accounts', 'UserProfile')
    user_profile.objects.filter(theme='dark').update(theme='')


def restore_dark(apps, schema_editor):
    user_profile = apps.get_model('accounts', 'UserProfile')
    user_profile.objects.filter(theme='').update(theme='dark')


class Migration(migrations.Migration):
    dependencies = [
        ('accounts', '0003_userprofile_theme_unset_default'),
    ]

    operations = [
        migrations.RunPython(unset_dark, restore_dark),
    ]
