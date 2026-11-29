"""Current membership from Learner; historical wellbeing records stay untouched."""
import hashlib
import re
from collections import defaultdict

from django.db import connections
from django.db.models import Q, JSONField
from django.db.models.expressions import RawSQL
from django.db.models.functions import Lower, Trim

from .models import WellbeingSafeguardingMonitoringSystem

SUMMARY_FIELDS = (
    "id", "learner_email", "learner_name", "coach_email", "coach_name", "programme",
    "risk_level", "total_score", "emotional_stress_resilience_score",
    "personal_wellbeing_protective_factors_score", "provider_culture_support_score",
    "safeguarding_vulnerability_score", "trigger_count",
)

# Canonical Learner IDs for the test accounts identified by the user.
EXCLUDED_ACTIVE_LEARNER_IDS = (
    208,   # Mahmoud Fouda
    211,   # Ayman Learner
    248,   # Aya Aya Test
    644,   # PCP L6 Oct 26 (Test)
    647,   # QA learner-launch-20260912232100
    652,   # mahmoud fouda test test
    683,   # ahmed hamamo
    718,   # Aya Khater
    737,   # Employer Test
    738,   # Rewan
    1111,  # Patryk Test Learner
    1112,  # Aryan Test Learner
    1117,  # L4 MRE TEST
    1208,  # C5 Test Learner MCM
    1209,  # C5 Test Learner PR
    1233,  # Rukshana test learner
    1239,  # KBC Android QA - TEST ONLY 20261015
    1240,  # Omar badr Test account
    1241,  # Afaan test learner
    1242,  # Test learner Radwa
    1243,  # Test Med learner
    1250,  # Aya Change group
    1251,  # Aya Test3
    1254,  # Ayman Mohammed
    1255,  # Jamie H (Test)
)

# Keep legacy string entries intact for the tolerant Python parser. Object
# entries need only dates/risk for the dashboard; answers stay in the database.
HISTORY_SUMMARY_SQL = """
    (SELECT coalesce(jsonb_agg(CASE WHEN jsonb_typeof(entry) = 'object'
        THEN jsonb_build_object('submitted_at', entry->'submitted_at',
             'date', entry->'date', 'timestamp', entry->'timestamp',
             'risk_level', entry->'risk_level') ELSE entry END), '[]'::jsonb)
     FROM jsonb_array_elements(CASE WHEN jsonb_typeof(history_json::jsonb) = 'array'
          THEN history_json::jsonb ELSE '[]'::jsonb END) AS entry)
"""


def normalise(value):
    return str(value or "").strip().lower()


def active_roster_filter(coach_email=""):
    """One eligibility rule for counts, lists, reports and learner pickers."""
    excluded_ids = ", ".join(["%s"] * len(EXCLUDED_ACTIVE_LEARNER_IDS))
    sql = f'''lower(trim(programme_status)) = %s
             AND id NOT IN ({excluded_ids})
             AND lower(coalesce(email, '')) NOT LIKE %s
             AND lower(coalesce(email_normalized, '')) NOT LIKE %s'''
    params = ["active", *EXCLUDED_ACTIVE_LEARNER_IDS,
              "%kentbusinesscollege%", "%kentbusinesscollege%"]
    if normalise(coach_email):
        sql += " AND lower(trim(coach_email)) = %s"
        params.append(normalise(coach_email))
    return sql, params


def read_roster(coach_email="", *, learner_email=None, aptem_id=None):
    where, params = active_roster_filter(coach_email)
    identity = []
    if learner_email is not None:
        identity.append("lower(trim(email)) = %s")
        params.append(normalise(learner_email))
    if aptem_id is not None:
        identity.append("aptem_id = %s")
        params.append(aptem_id)
    if identity:
        where += " AND (" + " OR ".join(identity) + ")"
    with connections["learners"].cursor() as cursor:
        cursor.execute(f'''SELECT id, full_name, email, aptem_id, coach_name, coach_email, programme
                           FROM "Learner"."learners" WHERE {where} ORDER BY full_name, id''', params)
        columns = [column[0] for column in cursor.description]
        return [dict(zip(columns, row)) for row in cursor.fetchall()]


def count_active_learners(coach_email=""):
    where, params = active_roster_filter(coach_email)
    with connections["learners"].cursor() as cursor:
        sql = f'''SELECT count(*) FROM "Learner"."learners" WHERE {where}'''
        cursor.execute(sql, params)
        return int(cursor.fetchone()[0])


def merge_monitoring(roster, records):
    by_email = {normalise(row.learner_email): row for row in records if normalise(row.learner_email)}
    by_id = {str(row.id): row for row in records}
    result, seen = [], set()
    for member in roster:
        old = by_email.get(normalise(member["email"])) or by_id.get(str(member["aptem_id"]))
        # Copy the model data, never save an assignment over a historical record.
        values = {field.attname: old.__dict__[field.attname]
                  for field in old._meta.concrete_fields if field.attname in old.__dict__} if old is not None else {}
        if old is not None and "_history_summary" in old.__dict__:
            values["history_json"] = old.__dict__["_history_summary"]
        if old is None:
            values["id"] = -int(hashlib.sha256(str(member["id"]).encode()).hexdigest()[:12], 16)
        if values["id"] in seen:
            continue
        seen.add(values["id"])
        values.update(learner_name=member["full_name"] or values.get("learner_name"),
                      learner_email=member["email"] or values.get("learner_email"),
                      coach_name=member["coach_name"], coach_email=normalise(member["coach_email"]),
                      programme=member["programme"] or values.get("programme"))
        result.append(WellbeingSafeguardingMonitoringSystem(**values))
    return result


