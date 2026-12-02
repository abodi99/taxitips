"""
Var provkunden kom ifrån, och värvning (fleet/referrals.py).

Bara tillägg: tre nullbara kolumner på `fleet_trial` och två nya tabeller.
En äldre kodversion som skapar ett prov medan den här ligger ute känner inte
till kolumnerna och skriver NULL -- inget går sönder åt något håll.

Skriven för hand: `makemigrations` drar med sig äldre skillnader mellan
modellerna och migrationerna (indexnamn, `customer_kind`) som inte hör hit.
"""

import uuid

from django.db import migrations, models


# Invariant 19, samma mönster som 0028-0031: inga Django-tabeller via PostgREST.
REVOKE_NEW_TABLES = """
do $$
declare
  t text;
  r text;
begin
  foreach r in array array['anon', 'authenticated'] loop
    if not exists (select 1 from pg_roles where rolname = r) then
      continue;
    end if;
    foreach t in array array['fleet_referral_code', 'fleet_referral'] loop
      if to_regclass(format('public.%I', t)) is not null then
        execute format('revoke all on table public.%I from %I', t, r);
      end if;
    end loop;
  end loop;
end $$;
"""


class Migration(migrations.Migration):
    dependencies = [("fleet", "0031_crm_outreach")]

    operations = [
        migrations.AddField(
            model_name="trial",
            name="signup_channel",
            field=models.CharField(
                blank=True, max_length=12, null=True,
                choices=[
                    ("meta", "Facebook eller Instagram"), ("mejl", "Mejl"),
                    ("kollega", "En kollega"), ("appbutik", "App Store eller Google Play"),
                    ("annat", "Annat"),
                ],
            ),
        ),
        migrations.AddField(
            model_name="trial",
            name="signup_detail",
            field=models.TextField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="trial",
            name="referred_by_company_id",
            field=models.UUIDField(blank=True, null=True),
        ),
        migrations.CreateModel(
            name="ReferralCode",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("company_id", models.UUIDField(unique=True)),
                ("code", models.CharField(max_length=6, unique=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
            ],
            options={"db_table": "fleet_referral_code"},
        ),
        migrations.CreateModel(
            name="Referral",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("referrer_company_id", models.UUIDField()),
                ("referee_company_id", models.UUIDField(unique=True)),
                ("referee_user_id", models.UUIDField(blank=True, null=True)),
                ("code", models.CharField(blank=True, default="", max_length=6)),
                ("status", models.CharField(
                    choices=[("rewarded", "Belönad"), ("rejected", "Nekad")], max_length=10,
                )),
                ("reason", models.TextField(blank=True, default="")),
                ("rewarded_at", models.DateTimeField(blank=True, null=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
            ],
            options={
                "db_table": "fleet_referral",
                "indexes": [
                    models.Index(fields=["referrer_company_id", "status"], name="fleet_refer_referre_31fc99_idx"),
                ],
            },
        ),
        migrations.RunSQL(REVOKE_NEW_TABLES, reverse_sql=migrations.RunSQL.noop),
    ]