def current_monitoring_rows(coach_email="", *, fields=None, compact_history=False):
    roster = read_roster(coach_email)
    emails = {normalise(row["email"]) for row in roster if normalise(row["email"])}
    ids = [row["aptem_id"] for row in roster if row["aptem_id"] is not None]
    qs = (WellbeingSafeguardingMonitoringSystem.objects.using("wellbeing")
                   .annotate(current_email=Lower(Trim("learner_email")))
                   .filter(Q(current_email__in=emails) | Q(id__in=ids)).order_by("id"))
    if fields is not None:
        qs = qs.only(*(set(fields) | {"id", "learner_email"}))
    if compact_history:
        qs = qs.defer("history_json").annotate(
            _history_summary=RawSQL(HISTORY_SUMMARY_SQL, [], output_field=JSONField())
        )
    records = list(qs)
    return merge_monitoring(roster, records)


def current_assignment(learner, *, roster=None):
    email = normalise(learner.learner_email)
    if roster is None:
        roster = read_roster(learner_email=email, aptem_id=learner.id)
    matches = [row for row in roster if email and normalise(row["email"]) == email]
    if not matches:
        matches = [row for row in roster if row["aptem_id"] is not None
                   and str(row["aptem_id"]) == str(learner.id)]
    owners = {normalise(row["coach_email"]) for row in matches}
    if len(owners) != 1:
        return {"coach_name": "", "coach_email": ""}
    return {"coach_name": matches[0]["coach_name"] or "", "coach_email": owners.pop()}


def inclusion_assignment_index():
    """Index current owners, including legacy monitoring IDs used by reports."""
    by_email, by_id = defaultdict(set), defaultdict(set)
    for row in read_roster():
        owner = (normalise(row["coach_email"]), row["coach_name"] or "")
        by_id[f"roster:{row['id']}"].add(owner)
        if normalise(row["email"]):
            by_email[normalise(row["email"])].add(owner)
        if row["aptem_id"] is not None:
            by_id[str(row["aptem_id"])].add(owner)
    records = (WellbeingSafeguardingMonitoringSystem.objects.using("wellbeing")
               .annotate(current_email=Lower(Trim("learner_email")))
               .filter(current_email__in=list(by_email)).values_list("id", "current_email"))
    for record_id, email in records:
        by_id[str(record_id)].update(by_email[email])
    return by_email, by_id


def filter_inclusion_queryset(qs, index, *, manual=False):
    """Limit report reads to active roster identities, including historic emails."""
    by_email, by_id = index
    emails = sorted(by_email)
    learner_ids = [int(key) for key in by_id if str(key).isdigit()]
    qs = qs.annotate(current_learner_email=Lower(Trim("learner_email")),
                     current_academic_email=Lower(Trim("academic_email")))
    identity = (Q(learner_id__in=learner_ids) | Q(current_learner_email__in=emails)
                | Q(current_academic_email__in=emails))
    if emails:
        # The same delimiters used by inclusion_assignment, with escaped emails.
        pattern = r"(^|[,;\s])(" + "|".join(re.escape(email) for email in emails) + r")($|[,;\s])"
        identity |= Q(previous_emails__iregex=pattern)
    if manual:
        roster_ids = [key.split(":", 1)[1] for key in by_id if str(key).startswith("roster:")]
        # An explicit roster ID is authoritative over a ticket's old email.
        identity = Q(roster_learner_id__in=roster_ids) | (Q(roster_learner_id="") & identity)
    return qs.filter(identity)


def inclusion_assignment(report, index):
    by_email, by_id = index
    get = report.get if isinstance(report, dict) else lambda key: getattr(report, key, None)
    candidates = set()
    roster_id = get("roster_learner_id")
    if roster_id:
        # New manual tickets retain the canonical roster identity, even if email changes.
        owners = by_id.get(f"roster:{roster_id}", set())
        emails = {email for email, _ in owners}
        if len(emails) != 1 or not next(iter(emails)):
            return None
        email = next(iter(emails))
        names = sorted(name for _, name in owners if name)
        return {"coach_name": names[0] if names else email, "coach_email": email}
    for field in ("learner_email", "academic_email"):
        candidates = by_email.get(normalise(get(field)), set())
        if candidates:
            break
    if not candidates:
        candidates = by_id.get(str(get("learner_id")), set())
    if not candidates:
        for email in re.split(r"[,;\s]+", str(get("previous_emails") or "")):
            candidates = candidates | by_email.get(normalise(email), set())
    emails = {email for email, _ in candidates}
    if len(emails) != 1 or not next(iter(emails)):
        return None
    email = next(iter(emails))
    name = sorted(name for _, name in candidates if name)
    return {"coach_email": email, "coach_name": name[0] if name else email}
