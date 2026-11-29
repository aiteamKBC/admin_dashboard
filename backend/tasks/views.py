from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.core.files.storage import default_storage
from django.core.files.base import ContentFile

from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status
from rest_framework.parsers import MultiPartParser, FormParser
from rest_framework.permissions import IsAuthenticated, AllowAny
from rest_framework_simplejwt.views import TokenObtainPairView
from .jwt_serializers import EmailOrUsernameTokenObtainPairSerializer

import uuid
import time
import base64
import re
import logging
import threading
import requests

# wellbeing
from datetime import datetime
from rest_framework.decorators import api_view, permission_classes
from django.db import connections, DatabaseError, IntegrityError, transaction
from .current_caseload import (
    current_monitoring_rows, current_assignment, SUMMARY_FIELDS,
    inclusion_assignment_index, inclusion_assignment, filter_inclusion_queryset,
    read_roster, count_active_learners, active_roster_filter,
)
from django.db.models import Case, IntegerField, JSONField, Q, Value, When
from django.db.models.expressions import RawSQL
from django.db.models.functions import Lower, Trim

# to read the json 
import json
from collections import Counter

from .models import SafeguardingWellbeingAutomation, WellbeingSafeguardingMonitoringSystem, CoachData, SupportTicket, LearnerInclusivenessReport, SafeguardingQuestion, Coach, MicrosoftOAuthState, MicrosoftConnection
from .serializers import CoachTaskCreateSerializer, CoachTaskUpdateSerializer, InclusionTicketCreateSerializer
from .models import InclusionTicket

import os
import traceback
from django.conf import settings
from django.core.files.storage import FileSystemStorage

from django.utils.text import get_valid_filename

logger = logging.getLogger(__name__)

class EmailOrUsernameTokenObtainPairView(TokenObtainPairView):
    serializer_class = EmailOrUsernameTokenObtainPairSerializer

def _ensure_list(value):
    return value if isinstance(value, list) else []


def _is_activity_note(note):
    return isinstance(note, dict) and (note.get("type") or "").strip().lower() == "activity"


def _ticket_case_note_count(notes):
    return sum(1 for note in _ensure_list(notes) if not _is_activity_note(note))


def _format_activity_value(value):
    value = (value or "").strip()
    if not value:
        return "Unset"
    return value.replace("_", " ").title()


def _ticket_risk_from_urgency(urgency):
    urgency = (urgency or "").strip().lower()
    if urgency in {"urgent", "high"}:
        return "red"
    if urgency in {"medium", "moderate"}:
        return "amber"
    return "green"


def _request_actor_label(request):
    first = (getattr(request.user, "first_name", "") or "").strip()
    last = (getattr(request.user, "last_name", "") or "").strip()
    full_name = f"{first} {last}".strip()
    return (
        full_name
        or (getattr(request.user, "email", "") or "").strip()
        or (getattr(request.user, "username", "") or "").strip()
        or "System"
    )


def _append_ticket_activity_notes(ticket, messages, actor):
    messages = [message for message in messages if message]
    if not messages:
        return False

    notes = _ensure_list(ticket.notes).copy()
    created_at = timezone.now().isoformat()
    for message in messages:
        notes.append({
            "id": uuid.uuid4().hex,
            "type": "activity",
            "note": message,
            "created_by": actor,
            "created_at": created_at,
        })
    ticket.notes = notes
    return True


def _normalize_tasks(raw_tasks):
    tasks = []
    for t in _ensure_list(raw_tasks):
        if isinstance(t, dict):
            tasks.append(t)
        else:
            tasks.append({
                "id": uuid.uuid4().hex,
                "text": str(t),
                "done": False,
                "created_at": "",
                "updated_at": "",
            })
    return tasks


def _guard_coach_scope(request, coach_id: str):
    """
    QA: allowed for any coach_id
    Coach: only allowed if request.user.profile.coach_id == coach_id
    """
    user = getattr(request, "user", None)
    if not user or not user.is_authenticated:
        return Response({"detail": "Unauthorized"}, status=status.HTTP_401_UNAUTHORIZED)

    profile = getattr(user, "profile", None)
    if not profile:
        return Response({"detail": "User profile not found"}, status=status.HTTP_403_FORBIDDEN)

    role = getattr(profile, "role", None)

    if role == "qa":
        return None  # allowed for any coach

    if role == "coach":
        my_id = getattr(profile, "coach_id", None)
        if str(my_id) != str(coach_id):
            return Response({"detail": "Forbidden"}, status=status.HTTP_403_FORBIDDEN)
        return None  # allowed

    return Response({"detail": "Forbidden"}, status=status.HTTP_403_FORBIDDEN)


class CoachTasksView(APIView):
    """
    GET  /tasks-api/coaches/<coach_id>/tasks
    POST /tasks-api/coaches/<coach_id>/tasks
         body: { "text": "...", "evidence": {...} }   (evidence optional)
    """
    permission_classes = [IsAuthenticated]

    def get(self, request, coach_id: str):
        guard = _guard_coach_scope(request, coach_id)
        if guard:
            return guard

        coach = get_object_or_404(CoachData, case_owner_id=coach_id)

        tasks = _normalize_tasks(coach.tasks)
        tasks_sorted = sorted(tasks, key=lambda t: t.get("created_at") or "", reverse=True)

        return Response(tasks_sorted, status=status.HTTP_200_OK)

    def post(self, request, coach_id: str):
        guard = _guard_coach_scope(request, coach_id)
        if guard:
            return guard

        coach = get_object_or_404(CoachData, case_owner_id=coach_id)

        s = CoachTaskCreateSerializer(data=request.data)
        s.is_valid(raise_exception=True)

        now_iso = timezone.now().isoformat()

        new_task = {
            "id": uuid.uuid4().hex,
            "text": s.validated_data["text"],
            "done": False,
            "created_at": now_iso,
            "updated_at": now_iso,
        }

        # evidence optional
        evidence = s.validated_data.get("evidence", None)
        if evidence is not None:
            new_task["evidence"] = evidence

        tasks = _normalize_tasks(coach.tasks)
        tasks.insert(0, new_task)

        coach.tasks = tasks
        coach.save(update_fields=["tasks"])

        return Response(new_task, status=status.HTTP_201_CREATED)


class CoachTaskDetailView(APIView):
    """
    PATCH  /tasks-api/coaches/<coach_id>/tasks/<task_id>
           body: { "text"?: "...", "done"?: true/false, "evidence"?: {...} }
    DELETE /tasks-api/coaches/<coach_id>/tasks/<task_id>
    """
    permission_classes = [IsAuthenticated]

    def patch(self, request, coach_id: str, task_id: str):
        guard = _guard_coach_scope(request, coach_id)
        if guard:
            return guard

        coach = get_object_or_404(CoachData, case_owner_id=coach_id)
        tasks = _normalize_tasks(coach.tasks)

        idx = next((i for i, t in enumerate(tasks) if str(t.get("id")) == str(task_id)), None)
        if idx is None:
            return Response({"detail": "Task not found"}, status=status.HTTP_404_NOT_FOUND)

        s = CoachTaskUpdateSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        data = s.validated_data

        task = tasks[idx]

        if "text" in data:
            task["text"] = data["text"]
        if "done" in data:
            task["done"] = data["done"]

        # allow updating evidence if provided
        if "evidence" in data:
            task["evidence"] = data["evidence"]

        task["updated_at"] = timezone.now().isoformat()

        tasks[idx] = task
        coach.tasks = tasks
        coach.save(update_fields=["tasks"])

        return Response(task, status=status.HTTP_200_OK)

    def delete(self, request, coach_id: str, task_id: str):
        guard = _guard_coach_scope(request, coach_id)
        if guard:
            return guard

        coach = get_object_or_404(CoachData, case_owner_id=coach_id)
        tasks = _normalize_tasks(coach.tasks)

        new_tasks = [t for t in tasks if str(t.get("id")) != str(task_id)]
        if len(new_tasks) == len(tasks):
            return Response({"detail": "Task not found"}, status=status.HTTP_404_NOT_FOUND)

        coach.tasks = new_tasks
        coach.save(update_fields=["tasks"])

        return Response(status=status.HTTP_204_NO_CONTENT)


ALLOWED_EVIDENCE_TYPES = {
    "image/jpeg", "image/png", "image/gif", "image/webp",
    "application/pdf",
    "application/msword",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.ms-excel",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.ms-powerpoint",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "text/plain", "text/csv",
}
DB_PREVIEW_MAX_BYTES = 8 * 1024 * 1024
DB_PREVIEW_TYPES = {
    "image/jpeg", "image/png", "image/gif", "image/webp",
    "application/pdf",
    "text/plain", "text/csv",
}

def build_evidence_data_url(file_path, content_type, file_size):
    if content_type not in DB_PREVIEW_TYPES or not file_path or file_size > DB_PREVIEW_MAX_BYTES:
        return ""
    try:
        with open(file_path, "rb") as fh:
            encoded = base64.b64encode(fh.read()).decode("ascii")
        return f"data:{content_type};base64,{encoded}"
    except Exception:
        return ""

class EvidenceUploadView(APIView):
    """
    POST /tasks-api/evidence/upload
    FormData:
      - file: image or document
    Returns:
      {
        "url": "/media/evidence/....png",
        "absolute_url": "http://127.0.0.1:5055/media/evidence/....png",
        "path": "evidence/....png"
      }
    """
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request):
        try:
            f = request.FILES.get("file")
            if not f:
                return Response({"detail": "file is required"}, status=status.HTTP_400_BAD_REQUEST)

            content_type = str(getattr(f, "content_type", "") or "")
            if content_type not in ALLOWED_EVIDENCE_TYPES:
                return Response(
                    {"detail": "File type not allowed. Supported: images, PDF, Word, Excel, PowerPoint, CSV, TXT."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            # Ensure media root and evidence subdir exist
            evidence_dir = os.path.join(str(settings.MEDIA_ROOT), "evidence")
            try:
                os.makedirs(evidence_dir, exist_ok=True)
            except PermissionError as perm_err:
                return Response(
                    {
                        "detail": "Server storage not writable. Please contact the administrator.",
                        "hint": f"Run: sudo mkdir -p {evidence_dir} && sudo chown -R <web-user>:<web-user> {settings.MEDIA_ROOT}",
                        "error": str(perm_err),
                    },
                    status=status.HTTP_500_INTERNAL_SERVER_ERROR,
                )

            # Safe filename
            original = get_valid_filename(os.path.basename(getattr(f, "name", "upload")))
            unique_name = f"{uuid.uuid4().hex}_{original}"
            relative_path = os.path.join("evidence", unique_name).replace("\\", "/")

            fs = FileSystemStorage(location=settings.MEDIA_ROOT, base_url=settings.MEDIA_URL)

            # Save as stream (no f.read())
            saved_path = fs.save(relative_path, f)

            url = fs.url(saved_path)  # "/media/evidence/..."
            absolute_url = request.build_absolute_uri(url)
            saved_full_path = os.path.join(str(settings.MEDIA_ROOT), saved_path)
            file_size = getattr(f, "size", 0) or 0
            data_url = build_evidence_data_url(saved_full_path, content_type, file_size)

            return Response(
                {
                    "url": url,
                    "absolute_url": absolute_url,
                    "path": saved_path,
                    "file_name": original,
                    "mime_type": content_type,
                    "size": file_size,
                    "data_url": data_url,
                    "stored_in_db": bool(data_url),
                },
                status=status.HTTP_201_CREATED
            )

        except Exception as e:
            # HTML error page
            return Response(
                {
                    "detail": "Upload failed",
                    "error": str(e),
                },
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )


class TicketFileUploadView(APIView):
    """
    POST /tasks-api/tickets/<ticket_id>/upload-file/
    Learner-facing. Validates X-API-Key header.
    FormData: file (image or document)
    Saves to media/tickets/<ticket_id>/ and appends entry to ticket evidence JSON.
    """
    permission_classes = [AllowAny]
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request, ticket_id):
        api_key = request.headers.get("X-API-Key", "").strip()
        expected = (os.getenv("API_KEY") or "").strip()
        if not api_key or api_key != expected:
            return Response({"detail": "Forbidden"}, status=status.HTTP_403_FORBIDDEN)

        f = request.FILES.get("file")
        if not f:
            return Response({"detail": "file is required"}, status=status.HTTP_400_BAD_REQUEST)

        content_type = str(getattr(f, "content_type", "") or "")
        if content_type not in ALLOWED_EVIDENCE_TYPES:
            return Response({"detail": "File type not allowed."}, status=status.HTTP_400_BAD_REQUEST)

        ticket = SupportTicket.objects.using("wellbeing").filter(id=ticket_id).first()
        if not ticket:
            return Response({"detail": "Ticket not found"}, status=status.HTTP_404_NOT_FOUND)

        try:
            ticket_dir = os.path.join(str(settings.MEDIA_ROOT), "tickets", str(ticket_id))
            os.makedirs(ticket_dir, exist_ok=True)

            original_name = get_valid_filename(os.path.basename(getattr(f, "name", "upload")))
            ext = os.path.splitext(original_name)[1]
            stored_name = f"{uuid.uuid4().hex}{ext}"
            relative_path = os.path.join("tickets", str(ticket_id), stored_name).replace("\\", "/")

            fs = FileSystemStorage(location=settings.MEDIA_ROOT, base_url=settings.MEDIA_URL)
            saved_path = fs.save(relative_path, f)
            file_url = fs.url(saved_path)
            file_size = f.size if hasattr(f, "size") else 0
            saved_full_path = os.path.join(str(settings.MEDIA_ROOT), saved_path)
            data_url = build_evidence_data_url(saved_full_path, content_type, file_size)

            evidence_entry = {
                "id": uuid.uuid4().hex,
                "url": file_url,
                "file_url": file_url,
                "filename": stored_name,
                "file_name": original_name,
                "original_name": original_name,
                "mime_type": content_type,
                "size": file_size,
                "data_url": data_url,
                "uploaded_by": "learner",
                "created_at": timezone.now().isoformat(),
            }

            evidence_list = _ensure_list(ticket.evidence)
            evidence_list.append(evidence_entry)
            ticket.evidence = evidence_list
            ticket.updated_at = timezone.now()
            ticket.save(update_fields=["evidence", "updated_at"])
            _clear_wellbeing_runtime_caches()

            return Response(evidence_entry, status=status.HTTP_201_CREATED)

        except Exception as e:
            return Response({"detail": "Upload failed", "error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


# maping for wellbeing 
def map_urgency_to_priority(value):
    value = (value or "").strip().lower()

    if value in ["critical", "urgent"]:
        return "urgent"
    if value in ["high"]:
        return "high"
    if value in ["medium", "moderate"]:
        return "medium"
    return "low"


def map_urgency_to_risk(value, safeguarding_flag=False):
    value = (value or "").strip().lower()

    if safeguarding_flag or value in ["critical", "urgent"]:
        return "red"
    if value in ["high", "medium", "moderate"]:
        return "amber"
    return "green"


CLOSED_TICKET_STATUSES = {"closed", "outcome recorded"}

HIDDEN_COACH_OPTION_LABELS = {
    "admin", "admin rewan", "coach demo", "omar ham", "marwa mahmoud",
    "default owner", "demo admin", "enrolment team", "test coach",
    "test curriculum", "qa learner launch coach",
}


def is_active_ticket_status(value):
    value = (value or "").strip().lower()
    return value not in CLOSED_TICKET_STATUSES


def _learner_coach_snapshot(learner):
    return current_assignment(learner)


def _normalise_ticket_learner_id(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _coach_snapshot_label(name, email):
    name = (name or "").strip()
    email = (email or "").strip().lower()
    if name and email:
        return f"{name} ({email})"
    return name or email or "Unassigned"


def _coach_change_note(old_name, old_email, new_name, new_email):
    old_label = _coach_snapshot_label(old_name, old_email)
    new_label = _coach_snapshot_label(new_name, new_email)
    return f"Coach changed from {old_label} to {new_label} based on current learner data."


def _aptem_coach_snapshots_by_learner_ids(learner_ids):
    ids = sorted({
        learner_id
        for learner_id in (_normalise_ticket_learner_id(value) for value in learner_ids)
        if learner_id is not None
    })
    if not ids:
        return {}

    placeholders = ", ".join(["%s"] * len(ids))
    try:
        with connections["default"].cursor() as cursor:
            cursor.execute(
                f'''
                    select distinct on ("ID")
                        "ID",
                        coalesce(nullif(trim("OwnerName"), ''), '') as coach_name,
                        lower(trim(coalesce("OwnerEmail", ''))) as coach_email
                    from public.kbc_users_data
                    where "ID" in ({placeholders})
                    order by "ID", case when "Program-Status" = %s then 0 else 1 end
                ''',
                [*ids, "Active"],
            )
            rows = cursor.fetchall()
    except Exception:
        return {}

    snapshots = {}
    for learner_id, coach_name, coach_email in rows:
        normalised_id = _normalise_ticket_learner_id(learner_id)
        if normalised_id is None:
            continue
        snapshots[normalised_id] = {
            "coach_name": (coach_name or "").strip(),
            "coach_email": (coach_email or "").strip().lower(),
        }
    return snapshots


def sync_support_ticket_coach_snapshots(ticket_qs=None, actor="System"):
    qs = ticket_qs if ticket_qs is not None else SupportTicket.objects.using("wellbeing").all()
    tickets = list(qs.only("id", "wellbeing_record_id", "email", "coach_name", "coach_email", "notes"))
    if not tickets:
        return 0

    learner_ids = [
        _normalise_ticket_learner_id(getattr(ticket, "wellbeing_record_id", None))
        for ticket in tickets
    ]
    aptem_snapshots = _aptem_coach_snapshots_by_learner_ids(learner_ids)

    missing_ids = [
        learner_id for learner_id in learner_ids
        if learner_id is not None and learner_id not in aptem_snapshots
    ]
    ticket_emails = [
        (getattr(ticket, "email", "") or "").strip()
        for ticket in tickets
        if (getattr(ticket, "email", "") or "").strip()
    ]

    monitoring_filter = Q()
    if missing_ids:
        monitoring_filter |= Q(id__in=missing_ids)
    email_values = _email_lookup_values(ticket_emails)
    if email_values:
        monitoring_filter |= Q(learner_email__in=email_values)

    monitoring_records = (
        list(
            WellbeingSafeguardingMonitoringSystem.objects.using("wellbeing")
            .only("id", "learner_email", "coach_name", "coach_email")
            .filter(monitoring_filter)
        )
        if monitoring_filter
        else []
    )
    monitoring_by_id = {getattr(row, "id", None): row for row in monitoring_records}
    monitoring_by_email = {}
    for row in monitoring_records:
        email = (getattr(row, "learner_email", "") or "").strip().lower()
        if email and email not in monitoring_by_email:
            monitoring_by_email[email] = row

    updated = 0
    for ticket in tickets:
        learner_id = _normalise_ticket_learner_id(getattr(ticket, "wellbeing_record_id", None))
        snapshot = aptem_snapshots.get(learner_id) if learner_id is not None else None

        if not snapshot:
            learner = monitoring_by_id.get(learner_id)
            if not learner:
                learner = monitoring_by_email.get((getattr(ticket, "email", "") or "").strip().lower())
            if learner:
                snapshot = _learner_coach_snapshot(learner)

        if not snapshot or not snapshot.get("coach_email"):
            continue

        old_name = (getattr(ticket, "coach_name", "") or "").strip()
        old_email = (getattr(ticket, "coach_email", "") or "").strip().lower()
        new_name = (snapshot.get("coach_name") or "").strip()
        new_email = (snapshot.get("coach_email") or "").strip().lower()

        update_fields = []
        if new_name != old_name:
            ticket.coach_name = new_name
            update_fields.append("coach_name")
        if new_email != old_email:
            ticket.coach_email = new_email
            update_fields.append("coach_email")

        if not update_fields:
            continue

        had_previous_coach = bool(old_name or old_email)
        coach_identity_changed = (
            (old_email and new_email and old_email != new_email)
            or (not old_email and not new_email and old_name and new_name and old_name != new_name)
        )
        if had_previous_coach and coach_identity_changed:
            if _append_ticket_activity_notes(
                ticket,
                [_coach_change_note(old_name, old_email, new_name, new_email)],
                actor,
            ):
                update_fields.append("notes")

        ticket.save(using="wellbeing", update_fields=update_fields)
        updated += 1

    if updated:
        _clear_wellbeing_runtime_caches()
    return updated


def _inclusion_report_email_values(report):
    emails = [
        (getattr(report, "learner_email", "") or "").strip(),
        (getattr(report, "academic_email", "") or "").strip(),
    ]
    previous = (getattr(report, "previous_emails", "") or "").strip()
    if previous:
        emails.extend(re.split(r"[,;\s]+", previous))
    return _email_lookup_values(emails)


def _append_inclusion_activity_notes(report, messages, actor):
    messages = [message for message in messages if message]
    if not messages:
        return False

    notes = _ensure_list(report.notes).copy()
    created_at = timezone.now().isoformat()
    for message in messages:
        notes.append({
            "id": uuid.uuid4().hex,
            "type": "activity",
            "note": message,
            "created_by": actor,
            "created_at": created_at,
        })
    report.notes = notes
    return True


def sync_inclusion_report_coach_snapshots(report_qs=None, actor="System"):
    qs = report_qs if report_qs is not None else LearnerInclusivenessReport.objects.using("wellbeing").all()
    reports = list(qs.only(
        "id",
        "learner_id",
        "learner_email",
        "academic_email",
        "previous_emails",
        "coach_name",
        "coach_email",
        "notes",
    ))
    if not reports:
        return 0

    learner_ids = [
        _normalise_ticket_learner_id(getattr(report, "learner_id", None))
        for report in reports
    ]
    aptem_snapshots = _aptem_coach_snapshots_by_learner_ids(learner_ids)

    missing_ids = [
        learner_id for learner_id in learner_ids
        if learner_id is not None and learner_id not in aptem_snapshots
    ]
    all_emails = []
    for report in reports:
        all_emails.extend(_inclusion_report_email_values(report))

    monitoring_filter = Q()
    if missing_ids:
        monitoring_filter |= Q(id__in=missing_ids)
    email_values = _email_lookup_values(all_emails)
    if email_values:
        monitoring_filter |= Q(learner_email__in=email_values)

    monitoring_records = (
        list(
            WellbeingSafeguardingMonitoringSystem.objects.using("wellbeing")
            .only("id", "learner_email", "coach_name", "coach_email")
            .filter(monitoring_filter)
        )
        if monitoring_filter
        else []
    )
    monitoring_by_id = {getattr(row, "id", None): row for row in monitoring_records}
    monitoring_by_email = {}
    for row in monitoring_records:
        email = (getattr(row, "learner_email", "") or "").strip().lower()
        if email and email not in monitoring_by_email:
            monitoring_by_email[email] = row

    updated = 0
    for report in reports:
        learner_id = _normalise_ticket_learner_id(getattr(report, "learner_id", None))
        snapshot = aptem_snapshots.get(learner_id) if learner_id is not None else None

        if not snapshot:
            learner = monitoring_by_id.get(learner_id)
            if not learner:
                for email in _inclusion_report_email_values(report):
                    learner = monitoring_by_email.get(email.strip().lower())
                    if learner:
                        break
            if learner:
                snapshot = _learner_coach_snapshot(learner)

        if not snapshot or not snapshot.get("coach_email"):
            continue

        old_name = (getattr(report, "coach_name", "") or "").strip()
        old_email = (getattr(report, "coach_email", "") or "").strip().lower()
        new_name = (snapshot.get("coach_name") or "").strip()
        new_email = (snapshot.get("coach_email") or "").strip().lower()

        update_fields = []
        if new_name != old_name:
            report.coach_name = new_name
            update_fields.append("coach_name")
        if new_email != old_email:
            report.coach_email = new_email
            update_fields.append("coach_email")

        if not update_fields:
            continue

        had_previous_coach = bool(old_name or old_email)
        coach_identity_changed = (
            (old_email and new_email and old_email != new_email)
            or (not old_email and not new_email and old_name and new_name and old_name != new_name)
        )
        if had_previous_coach and coach_identity_changed:
            if _append_inclusion_activity_notes(
                report,
                [_coach_change_note(old_name, old_email, new_name, new_email)],
                actor,
            ):
                update_fields.append("notes")

        report.save(using="wellbeing", update_fields=update_fields)
        updated += 1

    if updated:
        _clear_onboarding_reports_cache()
    return updated


def _legacy_ticket_learner_filter(coach_email):
    learner_qs = WellbeingSafeguardingMonitoringSystem.objects.using("wellbeing").filter(
        coach_email__iexact=coach_email
    )
    learner_ids = list(learner_qs.values_list("id", flat=True))
    learner_emails = [
        (email or "").strip()
        for email in learner_qs.values_list("learner_email", flat=True)
        if (email or "").strip()
    ]

    ticket_filter = Q()
    if learner_ids:
        ticket_filter |= Q(wellbeing_record_id__in=learner_ids)
    learner_email_values = _email_lookup_values(learner_emails)
    if learner_email_values:
        ticket_filter |= Q(email__in=learner_email_values)
    return ticket_filter


def _support_ticket_coach_filter(coach_email):
    coach_email = (coach_email or "").strip().lower()
    learners = current_monitoring_rows(coach_email, fields=("id", "learner_email"))
    ids = [row.id for row in learners if row.id > 0]
    emails = [(row.learner_email or "").strip().lower() for row in learners if row.learner_email]
    email_ticket_ids = SupportTicket.objects.using("wellbeing").annotate(
        current_email=Lower(Trim("email"))
    ).filter(current_email__in=emails).values("pk")
    return Q(wellbeing_record_id__in=ids) | Q(pk__in=email_ticket_ids)


def safe_date(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).date().isoformat()
    except Exception:
        return None

# helper to read the json
def parse_json_field(value, default=None):
    if value is None:
        return default if default is not None else {}

    if isinstance(value, (dict, list)):
        return value

    if isinstance(value, str):
        value = value.strip()
        if not value:
            return default if default is not None else {}
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return default if default is not None else {}

    return default if default is not None else {}

def _title_from_email_part(value: str) -> str:
    return " ".join(part.capitalize() for part in value.replace("-", " ").replace("_", " ").split())

def _coach_label_from_name_and_email(name: str, email: str, duplicate_name: bool) -> str:
    base_name = (name or "").strip()
    local = (email or "").split("@")[0].strip().lower()

    parts = [p for p in local.replace("_", ".").split(".") if p]

    if not base_name:
        if len(parts) >= 2:
            return f"{_title_from_email_part(parts[0])} {_title_from_email_part(parts[1])}"
        if len(parts) == 1:
            return _title_from_email_part(parts[0])
        return email

    if not duplicate_name:
        return base_name

    if len(parts) >= 2:
        first_part = _title_from_email_part(parts[0])
        second_part = _title_from_email_part(parts[1])

        # لو الاسم الأساسي مجرد first name زي Omar
        if base_name.strip().lower() == first_part.strip().lower():
            return f"{base_name} {second_part}"

        # fallback
        return f"{base_name} ({second_part})"

    if len(parts) == 1 and parts[0].lower() != base_name.lower():
        return f"{base_name} ({_title_from_email_part(parts[0])})"

    return f"{base_name} ({email})"


def _title_from_local_part(value: str) -> str:
    value = (value or "").strip().lower()
    if not value:
        return ""

    parts = [p for p in value.replace("-", ".").replace("_", ".").split(".") if p]
    return " ".join(part.capitalize() for part in parts)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def coach_options(request):
    rows = []
    try:
        active_where, active_params = active_roster_filter()
        with connections["learners"].cursor() as cursor:
            cursor.execute(
                f'''
                    select
                        coalesce(min(nullif(trim(coach_name), '')), '') as coach_name,
                        lower(trim(coach_email)) as coach_email
                    from "Learner"."learners"
                    where {active_where} and coach_email is not null
                      and trim(coach_email) <> ''
                    group by lower(trim(coach_email))
                ''', active_params,
            )
            rows = [
                {"coach_name": row[0] or "", "coach_email": row[1] or ""}
                for row in cursor.fetchall()
            ]
    except Exception:
        return Response({"detail": "Coach options are temporarily unavailable."}, status=503)

    cleaned_rows = []
    seen_emails = set()

    for row in rows:
        email = (row.get("coach_email") or "").strip().lower()
        name = (row.get("coach_name") or "").strip()

        if not email:
            continue

        if email in seen_emails:
            continue

        seen_emails.add(email)

        cleaned_rows.append({
            "coach_name": name,
            "coach_email": email,
        })

    data = []
    for item in cleaned_rows:
        email = item["coach_email"]
        name = item["coach_name"]

        local = email.split("@")[0].strip().lower()
        email_label = _title_from_local_part(local)

        # الأفضل نستخدم الاسم المشتق من الإيميل لأنه أوضح وأدق في حال الداتا فيها أسماء غلط
        label = name or email_label or email
        normalized_options = {
            (label or "").strip().lower(),
            (name or "").strip().lower(),
            local.replace(".", " ").replace("_", " ").replace("-", " ").strip(),
        }
        if {" ".join(value.split()) for value in normalized_options} & HIDDEN_COACH_OPTION_LABELS:
            continue

        data.append({
            "value": email,
            "label": label,
        })

    data.sort(key=lambda item: (item.get("label") or item.get("value") or "").lower())
    response = Response(data)
    response["Cache-Control"] = "no-store"
    return response

def safe_int(value, default=0):
    try:
        if value is None or value == "":
            return default
        return int(float(value))
    except Exception:
        return default


def empty_coach_wellbeing_response():
    return {
        "summary": {
            "caseload": 0,
            "activeLearners": 0,
            "atRisk": 0,
            "nonResponders": 0,
            "openTickets": 0,
        },
        "learners": [],
        "trends": [],
        "followUps": [],
        "suggestedActions": [],
    }


def extract_learner_id(*sources):
    possible_keys = [
        "learnerId",
        "learner_id",
        "studentId",
        "student_id",
        "id",
    ]

    for source in sources:
        if not isinstance(source, dict):
            continue

        for key in possible_keys:
            value = source.get(key)
            if value is None:
                continue

            value_str = str(value).strip()
            if value_str:
                return value_str

    return None

def safe_dt_iso(value):
    if not value:
        return None
    try:
        return value.isoformat()
    except Exception:
        return str(value)


def _email_lookup_values(emails):
    values = set()
    for email in emails or []:
        cleaned = (email or "").strip()
        if not cleaned:
            continue
        values.add(cleaned)
        values.add(cleaned.lower())
    return sorted(values)


def map_db_risk_level(db_value):
    """Maps DB risk_level (High/Medium/Low) to frontend RiskLevel (red/amber/green)."""
    v = (db_value or "").strip().lower()
    if v in {"red", "amber", "green"}:
        return v
    if v == "high":
        return "red"
    if v == "medium":
        return "amber"
    if v == "low":
        return "green"
    return None


def derive_frontend_risk_level(total_score, safeguarding_score, trigger_count):
    total = _number_or_none(total_score) or 0
    safeguarding = _number_or_none(safeguarding_score) or 0
    triggers = int(trigger_count or 0)
    max_score = max(total, safeguarding)

    if triggers >= 5 or max_score >= 8:
        return "red"
    if triggers >= 1 or max_score >= 6:
        return "amber"
    return "green"


def monitoring_record_risk_level(learner):
    total_score = getattr(learner, "total_score", None)
    wellbeing_score = getattr(learner, "emotional_stress_resilience_score", None)
    engagement_score = getattr(learner, "personal_wellbeing_protective_factors_score", None)
    provider_support_score = getattr(learner, "provider_culture_support_score", None)
    safeguarding_score = getattr(learner, "safeguarding_vulnerability_score", None)
    trigger_count = getattr(learner, "trigger_count", None) or 0

    has_score_data = any(
        value is not None
        for value in [
            total_score,
            wellbeing_score,
            engagement_score,
            provider_support_score,
            safeguarding_score,
        ]
    ) or trigger_count > 0

    if has_score_data:
        return derive_frontend_risk_level(total_score, safeguarding_score, trigger_count)

    return map_db_risk_level(getattr(learner, "risk_level", None))


def derive_ticket_urgency(total_score, safeguarding_score, trigger_count):
    total = _number_or_none(total_score) or 0
    safeguarding = _number_or_none(safeguarding_score) or 0
    triggers = int(trigger_count or 0)
    max_score = max(total, safeguarding)

    if triggers >= 8 or max_score >= 8:
        return "urgent"
    if triggers >= 5:
        return "high"
    if triggers >= 1 or max_score >= 6:
        return "medium"
    return "low"


def risk_label_from_frontend(value):
    if value == "red":
        return "High"
    if value == "amber":
        return "Medium"
    return "Low"


MANUAL_URGENCY_OVERRIDE_RE = re.compile(
    r"<!--\s*kbc_manual_urgency\s*:\s*(low|medium|high|urgent)\s*-->",
    re.IGNORECASE,
)
RISK_CHANGE_NOTE_RE = re.compile(
    r"\brisk\s+(?:level\s+)?changed\s+(?:from\s+(?:red|amber|green|high|medium|moderate|low)\s+)?to\s+(red|amber|green|high|medium|moderate|low)\b",
    re.IGNORECASE,
)


def _extract_manual_urgency_override(details):
    match = MANUAL_URGENCY_OVERRIDE_RE.search(str(details or ""))
    return match.group(1).lower() if match else None


def _strip_manual_urgency_override(details):
    return MANUAL_URGENCY_OVERRIDE_RE.sub("", str(details or "")).strip()


def _details_with_manual_urgency_override(details, urgency):
    clean_details = _strip_manual_urgency_override(details)
    clean_urgency = (urgency or "").strip().lower()
    if clean_urgency not in {"low", "medium", "high", "urgent"}:
        return clean_details
    return f"{clean_details}\n<!-- kbc_manual_urgency:{clean_urgency} -->".strip()


def _risk_label_from_urgency(urgency):
    urgency = (urgency or "").strip().lower()
    if urgency in {"urgent", "high"}:
        return "High"
    if urgency in {"medium", "moderate"}:
        return "Medium"
    return "Low"


def _support_ticket_risk_change_from_notes(notes):
    entries = parse_json_field(notes, [])
    if isinstance(entries, dict):
        entries = [entries]
    if not isinstance(entries, list):
        return None

    matches = []
    for index, item in enumerate(entries):
        if isinstance(item, str):
            note_text = item
            created_at = ""
        elif isinstance(item, dict):
            note_text = item.get("note") or item.get("text") or item.get("message") or ""
            created_at = item.get("created_at") or item.get("createdAt") or ""
        else:
            continue

        match = RISK_CHANGE_NOTE_RE.search(str(note_text))
        if not match:
            continue

        changed_to = map_db_risk_level(match.group(1))
        if changed_to:
            matches.append((str(created_at or ""), index, changed_to))

    if not matches:
        return None

    matches.sort(key=lambda item: (item[0], item[1]))
    return {
        "changed": True,
        "from": None,
        "to": matches[-1][2],
        "createdAt": matches[-1][0],
    }


def _newer_risk_change(candidate, existing):
    if not candidate:
        return existing
    if not existing:
        return candidate
    return candidate if str(candidate.get("createdAt") or "") >= str(existing.get("createdAt") or "") else existing


def compute_trend(history_json, current_overall_score=None):
    """Returns dict with trend ('up'/'down'/'stable') and delta for overall risk score."""

    entries = history_json if isinstance(history_json, list) else []

    parsed = []
    for e in entries:
        if isinstance(e, str):
            try:
                e = json.loads(e)
            except Exception:
                continue
        if isinstance(e, dict):
            parsed.append(e)

    parsed.sort(key=lambda e: e.get("submitted_at") or e.get("date") or e.get("timestamp") or "")

    scores = []
    for e in parsed:
        s = e.get("scores") or {}
        overall = s.get("overall")
        if overall is not None:
            try:
                scores.append(round(float(overall), 2))
            except Exception:
                pass

    current_score = _number_or_none(current_overall_score)
    if current_score is not None and scores:
        # Some feeds keep the latest score in columns and previous scores in history_json.
        if abs(scores[-1] - current_score) > 0.001:
            scores.append(round(float(current_score), 2))

    if len(scores) < 2:
        # First survey — no previous data to compare against
        return {"trend": None, "delta": None}

    delta = round(scores[-1] - scores[-2], 2)
    if delta > 0.3:
        trend = "up"
    elif delta < -0.3:
        trend = "down"
    else:
        trend = "stable"

    return {"trend": trend, "delta": delta}


def compute_risk_change(history_json, current_risk):
    entries = history_json if isinstance(history_json, list) else []

    parsed = []
    for entry in entries:
        if isinstance(entry, str):
            try:
                entry = json.loads(entry)
            except Exception:
                continue
        if isinstance(entry, dict):
            parsed.append(entry)

    parsed.sort(key=lambda e: e.get("submitted_at") or e.get("date") or e.get("timestamp") or "")

    risks = []
    for entry in parsed:
        scores = entry.get("scores") or {}
        risk = (
            map_db_risk_level(entry.get("risk_level"))
            or map_db_risk_level(scores.get("risk_level"))
            or map_db_risk_level(scores.get("overall_risk_level"))
        )

        if risk is None:
            total_score = (
                scores.get("overall")
                or scores.get("total")
                or entry.get("total_score")
                or entry.get("totalScore")
            )
            safeguarding_score = (
                scores.get("safeguarding")
                or entry.get("safeguarding_vulnerability_score")
                or entry.get("safeguardingScore")
            )
            trigger_count = (
                entry.get("trigger_count")
                or entry.get("triggerCount")
                or scores.get("trigger_count")
                or 0
            )
            if total_score is not None or safeguarding_score is not None or trigger_count:
                risk = derive_frontend_risk_level(total_score, safeguarding_score, trigger_count)

        if risk in {"red", "amber", "green"}:
            risks.append(risk)

    if current_risk in {"red", "amber", "green"} and (not risks or risks[-1] != current_risk):
        risks.append(current_risk)

    if len(risks) < 2:
        return {"changed": False, "from": None, "to": current_risk}

    previous_risk = risks[-2]
    latest_risk = risks[-1]
    return {
        "changed": previous_risk != latest_risk,
        "from": previous_risk,
        "to": latest_risk,
    }


def latest_history_date(history_json):
    entries = history_json if isinstance(history_json, list) else []
    latest = None

    for entry in entries:
        if isinstance(entry, str):
            try:
                entry = json.loads(entry)
            except Exception:
                continue

        if not isinstance(entry, dict):
            continue

        item_date = safe_date(
            entry.get("submitted_at") or entry.get("date") or entry.get("timestamp")
        )
        if item_date and (latest is None or item_date > latest):
            latest = item_date

    return latest


def _number_or_none(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _compact_number(value):
    number = _number_or_none(value)
    if number is None:
        return value
    if number.is_integer():
        return int(number)
    return round(number, 2)


def _question_trigger_label(question):
    rule = (getattr(question, "trigger_rule", "") or "").strip().lower()
    if "low" in rule:
        return "low"
    if "high" in rule:
        return "high"
    return "low" if getattr(question, "is_reverse_scored", False) else "high"


def _trigger_reason_for_label(label):
    if label == "low":
        return "low answer on a positive question"
    return "high answer on a risk question"


SAME_DAY_SAFEGUARDING_CODES = {
    "i_feel_unsafe_at_the_moment",
    "i_need_urgent_support_right_now",
    "i_feel_pressured_by_someone_to_do_things_i_do_not_want_to_do",
    "someone_in_my_personal_life_makes_me_feel_controlled_or_afraid",
    "i_feel_physically_safe_in_my_workplace",
}

ACTIVE_SAFEGUARDING_CODES = SAME_DAY_SAFEGUARDING_CODES | {
    "i_believe_someone_may_be_taking_advantage_of_me",
    "i_have_experienced_bullying_at_work",
    "i_have_experienced_harassment_or_bullying_online",
    "i_have_felt_pressured_to_share_personal_information_or_images_online",
    "i_have_been_exposed_to_extremist_or_harmful_ideological_content_that_concerns_me",
}


def _trigger_code(item):
    return (
        item.get("code")
        or item.get("questionCode")
        or item.get("question_code")
        or ""
    ).strip()


def _trigger_risk_score(item):
    return _number_or_none(item.get("riskScore") or item.get("risk_score") or item.get("score"))


def _has_active_trigger_for_codes(triggered_questions, codes):
    for item in triggered_questions or []:
        if _trigger_code(item) in codes and (_trigger_risk_score(item) or 0) >= 8:
            return True
    return False


def derive_auto_ticket_context(learner, triggered_questions):
    triggered_questions = triggered_questions or []
    has_same_day_safeguarding = _has_active_trigger_for_codes(
        triggered_questions,
        SAME_DAY_SAFEGUARDING_CODES,
    )
    has_active_safeguarding = _has_active_trigger_for_codes(
        triggered_questions,
        ACTIVE_SAFEGUARDING_CODES,
    )
    high_trigger_count = sum(1 for item in triggered_questions if (_trigger_risk_score(item) or 0) >= 8)
    follow_up_count = sum(1 for item in triggered_questions if 6 <= (_trigger_risk_score(item) or 0) < 8)
    max_score = max(
        _number_or_none(getattr(learner, "total_score", None)) or 0,
        _number_or_none(getattr(learner, "safeguarding_vulnerability_score", None)) or 0,
    )

    if has_same_day_safeguarding:
        urgency = "urgent"
    elif has_active_safeguarding or high_trigger_count > 0 or max_score >= 8:
        urgency = "high"
    elif follow_up_count > 0 or max_score >= 6:
        urgency = "medium"
    else:
        urgency = "low"

    learner_name = (getattr(learner, "learner_name", "") or "learner").strip()
    if has_active_safeguarding:
        ticket_type = "safeguarding"
        subject = f"[AUTO] Safeguarding follow-up flagged - {learner_name}"
    else:
        ticket_type = "wellbeing"
        subject = f"[AUTO] Wellbeing and engagement follow-up - {learner_name}"

    return {
        "ticket_type": ticket_type,
        "urgency": urgency,
        "subject": subject,
        "has_active_safeguarding": has_active_safeguarding,
        "has_same_day_safeguarding": has_same_day_safeguarding,
    }


def _risk_score_from_answer(answer, question):
    raw_score = _number_or_none(answer.get("raw_answer"))
    if raw_score is None:
        raw_score = _number_or_none(answer.get("score"))
    if raw_score is None:
        raw_score = _number_or_none(answer.get("answer"))

    if raw_score is not None:
        if question is not None:
            min_score = _number_or_none(getattr(question, "min_score", None))
            max_score = _number_or_none(getattr(question, "max_score", None))
            is_reverse_scored = getattr(question, "is_reverse_scored", False)
        else:
            min_score = _number_or_none(answer.get("min_score"))
            max_score = _number_or_none(answer.get("max_score"))
            is_reverse_scored = answer.get("is_reverse_scored") is True

        if min_score is None:
            min_score = 1
        if max_score is None:
            max_score = 10

        if is_reverse_scored:
            return max_score + min_score - raw_score
        return raw_score

    normalised_score = _number_or_none(
        answer.get("normalized_score")
        if answer.get("normalized_score") is not None
        else answer.get("risk_score")
    )
    if normalised_score is not None:
        return normalised_score

    return raw_score


_ACTIVE_QUESTION_MAP_CACHE = {"expires_at": 0.0, "value": None}
_ONBOARDING_REPORTS_LIST_CACHE = {}
_DASHBOARD_COMPACT_CACHE = {}
_SUPPORT_TICKETS_LIST_CACHE = {}


def _active_question_map():
    now = time.monotonic()
    cached = _ACTIVE_QUESTION_MAP_CACHE.get("value")
    if cached is not None and now < float(_ACTIVE_QUESTION_MAP_CACHE.get("expires_at") or 0):
        return cached

    questions = SafeguardingQuestion.objects.using("wellbeing").exclude(is_active=False)
    value = {int(q.id): q for q in questions}
    _ACTIVE_QUESTION_MAP_CACHE["value"] = value
    _ACTIVE_QUESTION_MAP_CACHE["expires_at"] = now + 300
    return value


def _question_ids_from_submission(submission_json):
    if not submission_json:
        return set()

    data = submission_json
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except Exception:
            return set()

    answers = data.get("answers") if isinstance(data, dict) else None
    if not isinstance(answers, list):
        return set()

    question_ids = set()
    for answer in answers:
        if not isinstance(answer, dict):
            continue
        try:
            question_ids.add(int(answer.get("question_id")))
        except (TypeError, ValueError):
            continue
    return question_ids


def _question_map_for_submissions(submissions):
    question_ids = set()
    for submission in submissions:
        question_ids.update(_question_ids_from_submission(submission))

    if not question_ids:
        return {}

    questions = SafeguardingQuestion.objects.using("wellbeing").filter(
        id__in=question_ids,
    ).exclude(is_active=False)
    return {int(q.id): q for q in questions}


# Only trigger answers affect a ticket's risk/details. Retain legacy JSON strings
# and unusual question IDs for the existing tolerant Python parser.
_TICKET_SUBMISSION_SQL = """
    CASE WHEN jsonb_typeof(submission_json::jsonb) = 'object'
                   AND submission_json::jsonb <> '{}'::jsonb
    THEN jsonb_build_object('answers', (
        SELECT coalesce(jsonb_agg(jsonb_strip_nulls(jsonb_build_object(
            'question_id', answer->'question_id',
            'raw_answer', answer->'raw_answer', 'score', answer->'score',
            'answer', answer->'answer', 'normalized_score', answer->'normalized_score',
            'risk_score', answer->'risk_score', 'question_text', answer->'question_text',
            'question_code', answer->'question_code', 'question', answer->'question',
            'text', answer->'text', 'trigger_note', answer->'trigger_note'
        )) ORDER BY position), '[]'::jsonb)
        FROM jsonb_array_elements(CASE
            WHEN jsonb_typeof(submission_json::jsonb->'answers') = 'array'
            THEN submission_json::jsonb->'answers' ELSE '[]'::jsonb END)
            WITH ORDINALITY AS entries(answer, position)
        WHERE answer->>'question_id' = ANY(%s)
           OR coalesce(answer->>'question_id', '') !~ '^[1-9][0-9]*$'
    )) ELSE submission_json::jsonb END
"""


def _load_ticket_risk_inputs(records):
    """One bounded read for automatic tickets; never fetch whole survey histories."""
    if not records:
        return {}
    question_map = _active_question_map()
    trigger_ids = [str(key) for key, question in question_map.items() if question.is_trigger]
    for record in records.values():
        record.submission_json = None
        record.triggered_questions = None
    inputs = (WellbeingSafeguardingMonitoringSystem.objects.using("wellbeing")
              .filter(id__in=list(records)).annotate(
                  ticket_submission=RawSQL(_TICKET_SUBMISSION_SQL, [trigger_ids], output_field=JSONField()))
              .values("id", "ticket_submission", "triggered_questions"))
    for item in inputs:
        record = records[item["id"]]
        record.submission_json = item["ticket_submission"]
        record.triggered_questions = item["triggered_questions"]
    return question_map


def _clear_onboarding_reports_cache():
    _ONBOARDING_REPORTS_LIST_CACHE.clear()


def _clear_wellbeing_runtime_caches():
    _DASHBOARD_COMPACT_CACHE.clear()
    _SUPPORT_TICKETS_LIST_CACHE.clear()


def _with_fresh_caseload(data, active_caseload):
    if active_caseload is None or not isinstance(data, dict):
        return data

    fresh_data = dict(data)
    summary = dict(fresh_data.get("summary") or {})
    summary["caseload"] = active_caseload
    fresh_data["summary"] = summary
    return fresh_data


def compute_true_triggered_questions_from_submission(submission_json, question_map=None):
    if not submission_json:
        return []

    data = submission_json
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except Exception:
            return []

    if not isinstance(data, dict):
        return []

    answers = data.get("answers")
    if not isinstance(answers, list):
        return []

    if question_map is None:
        question_map = _active_question_map()

    result = []
    for answer in answers:
        if not isinstance(answer, dict):
            continue

        try:
            question_id = int(answer.get("question_id"))
        except (TypeError, ValueError):
            continue

        question = question_map.get(question_id)
        if not question or not getattr(question, "is_trigger", False):
            continue

        risk_score = _risk_score_from_answer(answer, question)
        if risk_score is None or risk_score < 6:
            continue

        raw_score = (
            answer.get("raw_answer")
            if answer.get("raw_answer") is not None
            else answer.get("score")
        )
        text = (
            answer.get("question_text")
            or getattr(question, "question_text", "")
            or answer.get("question")
            or answer.get("text")
            or ""
        ).strip()
        if not text:
            continue

        label = _question_trigger_label(question)
        reason = _trigger_reason_for_label(label)
        result.append({
            "questionId": question_id,
            "code": answer.get("question_code") or getattr(question, "question_code", "") or "",
            "text": text,
            "score": _compact_number(raw_score),
            "answer": _compact_number(raw_score),
            "riskScore": _compact_number(risk_score),
            "level": label,
            "note": (answer.get("trigger_note") or "").strip() or reason,
            "sortKey": (
                getattr(question, "category_no", None) or 999,
                getattr(question, "question_order", None) or 999,
                question_id,
            ),
        })

    result.sort(key=lambda item: item["sortKey"])
    for item in result:
        item.pop("sortKey", None)
    return result


def extract_survey_responses_for_report(submission_json, question_map=None):
    if not submission_json:
        return []

    data = submission_json
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except Exception:
            return []

    if not isinstance(data, dict):
        return []

    answers = data.get("answers")
    if not isinstance(answers, list):
        current_result = data.get("current_result")
        if isinstance(current_result, dict):
            answers = current_result.get("responses")

    if not isinstance(answers, list):
        return []

    if question_map is None:
        question_map = _active_question_map()

    responses = []

    for answer in answers:
        if isinstance(answer, str):
            try:
                answer = json.loads(answer)
            except Exception:
                continue

        if not isinstance(answer, dict):
            continue

        raw_score = (
            answer.get("raw_answer")
            if answer.get("raw_answer") is not None
            else answer.get("score")
        )
        question = None
        try:
            question_id = int(answer.get("question_id"))
            question = question_map.get(question_id)
        except (TypeError, ValueError):
            question = None

        risk_score = _risk_score_from_answer(answer, question)

        if risk_score is None:
            concern_level = ""
        elif risk_score >= 8:
            concern_level = "High"
        elif risk_score >= 6:
            concern_level = "Follow-up"
        else:
            concern_level = "Low"

        question_text = (
            answer.get("question_text")
            or answer.get("question")
            or answer.get("text")
            or answer.get("question_code")
            or ""
        ).strip()

        if not question_text and raw_score is None and risk_score is None:
            continue

        responses.append({
            "questionCode": answer.get("question_code") or answer.get("questionCode") or "",
            "questionText": question_text,
            "categoryName": answer.get("category_name") or answer.get("categoryName") or "",
            "constructType": answer.get("construct_type") or answer.get("constructType") or "",
            "answer": _compact_number(raw_score),
            "concernLevel": concern_level,
        })

    return responses


def format_trigger_detail_line(item):
    answer = item.get("answer", item.get("score"))
    risk_score = item.get("riskScore")
    level = item.get("level") or "high"
    reason = (item.get("note") or _trigger_reason_for_label(level)).strip()

    if level == "low" and answer is not None and risk_score is not None and answer != risk_score:
        score_text = f"(Answer: {_compact_number(answer)} -> Risk: {_compact_number(risk_score)} - {reason})"
    elif answer is not None and risk_score is not None:
        score_text = f"(Answer: {_compact_number(answer)}, Risk: {_compact_number(risk_score)} - {reason})"
    elif answer is not None:
        score_text = f"(Answer: {_compact_number(answer)} - {reason})"
    else:
        score_text = ""

    return f"{item.get('text', '').strip()} {score_text} [{level}]".strip()


def build_auto_ticket_details_from_monitoring(learner, triggered_questions, urgency_override=None):
    trigger_count = len(triggered_questions)
    if urgency_override:
        risk_label = _risk_label_from_urgency(urgency_override)
    else:
        context = derive_auto_ticket_context(learner, triggered_questions)
        risk_label = _risk_label_from_urgency(context.get("urgency"))
    programme = (getattr(learner, "programme", "") or "").strip() or "-"
    coach = (getattr(learner, "coach_name", "") or "").strip() or "-"
    total_score = _compact_number(getattr(learner, "total_score", None))
    if total_score is None:
        total_score = "-"

    lines = [
        "Auto-generated ticket from wellbeing survey.",
        "",
        f"Risk Level:    {risk_label}",
        f"Total Score:   {total_score}",
        f"Trigger Count: {trigger_count}",
        f"Programme:     {programme}",
        f"Coach:         {coach}",
    ]

    if triggered_questions:
        lines.extend(["", "Triggered Questions:"])
        lines.extend(format_trigger_detail_line(item) for item in triggered_questions)

    return "\n".join(lines)


def extract_triggered_questions(triggered_questions_json):
    """
    Parse triggered_questions column (dict keyed by risk level, e.g. {"high": [...], "medium": [...]}).
    Returns list of {text, score, level} dicts sorted high → medium → low.
    """
    if not triggered_questions_json:
        return []

    data = triggered_questions_json
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except Exception:
            return []

    if not isinstance(data, dict):
        return []

    level_order = {"high": 0, "medium": 1, "low": 2}
    result = []

    for level, questions in data.items():
        if not isinstance(questions, list):
            continue
        for q in questions:
            if not isinstance(q, dict):
                continue
            text = (
                q.get("question_text")
                or q.get("question")
                or q.get("text")
                or q.get("label")
                or ""
            ).strip()
            if not text:
                continue
            score = q.get("normalized_score")
            result.append({
                "text": text,
                "score": score,
                "level": level.lower(),
                "note": (q.get("trigger_note") or "").strip(),
            })

    result.sort(key=lambda x: (level_order.get(x["level"], 9), -(x["score"] or 0)))
    return result


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def create_support_ticket(request):
    user = request.user
    profile = getattr(user, "profile", None)
    role = (getattr(profile, "role", "") or "").strip().lower()

    if role not in ["coach", "qa"]:
        return Response({"detail": "Forbidden"}, status=status.HTTP_403_FORBIDDEN)

    wellbeing_record_id = request.data.get("wellbeing_record_id") or request.data.get("studentId")
    wellbeing_record_id = str(wellbeing_record_id or "").strip()

    if not wellbeing_record_id:
        return Response(
            {"detail": "wellbeing_record_id is required"},
            status=status.HTTP_400_BAD_REQUEST
        )

    learner = (
        WellbeingSafeguardingMonitoringSystem.objects.using("wellbeing")
        .filter(id=wellbeing_record_id)
        .first()
    )

    if not learner:
        return Response({"detail": "Learner not found"}, status=status.HTTP_404_NOT_FOUND)

    members = read_roster(learner_email=learner.learner_email or "", aptem_id=learner.id)
    if not members:
        return Response({"detail": "Learner is not in the active caseload."}, status=404)
    coach_snapshot = current_assignment(learner, roster=members)

    if role == "coach":
        request_coach_email = (getattr(user, "email", "") or "").strip().lower()
        learner_coach_email = coach_snapshot["coach_email"]

        if not request_coach_email or request_coach_email != learner_coach_email:
            return Response({"detail": "Forbidden"}, status=status.HTTP_403_FORBIDDEN)

    ticket_type = (request.data.get("ticket_type") or "wellbeing").strip().lower()
    if ticket_type not in ["wellbeing", "safeguarding"]:
        ticket_type = "wellbeing"

    subject = (request.data.get("subject") or "").strip()
    if not subject:
        return Response({"detail": "subject is required"}, status=status.HTTP_400_BAD_REQUEST)

    details = (request.data.get("details") or "").strip()

    urgency = (request.data.get("urgency") or "medium").strip().lower()
    if urgency not in ["low", "medium", "high", "urgent"]:
        urgency = "medium"

    if monitoring_record_risk_level(learner) == "green" and urgency in {"low", "medium"}:
        return Response(
            {"detail": "Green safeguarding records are shown on the dashboard and do not create support tickets."},
            status=status.HTTP_409_CONFLICT,
        )

    preferred_contact = (request.data.get("preferred_contact") or "email").strip().lower()
    if preferred_contact not in ["email", "phone"]:
        preferred_contact = "email"

    # Custom incident date/time (optional — defaults to now)
    incident_date_str = (request.data.get("incident_date") or "").strip()
    incident_time_str = (request.data.get("incident_time") or "").strip()
    now = timezone.now()
    if incident_date_str:
        try:
            from datetime import date as _date, time as _time
            d = _date.fromisoformat(incident_date_str)
            t = _time.fromisoformat(incident_time_str) if incident_time_str else _time(0, 0)
            import datetime as _dt
            naive = _dt.datetime.combine(d, t)
            created_at = timezone.make_aware(naive) if timezone.is_naive(naive) else naive
        except (ValueError, TypeError):
            created_at = now
    else:
        created_at = now

    # Who created the ticket (frontend can send it; fallback to logged-in user name)
    created_by = (request.data.get("created_by") or "").strip()
    if not created_by:
        first = (getattr(request.user, "first_name", "") or "").strip()
        last  = (getattr(request.user, "last_name",  "") or "").strip()
        full_name = f"{first} {last}".strip()
        created_by = (
            full_name
            or (getattr(request.user, "username", "") or "").strip()
            or (getattr(request.user, "email", "") or "").strip()
        )

    # Encode source/role into created_by using "||" separator: "Name||Role"
    # Source column in frontend splits on "||" to display role; Created By shows the name part
    creator_role = (request.data.get("creator_role") or "").strip()
    if role == "coach" and not creator_role:
        creator_role = "Coach"
    elif not creator_role:
        creator_role = "QA"

    created_by_encoded = f"{created_by}||{creator_role}" if created_by else f"||{creator_role}"

    days_to_close_raw = request.data.get("days_to_close")
    try:
        days_to_close = int(days_to_close_raw) if days_to_close_raw is not None and str(days_to_close_raw).strip() != "" else None
    except (ValueError, TypeError):
        days_to_close = None

    from datetime import timedelta
    cutoff = now - timedelta(seconds=30)
    existing = SupportTicket.objects.using("wellbeing").filter(
        wellbeing_record_id=learner.id,
        ticket_type=ticket_type,
        created_at__gte=cutoff,
    ).first()
    if existing:
        existing.refresh_from_db(using="wellbeing")
        return Response(
            {
                "id": existing.id,
                "wellbeing_record_id": learner.id,
                "status": existing.status,
                "coachName": (getattr(existing, "coach_name", "") or coach_snapshot["coach_name"] or "").strip(),
                "coachEmail": (getattr(existing, "coach_email", "") or coach_snapshot["coach_email"] or "").strip().lower(),
                "message": "Support ticket created successfully",
            },
            status=status.HTTP_201_CREATED,
        )

    ticket = SupportTicket.objects.using("wellbeing").create(
        wellbeing_record_id=learner.id,
        ticket_type=ticket_type,
        full_name=(getattr(learner, "learner_name", "") or "").strip(),
        email=(getattr(learner, "learner_email", "") or "").strip(),
        subject=subject,
        details=details,
        urgency=urgency,
        preferred_contact=preferred_contact,
        status="open",
        created_at=created_at,
        updated_at=now,
        created_by=created_by_encoded,
        days_to_close=days_to_close,
        coach_name=coach_snapshot["coach_name"],
        coach_email=coach_snapshot["coach_email"],
    )
    _clear_wellbeing_runtime_caches()

    return Response(
        {
            "id": ticket.id,
            "wellbeing_record_id": learner.id,
            "status": ticket.status,
            "coachName": coach_snapshot["coach_name"],
            "coachEmail": coach_snapshot["coach_email"],
            "message": "Support ticket created successfully",
        },
        status=status.HTTP_201_CREATED,
    )


def _check_learner_access(request, learner_id):
    user = request.user
    profile = getattr(user, "profile", None)
    role = (getattr(profile, "role", "") or "").strip().lower()

    if role not in ["coach", "qa"]:
        return None, Response({"detail": "Forbidden"}, status=status.HTTP_403_FORBIDDEN)

    learner = (
        WellbeingSafeguardingMonitoringSystem.objects.using("wellbeing")
        .filter(id=learner_id)
        .first()
    )
    if not learner and int(learner_id) < 0:
        scope = (getattr(user, "email", "") or "").strip().lower() if role == "coach" else ""
        if role != "coach" or scope:
            learner = next((row for row in current_monitoring_rows(scope) if row.id == int(learner_id)), None)
    if not learner:
        return None, Response({"detail": "Learner not found"}, status=status.HTTP_404_NOT_FOUND)

    members = read_roster(learner_email=learner.learner_email or "", aptem_id=learner.id)
    if not members:
        return None, Response({"detail": "Learner is not in the active caseload."}, status=404)
    if role == "coach":
        coach_email = (getattr(user, "email", "") or "").strip().lower()
        learner_coach_email = current_assignment(learner, roster=members)["coach_email"]
        if not coach_email or coach_email != learner_coach_email:
            return None, Response({"detail": "Forbidden"}, status=status.HTTP_403_FORBIDDEN)

    return learner, None


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def learner_wellbeing_report(request, learner_id):
    learner, err = _check_learner_access(request, learner_id)
    if err:
        return err

    question_map = _active_question_map()
    submission_json = getattr(learner, "submission_json", None)
    survey_responses = extract_survey_responses_for_report(submission_json, question_map)
    triggered_questions = compute_true_triggered_questions_from_submission(submission_json, question_map)
    if not triggered_questions:
        triggered_questions = extract_triggered_questions(getattr(learner, "triggered_questions", None))

    automation = (
        SafeguardingWellbeingAutomation.objects.using("wellbeing")
        .filter(wellbeing_record_id=learner.id)
        .order_by("-updated_at", "-wellbeing_record_id")
        .first()
    )
    apprentice_dashboard = parse_json_field(
        getattr(automation, "apprentice_dashboard", None) if automation else None,
        {},
    )

    return Response({
        "studentId": int(learner.id),
        "apprenticeDashboard": apprentice_dashboard if isinstance(apprentice_dashboard, dict) else {},
        "surveyResponses": survey_responses,
        "triggeredQuestions": triggered_questions,
        "triggerCount": len(triggered_questions),
    })


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def coach_wellbeing_workflow(request):
    user = request.user
    profile = getattr(user, "profile", None)
    role = (getattr(profile, "role", "") or "").strip().lower()

    if role == "coach":
        requested_coach_email = (getattr(user, "email", "") or "").strip().lower()
        if not requested_coach_email:
            return Response({"detail": "Coach email not found"}, status=status.HTTP_400_BAD_REQUEST)
    elif role == "qa":
        requested_coach_email = (request.query_params.get("coach_email") or "").strip().lower()
    else:
        return Response({"detail": "Forbidden"}, status=status.HTTP_403_FORBIDDEN)

    try:
        monitoring_rows = current_monitoring_rows(
            requested_coach_email, fields=SUMMARY_FIELDS, compact_history=True,
        )
    except DatabaseError:
        return Response({"detail": "Current caseload is temporarily unavailable."}, status=503)

    monitoring_by_id = {str(row.id): row for row in monitoring_rows}
    monitoring_ids = [row.id for row in monitoring_rows]

    automation_rows = []
    if monitoring_ids:
        automation_rows = list(
            SafeguardingWellbeingAutomation.objects.using("wellbeing")
            .only("wellbeing_record_id", "follow_up_by_coach", "suggested_coach_actions", "apprentice_dashboard", "updated_at")
            .filter(wellbeing_record_id__in=monitoring_ids)
            .order_by("-updated_at", "-wellbeing_record_id")
        )

    follow_ups = []
    suggested_actions = []
    seen_followups = set()
    seen_actions = set()

    for row in automation_rows:
        follow = parse_json_field(row.follow_up_by_coach, {})
        suggested = parse_json_field(row.suggested_coach_actions, {})
        apprentice = parse_json_field(row.apprentice_dashboard, {})
        learner_id = extract_learner_id(follow, suggested, apprentice) or str(getattr(row, "wellbeing_record_id", "") or "").strip()
        learner = monitoring_by_id.get(learner_id)
        if not learner:
            continue

        learner_name = (
            (getattr(learner, "learner_name", "") or "").strip()
            or follow.get("learnerName")
            or suggested.get("learnerName")
            or apprentice.get("learnerName")
            or "Unknown learner"
        )
        learner_email = (getattr(learner, "learner_email", "") or "").strip()
        coach_name = (getattr(learner, "coach_name", "") or "").strip()
        coach_email = (getattr(learner, "coach_email", "") or "").strip().lower()

        summary = parse_json_field(follow.get("summary"), {})
        issues = parse_json_field(follow.get("issues"), {})
        indicators = parse_json_field(follow.get("indicators"), {})
        urgency = (follow.get("urgency") or suggested.get("urgency") or "").strip().lower()
        title = summary.get("cardTitle") or follow.get("title") or "Coach follow-up required"
        reason = (
            summary.get("followUpReason")
            or follow.get("reason")
            or follow.get("followUpReason")
            or ", ".join(issues.get("mainIssues") or [])
        )
        if isinstance(follow, dict) and (summary or issues or indicators or reason):
            followup_key = f"{learner_id}|{title}|{reason}"
            if followup_key not in seen_followups:
                seen_followups.add(followup_key)
                follow_ups.append({
                    "id": str(row.wellbeing_record_id),
                    "priority": map_urgency_to_priority(urgency),
                    "title": title,
                    "learnerName": learner_name,
                    "learnerEmail": learner_email,
                    "coachName": coach_name,
                    "coachEmail": coach_email,
                    "dueDate": "Within 24 hours" if urgency == "critical" else "Review soon",
                    "reason": reason or "",
                })

        actions = parse_json_field(suggested.get("actions"), [])
        valid_actions = [a for a in actions if isinstance(a, dict)]
        if valid_actions and learner_id not in seen_actions:
            seen_actions.add(learner_id)
            top_urgency = (suggested.get("urgency") or urgency or "").strip().lower()
            suggested_actions.append({
                "id": str(row.wellbeing_record_id),
                "urgency": top_urgency,
                "priority": map_urgency_to_priority(top_urgency),
                "learnerName": learner_name,
                "learnerEmail": learner_email,
                "coachName": coach_name,
                "coachEmail": coach_email,
                "actions": [
                    {
                        "id": a.get("id") or f"{row.wellbeing_record_id}-{i}",
                        "title": a.get("title") or a.get("bulletTitle") or "Action",
                        "description": a.get("reason") or a.get("bulletText") or "",
                        "priority": map_urgency_to_priority(a.get("urgency") or a.get("priority") or top_urgency),
                        "actionType": a.get("actionType") or "",
                        "recommendedOwner": a.get("recommendedOwner") or "",
                        "timeline": a.get("suggestedTimeline") or "",
                        "category": a.get("category") or a.get("actionType") or "",
                    }
                    for i, a in enumerate(valid_actions)
                ],
            })

    trend_buckets = {}
    for learner in monitoring_rows:
        history_entries = getattr(learner, "history_json", None) or []
        if not isinstance(history_entries, list):
            continue
        month_entries = {}
        for entry in history_entries:
            if isinstance(entry, str):
                try:
                    entry = json.loads(entry)
                except Exception:
                    continue
            if not isinstance(entry, dict):
                continue
            entry_date = safe_date(entry.get("submitted_at") or entry.get("date") or entry.get("timestamp"))
            if not entry_date:
                continue
            mk = entry_date[:7]
            existing = month_entries.get(mk)
            existing_date = safe_date(
                (existing or {}).get("submitted_at") or (existing or {}).get("date") or (existing or {}).get("timestamp")
            ) if existing else ""
            if not existing or entry_date > (existing_date or ""):
                month_entries[mk] = entry

        if not month_entries:
            latest_date = latest_history_date(history_entries)
            if latest_date:
                month_entries[latest_date[:7]] = {}

        current_risk = (
            derive_frontend_risk_level(
                getattr(learner, "total_score", None),
                getattr(learner, "safeguarding_vulnerability_score", None),
                getattr(learner, "trigger_count", None) or 0,
            )
            or map_db_risk_level(getattr(learner, "risk_level", None))
            or "green"
        )
        for mk, entry in month_entries.items():
            entry_risk = map_db_risk_level(entry.get("risk_level")) if isinstance(entry, dict) else None
            entry_risk = entry_risk or current_risk
            bucket = trend_buckets.setdefault(mk, {"count": 0, "red_count": 0, "amber_count": 0, "green_count": 0})
            bucket["count"] += 1
            if entry_risk == "red":
                bucket["red_count"] += 1
            elif entry_risk == "amber":
                bucket["amber_count"] += 1
            else:
                bucket["green_count"] += 1

    trends = [
        {
            "month": month_key,
            "total": item["count"],
            "red": item["red_count"],
            "amber": item["amber_count"],
            "green": item["green_count"],
        }
        for month_key, item in sorted(trend_buckets.items())
    ]

    return Response({
        "followUps": follow_ups[:50],
        "suggestedActions": suggested_actions[:50],
        "trends": trends,
    })


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def coach_wellbeing_dashboard(request):
    user = request.user
    profile = getattr(user, "profile", None)
    role = (getattr(profile, "role", "") or "").strip().lower()
    compact = (request.query_params.get("compact") or "").strip().lower() in {"1", "true", "yes"}

    if role == "coach":
        requested_coach_email = (getattr(user, "email", "") or "").strip().lower()
        if not requested_coach_email:
            return Response({"detail": "Coach email not found"}, status=status.HTTP_400_BAD_REQUEST)

    elif role == "qa":
        requested_coach_email = (request.query_params.get("coach_email") or "").strip().lower()

    else:
        return Response({"detail": "Forbidden"}, status=status.HTTP_403_FORBIDDEN)


    try:
        current_rows = current_monitoring_rows(
            requested_coach_email, fields=SUMMARY_FIELDS if compact else None,
            compact_history=compact,
        )
        active_learner_count = count_active_learners(requested_coach_email)
    except DatabaseError:
        return Response({"detail": "Current caseload is temporarily unavailable."}, status=503)
    caseload_count = len(current_rows)

    monitoring_fields = [
        "id",
        "learner_name",
        "learner_email",
        "coach_name",
        "coach_email",
        "programme",
        "risk_level",
        "total_score",
        "emotional_stress_resilience_score",
        "personal_wellbeing_protective_factors_score",
        "provider_culture_support_score",
        "safeguarding_vulnerability_score",
        "trigger_count",
    ]
    if compact:
        monitoring_fields.append("history_json")
    else:
        monitoring_fields.extend(["history_json", "submission_json", "triggered_questions"])

    monitoring_rows = (
        [{field: getattr(row, field, None) for field in monitoring_fields} for row in current_rows]
        if compact else current_rows
    )
    monitoring_rows.sort(key=lambda row: (
        ((row.get("learner_name") if isinstance(row, dict) else getattr(row, "learner_name", "")) or "").strip().lower(),
        (row.get("id") if isinstance(row, dict) else getattr(row, "id", 0)) or 0,
    ))
    monitoring_ids = [
        row.get("id") if isinstance(row, dict) else row.id
        for row in monitoring_rows
    ]
    monitoring_emails = [
        ((row.get("learner_email") if isinstance(row, dict) else getattr(row, "learner_email", "")) or "").strip()
        for row in monitoring_rows
        if ((row.get("learner_email") if isinstance(row, dict) else getattr(row, "learner_email", "")) or "").strip()
    ]

    ticket_qs = SupportTicket.objects.using("wellbeing").filter(is_archived__in=[False, None]).annotate(
        current_email=Lower(Trim("email"))
    )
    ticket_filter = Q()
    if monitoring_ids:
        ticket_filter |= Q(wellbeing_record_id__in=monitoring_ids)
    monitoring_email_values = _email_lookup_values(monitoring_emails)
    if monitoring_email_values:
        ticket_filter |= Q(current_email__in=[email.strip().lower() for email in monitoring_email_values])
    ticket_qs = ticket_qs.filter(ticket_filter) if ticket_filter else ticket_qs.none()


    open_ticket_rows = list(ticket_qs.values("wellbeing_record_id", "email", "status", "notes"))

    open_ticket_counts = Counter()
    closed_ticket_counts = Counter()
    ticket_risk_changes = {}

    # Count a ticket once even when it carries both a record ID and an email.
    known_record_ids = {str(value) for value in monitoring_ids}
    record_by_email = {
        (row.learner_email or "").strip().lower(): str(row.id)
        for row in current_rows if row.learner_email
    }

    for ticket in open_ticket_rows:
        record_id = str(ticket.get("wellbeing_record_id") or "").strip()
        email_key = (ticket.get("email") or "").strip().lower()
        target_counts = open_ticket_counts if is_active_ticket_status(ticket.get("status")) else closed_ticket_counts
        risk_change = _support_ticket_risk_change_from_notes(ticket.get("notes"))
        key = record_id if record_id in known_record_ids else record_by_email.get(email_key)
        if key:
            target_counts[key] += 1
            ticket_risk_changes[key] = _newer_risk_change(risk_change, ticket_risk_changes.get(key))

    if compact:
        learners = []
        caseload = 0
        at_risk = 0
        green_risk = 0
        non_responders = 0
        open_tickets_total = 0
        survey_responded = 0
        wellbeing_score_total = 0
        wellbeing_score_count = 0

        for student_meta in monitoring_rows:
            student_id = student_meta.get("id")
            student_unique_key = str(student_id or "").strip()
            if not student_unique_key:
                continue

            row_student_name = (student_meta.get("learner_name") or "").strip() or "Unknown learner"
            row_student_email = (student_meta.get("learner_email") or "").strip()
            row_coach_name = (student_meta.get("coach_name") or "").strip()
            row_coach_email = (student_meta.get("coach_email") or "").strip().lower()
            row_programme = (student_meta.get("programme") or "").strip()

            row_open_tickets = open_ticket_counts.get(student_unique_key, 0)
            row_closed_tickets = closed_ticket_counts.get(student_unique_key, 0)
            risk_change = ticket_risk_changes.get(student_unique_key)
            if row_student_email:
                email_key = row_student_email.strip().lower()
                row_open_tickets += open_ticket_counts.get(email_key, 0)
                row_closed_tickets += closed_ticket_counts.get(email_key, 0)
                risk_change = _newer_risk_change(ticket_risk_changes.get(email_key), risk_change)

            open_tickets_total += row_open_tickets

            wellbeing_score = student_meta.get("emotional_stress_resilience_score")
            engagement_score = student_meta.get("personal_wellbeing_protective_factors_score")
            provider_support_score = student_meta.get("provider_culture_support_score")
            safeguarding_score = student_meta.get("safeguarding_vulnerability_score")
            total_score = student_meta.get("total_score")
            trigger_count = student_meta.get("trigger_count") or 0
            history_raw = student_meta.get("history_json")
            last_monitoring_survey_date = latest_history_date(history_raw)

            if wellbeing_score is not None:
                try:
                    score_value = float(wellbeing_score)
                    if score_value > 0:
                        wellbeing_score_total += score_value
                        wellbeing_score_count += 1
                except (TypeError, ValueError):
                    pass

            has_score_data = any(
                value is not None
                for value in [
                    total_score,
                    wellbeing_score,
                    engagement_score,
                    provider_support_score,
                    safeguarding_score,
                ]
            ) or trigger_count > 0
            stored_risk = map_db_risk_level(student_meta.get("risk_level"))
            db_risk = derive_frontend_risk_level(total_score, safeguarding_score, trigger_count) if has_score_data else stored_risk
            has_monitoring_data = has_score_data or db_risk is not None or last_monitoring_survey_date is not None
            has_survey_data = has_score_data or last_monitoring_survey_date is not None

            caseload += 1
            if db_risk == "red":
                at_risk += 1
            elif db_risk == "green" and has_survey_data:
                green_risk += 1

            if last_monitoring_survey_date or has_monitoring_data:
                survey_responded += 1
            else:
                non_responders += 1

            learners.append({
                "studentId": int(student_id),
                "studentName": row_student_name,
                "studentEmail": row_student_email,
                "coachName": row_coach_name,
                "coachEmail": row_coach_email,
                "programme": row_programme,
                "lastSurveyDate": last_monitoring_survey_date,
                "wellbeingScore": wellbeing_score,
                "engagementScore": engagement_score,
                "providerSupportScore": provider_support_score,
                "totalScore": total_score,
                "safeguardingScore": safeguarding_score,
                "riskLevel": db_risk or "green",
                "riskChange": risk_change or {"changed": False, "from": None, "to": None},
                "trend": None,
                "trendDelta": None,
                "recommendedAction": (
                    "Immediate safeguarding review required" if db_risk == "red"
                    else "Wellbeing follow-up recommended" if db_risk == "amber"
                    else "Routine monitoring" if has_monitoring_data
                    else "No wellbeing data yet"
                ),
                "hasOpenTicket": row_open_tickets > 0,
                "openTicketCount": row_open_tickets,
                "closedTicketCount": row_closed_tickets,
                "totalTicketCount": row_open_tickets + row_closed_tickets,
                "nonResponder": not has_monitoring_data,
                "followUpReason": "",
                "safeguardingFlag": False,
                "flaggedDomains": [],
                "hasWellbeingData": has_monitoring_data,
                "countedInSummary": has_monitoring_data,
                "triggerCount": trigger_count,
                "triggeredQuestions": [],
                "surveyResponses": [],
                "apprenticeDashboard": {},
            })

        data = {
            "summary": {
                "caseload": caseload_count,
                "activeLearners": active_learner_count,
                "atRisk": at_risk,
                "greenRisk": green_risk,
                "nonResponders": non_responders,
                "openTickets": open_tickets_total,
                "surveyResponded": survey_responded,
                "avgWellbeing": round(wellbeing_score_total / wellbeing_score_count, 1) if wellbeing_score_count else None,
            },
            "learners": learners,
            "trends": [],
            "followUps": [],
            "suggestedActions": [],
        }
        return Response(data)

    automation_qs = SafeguardingWellbeingAutomation.objects.using("wellbeing").only(
        "wellbeing_record_id",
        "follow_up_by_coach",
        "suggested_coach_actions",
        "apprentice_dashboard",
        "updated_at",
    )
    if monitoring_ids:
        automation_qs = automation_qs.filter(wellbeing_record_id__in=monitoring_ids)
    else:
        automation_qs = automation_qs.none()

    automation_rows = list(automation_qs.order_by("-updated_at", "-wellbeing_record_id"))

    latest_automation_by_learner_id = {}

    for row in automation_rows:
        follow = parse_json_field(row.follow_up_by_coach, {})
        suggested = parse_json_field(row.suggested_coach_actions, {})
        apprentice = parse_json_field(row.apprentice_dashboard, {})

        learner_id = extract_learner_id(follow, suggested, apprentice) or str(
            getattr(row, "wellbeing_record_id", "") or ""
        ).strip()
        if not learner_id:
            continue

        if learner_id in latest_automation_by_learner_id:
            continue

        latest_automation_by_learner_id[learner_id] = {
            "row": row,
            "follow": follow,
            "suggested": suggested,
            "apprentice": apprentice,
        }

    question_map = {} if compact else _active_question_map()

    learners = []
    follow_ups = []
    suggested_actions = []

    caseload = 0
    at_risk = 0
    green_risk = 0
    non_responders = 0
    open_tickets_total = 0
    survey_responded = 0
    wellbeing_score_total = 0
    wellbeing_score_count = 0

    trend_buckets = {}

    seen_monitoring_ids = set()
    seen_followups = set()
    seen_actions = set()

    for student_meta in monitoring_rows:
        student_unique_key = str(getattr(student_meta, "id", "") or "").strip()
        if not student_unique_key or student_unique_key in seen_monitoring_ids:
            continue

        seen_monitoring_ids.add(student_unique_key)

        row_student_name = (getattr(student_meta, "learner_name", "") or "").strip() or "Unknown learner"
        row_student_email = (getattr(student_meta, "learner_email", "") or "").strip()
        row_coach_name = (getattr(student_meta, "coach_name", "") or "").strip()
        row_coach_email = (getattr(student_meta, "coach_email", "") or "").strip().lower()
        row_programme = (getattr(student_meta, "programme", "") or "").strip()

        row_open_tickets = open_ticket_counts.get(student_unique_key, 0)
        risk_change = ticket_risk_changes.get(student_unique_key)

        if not row_open_tickets and row_student_email:
            email_key = row_student_email.strip().lower()
            row_open_tickets = open_ticket_counts.get(email_key, 0)
            risk_change = _newer_risk_change(ticket_risk_changes.get(email_key), risk_change)

        open_tickets_total += row_open_tickets

        matched = latest_automation_by_learner_id.get(student_unique_key)
        stored_risk = map_db_risk_level(getattr(student_meta, "risk_level", None))
        history_raw = getattr(student_meta, "history_json", None) or []
        last_monitoring_survey_date = latest_history_date(history_raw)
        trend_data = compute_trend(history_raw, getattr(student_meta, "total_score", None))
        wellbeing_score = getattr(student_meta, "emotional_stress_resilience_score", None)
        engagement_score = getattr(student_meta, "personal_wellbeing_protective_factors_score", None)
        provider_support_score = getattr(student_meta, "provider_culture_support_score", None)
        safeguarding_score = getattr(student_meta, "safeguarding_vulnerability_score", None)
        total_score = getattr(student_meta, "total_score", None)
        if wellbeing_score is not None:
            try:
                score_value = float(wellbeing_score)
                if score_value > 0:
                    wellbeing_score_total += score_value
                    wellbeing_score_count += 1
            except (TypeError, ValueError):
                pass
        if compact:
            submission_json_raw = None
            survey_responses = []
            triggered_questions = []
            trigger_count = getattr(student_meta, "trigger_count", None) or 0
        else:
            submission_json_raw = getattr(student_meta, "submission_json", None)
            survey_responses = extract_survey_responses_for_report(submission_json_raw, question_map)
            triggered_questions = compute_true_triggered_questions_from_submission(
                submission_json_raw,
                question_map,
            )
            if submission_json_raw:
                trigger_count = len(triggered_questions)
            else:
                triggered_questions = extract_triggered_questions(getattr(student_meta, "triggered_questions", None))
                trigger_count = getattr(student_meta, "trigger_count", None) or len(triggered_questions)
        has_score_data = any(
            value is not None
            for value in [
                total_score,
                wellbeing_score,
                engagement_score,
                provider_support_score,
                safeguarding_score,
            ]
        ) or trigger_count > 0 or bool(triggered_questions)
        db_risk = derive_frontend_risk_level(total_score, safeguarding_score, trigger_count) if has_score_data else stored_risk
        has_monitoring_data = has_score_data or db_risk is not None or bool(history_raw)
        has_survey_data = has_score_data or bool(history_raw) or bool(survey_responses)

        caseload += 1

        if db_risk == "red":
            at_risk += 1
        elif db_risk == "green" and has_survey_data:
            green_risk += 1

        if not matched:
            if last_monitoring_survey_date is None:
                non_responders += 1
            else:
                survey_responded += 1

            learners.append({
                "studentId": int(student_meta.id),
                "studentName": row_student_name,
                "studentEmail": row_student_email,
                "coachName": row_coach_name,
                "coachEmail": row_coach_email,
                "programme": row_programme,
                "lastSurveyDate": last_monitoring_survey_date,
                "wellbeingScore": wellbeing_score,
                "engagementScore": engagement_score,
                "providerSupportScore": provider_support_score,
                "totalScore": total_score,
                "safeguardingScore": safeguarding_score,
                "riskLevel": db_risk or "green",
                "riskChange": risk_change or {"changed": False, "from": None, "to": None},
                "trend": trend_data["trend"],
                "trendDelta": trend_data["delta"],
                "recommendedAction": (
                    "Immediate safeguarding review required" if db_risk == "red"
                    else "Wellbeing follow-up recommended" if db_risk == "amber"
                    else "Routine monitoring" if has_monitoring_data
                    else "No wellbeing data yet"
                ),
                "hasOpenTicket": row_open_tickets > 0,
                "openTicketCount": row_open_tickets,
                "nonResponder": last_monitoring_survey_date is None,
                "followUpReason": "",
                "safeguardingFlag": False,
                "flaggedDomains": [],
                "hasWellbeingData": has_monitoring_data,
                "countedInSummary": has_monitoring_data,
                "triggerCount": trigger_count,
                "triggeredQuestions": triggered_questions,
                "surveyResponses": survey_responses,
                "apprenticeDashboard": {},
            })

            if last_monitoring_survey_date:
                mk = last_monitoring_survey_date[:7]
                if mk not in trend_buckets:
                    trend_buckets[mk] = {
                        "count": 0, "red_count": 0,
                        "amber_count": 0, "green_count": 0,
                    }

                trend_buckets[mk]["count"] += 1
                if db_risk == "red":
                    trend_buckets[mk]["red_count"] += 1
                elif db_risk == "amber":
                    trend_buckets[mk]["amber_count"] += 1
                elif db_risk == "green":
                    trend_buckets[mk]["green_count"] += 1

            continue

        row = matched["row"]
        follow = matched["follow"]
        suggested = matched["suggested"]
        apprentice = matched["apprentice"]

        indicators = parse_json_field(follow.get("indicators"), {})
        summary = parse_json_field(follow.get("summary"), {})
        issues = parse_json_field(follow.get("issues"), {})

        learner_name = (
            row_student_name
            or follow.get("learnerName")
            or suggested.get("learnerName")
            or apprentice.get("learnerName")
            or "Unknown learner"
        )

        last_survey_date = safe_date(
            indicators.get("lastSurveyDate")
            or apprentice.get("lastSurveyDate")
        )

        urgency = follow.get("urgency") or ""
        safeguarding_flag = bool(indicators.get("safeguardingFlag"))
        risk_score = safe_int(follow.get("riskScore"), 0)

        # Prefer DB risk_level; fall back to computed value from urgency
        risk_level = db_risk or map_urgency_to_risk(urgency, safeguarding_flag=safeguarding_flag)

        if last_survey_date is None and last_monitoring_survey_date is not None:
            last_survey_date = last_monitoring_survey_date

        if db_risk is None:
            if risk_level == "red":
                at_risk += 1
            elif risk_level == "green" and (last_survey_date is not None or has_survey_data):
                green_risk += 1

        if last_survey_date is None:
            non_responders += 1
        else:
            survey_responded += 1

        learners.append({
            "studentId": int(student_meta.id),
            "studentName": learner_name,
            "studentEmail": row_student_email,
            "coachName": row_coach_name,
            "coachEmail": row_coach_email,
            "programme": row_programme,
            "lastSurveyDate": last_survey_date,
            "wellbeingScore": wellbeing_score,
            "engagementScore": engagement_score,
            "providerSupportScore": provider_support_score,
            "totalScore": total_score,
            "safeguardingScore": safeguarding_score,
            "trend": trend_data["trend"],
            "trendDelta": trend_data["delta"],
            "riskLevel": risk_level,
            "riskChange": risk_change or {"changed": False, "from": None, "to": None},
            "recommendedAction": summary.get("cardTitle") or "Follow up required",
            "hasOpenTicket": row_open_tickets > 0,
            "openTicketCount": row_open_tickets,
            "nonResponder": last_survey_date is None,
            "followUpReason": summary.get("followUpReason") or "",
            "safeguardingFlag": safeguarding_flag,
            "flaggedDomains": issues.get("flaggedDomains") or [],
            "hasWellbeingData": True,
            "countedInSummary": True,
            "triggerCount": trigger_count,
            "triggeredQuestions": triggered_questions,
            "surveyResponses": survey_responses,
            "apprenticeDashboard": {} if compact else (apprentice or {}),
        })

        followup_key = f"{student_unique_key}|{summary.get('cardTitle') or ''}|{summary.get('followUpReason') or ''}"
        if followup_key not in seen_followups:
            seen_followups.add(followup_key)

            follow_ups.append({
                "id": str(row.wellbeing_record_id),
                "priority": map_urgency_to_priority(urgency),
                "title": summary.get("cardTitle") or "Coach follow-up required",
                "learnerName": learner_name,
                "learnerEmail": row_student_email,
                "coachName": row_coach_name,
                "coachEmail": row_coach_email,
                "dueDate": "Within 24 hours" if str(urgency).strip().lower() == "critical" else "Review soon",
                "reason": summary.get("followUpReason") or "",
            })

        actions = parse_json_field(suggested.get("actions"), [])
        valid_actions = [a for a in actions if isinstance(a, dict)]
        if valid_actions and student_unique_key not in seen_actions:
            seen_actions.add(student_unique_key)
            top_urgency = (suggested.get("urgency") or follow.get("urgency") or urgency or "").strip().lower()
            suggested_actions.append({
                "id": str(row.wellbeing_record_id),
                "urgency": top_urgency,
                "priority": map_urgency_to_priority(top_urgency),
                "learnerName": learner_name,
                "learnerEmail": row_student_email,
                "coachName": row_coach_name,
                "coachEmail": row_coach_email,
                "actions": [
                    {
                        "id": a.get("id") or f"{row.wellbeing_record_id}-{i}",
                        "title": a.get("title") or a.get("bulletTitle") or "Action",
                        "description": a.get("reason") or a.get("bulletText") or "",
                        "priority": map_urgency_to_priority(a.get("urgency") or a.get("priority") or top_urgency),
                        "actionType": a.get("actionType") or "",
                        "recommendedOwner": a.get("recommendedOwner") or "",
                        "timeline": a.get("suggestedTimeline") or "",
                        "category": a.get("category") or a.get("actionType") or "",
                    }
                    for i, a in enumerate(valid_actions)
                ],
            })

        # Build per-month buckets from history_json (one entry per student per month)
        history_raw = getattr(student_meta, "history_json", None) or []
        history_entries = history_raw if isinstance(history_raw, list) else []

        parsed_history = []
        for e in history_entries:
            if isinstance(e, str):
                try:
                    e = json.loads(e)
                except Exception:
                    continue
            if isinstance(e, dict):
                parsed_history.append(e)

        if parsed_history:
            # Group by month, keep latest entry per month to avoid duplicates
            month_entries: dict = {}
            for entry in parsed_history:
                entry_date = safe_date(
                    entry.get("submitted_at") or entry.get("date") or entry.get("timestamp")
                )
                if not entry_date:
                    continue
                mk = entry_date[:7]
                existing = month_entries.get(mk)
                existing_date = safe_date(
                    (existing or {}).get("submitted_at") or
                    (existing or {}).get("date") or
                    (existing or {}).get("timestamp")
                ) if existing else ""
                if not existing or entry_date > (existing_date or ""):
                    month_entries[mk] = entry

            for mk, entry in month_entries.items():
                entry_risk = (
                    map_db_risk_level(entry.get("risk_level"))
                    or map_urgency_to_risk(entry.get("urgency") or "", safeguarding_flag=False)
                    or risk_level
                )

                if mk not in trend_buckets:
                    trend_buckets[mk] = {
                        "count": 0, "red_count": 0,
                        "amber_count": 0, "green_count": 0,
                    }

                trend_buckets[mk]["count"] += 1
                if entry_risk == "red":
                    trend_buckets[mk]["red_count"] += 1
                elif entry_risk == "amber":
                    trend_buckets[mk]["amber_count"] += 1
                else:
                    trend_buckets[mk]["green_count"] += 1

        elif last_survey_date:
            # Fallback: no history — use last known survey date + current risk
            mk = last_survey_date[:7]
            if mk not in trend_buckets:
                trend_buckets[mk] = {
                    "count": 0, "red_count": 0,
                    "amber_count": 0, "green_count": 0,
                }
            trend_buckets[mk]["count"] += 1
            if risk_level == "red":
                trend_buckets[mk]["red_count"] += 1
            elif risk_level == "amber":
                trend_buckets[mk]["amber_count"] += 1
            else:
                trend_buckets[mk]["green_count"] += 1

    learners.sort(
        key=lambda item: (
            0 if item.get("hasWellbeingData") else 1,
            str(item.get("studentName") or "").lower(),
        )
    )

    trends = []
    for month_key in sorted(trend_buckets.keys()):
        item = trend_buckets[month_key]
        trends.append({
            "month": month_key,
            "total": item["count"],
            "red": item["red_count"],
            "amber": item["amber_count"],
            "green": item["green_count"],
        })

    data = {
        "summary": {
            "caseload": caseload_count,
            "activeLearners": active_learner_count,
            "atRisk": at_risk,
            "greenRisk": green_risk,
            "nonResponders": non_responders,
            "openTickets": open_tickets_total,
            "surveyResponded": survey_responded,
            "avgWellbeing": round(wellbeing_score_total / wellbeing_score_count, 1) if wellbeing_score_count else None,
        },
        "learners": learners,
        "trends": trends,
        "followUps": follow_ups[:20],
        "suggestedActions": suggested_actions[:20],
    }
    return Response(data)

@api_view(["PATCH", "DELETE"])
@permission_classes([IsAuthenticated])
def update_support_ticket(request, ticket_id):
    user = request.user
    profile = getattr(user, "profile", None)
    role = (getattr(profile, "role", "") or "").strip().lower()

    if role not in ["coach", "qa"]:
        return Response({"detail": "Forbidden"}, status=status.HTTP_403_FORBIDDEN)

    ticket = SupportTicket.objects.using("wellbeing").filter(id=ticket_id).first()
    if not ticket:
        return Response({"detail": "Ticket not found"}, status=status.HTTP_404_NOT_FOUND)

    ticket.refresh_from_db(using="wellbeing")

    original_details = _strip_manual_urgency_override(getattr(ticket, "details", "") or "")
    is_auto_ticket = original_details.startswith("Auto-generated ticket from wellbeing survey.")

    if request.method == "DELETE":
        if role != "qa":
            return Response({"detail": "Forbidden"}, status=status.HTTP_403_FORBIDDEN)
        wellbeing_record_id = getattr(ticket, "wellbeing_record_id", None)
        ticket.delete(using="wellbeing")
        if wellbeing_record_id:
            WellbeingSafeguardingMonitoringSystem.objects.using("wellbeing").filter(
                id=wellbeing_record_id
            ).delete()
        _clear_wellbeing_runtime_caches()
        return Response({"detail": "Ticket deleted"}, status=status.HTTP_204_NO_CONTENT)

    if role == "coach":
        coach_email = (getattr(user, "email", "") or "").strip().lower()
        if not coach_email:
            return Response({"detail": "Forbidden"}, status=status.HTTP_403_FORBIDDEN)
        if not SupportTicket.objects.using("wellbeing").filter(
            _support_ticket_coach_filter(coach_email),
            id=ticket.id,
        ).exists():
            return Response({"detail": "Forbidden"}, status=status.HTTP_403_FORBIDDEN)

    valid_statuses = [
        "open", "new", "under review", "assigned", "awaiting information",
        "action in progress", "follow-up scheduled", "support plan active",
        "escalated", "external referral made", "outcome recorded",
        "closed", "reopened",
    ]
    valid_urgencies = ["low", "medium", "high", "urgent"]
    valid_ticket_types = ["wellbeing", "safeguarding"]
    valid_contacts = ["email", "phone"]

    update_fields = []
    response_data = {"id": ticket.id}
    activity_messages = []
    original_status = (getattr(ticket, "status", "") or "").strip().lower()
    original_urgency = (getattr(ticket, "urgency", "") or "").strip().lower()

    CLOSED_STATUSES = {"closed", "outcome recorded"}

    new_status = (request.data.get("status") or "").strip().lower()
    if new_status:
        if new_status not in valid_statuses:
            return Response(
                {"detail": f"Invalid status. Valid: {', '.join(valid_statuses)}"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        ticket.status = new_status
        update_fields.append("status")
        response_data["status"] = new_status
        if new_status != original_status:
            activity_messages.append(
                f"Status changed from {_format_activity_value(original_status)} to {_format_activity_value(new_status)}"
            )

        # Auto-compute days_to_close when ticket is closed for the first time
        if new_status in CLOSED_STATUSES and ticket.days_to_close is None:
            created = ticket.created_at
            if created:
                delta = (timezone.now() - created).days
                ticket.days_to_close = max(delta, 0)
                update_fields.append("days_to_close")
                response_data["daysToClose"] = ticket.days_to_close

    new_urgency = (request.data.get("urgency") or "").strip().lower()
    if new_urgency:
        if new_urgency not in valid_urgencies:
            return Response({"detail": f"Invalid urgency."}, status=status.HTTP_400_BAD_REQUEST)
        ticket.urgency = new_urgency
        update_fields.append("urgency")
        response_data["urgency"] = new_urgency
        if new_urgency != original_urgency:
            old_risk = _ticket_risk_from_urgency(original_urgency)
            new_risk = _ticket_risk_from_urgency(new_urgency)
            if old_risk != new_risk:
                activity_messages.append(
                    f"Risk changed from {_format_activity_value(old_risk)} to {_format_activity_value(new_risk)}"
                )
            else:
                activity_messages.append(
                    f"Urgency changed from {_format_activity_value(original_urgency)} to {_format_activity_value(new_urgency)}"
                )

    new_subject = (request.data.get("subject") or "").strip()
    if new_subject:
        ticket.subject = new_subject
        update_fields.append("subject")
        response_data["subject"] = new_subject

    new_details = request.data.get("details")
    if new_details is not None:
        ticket.details = _strip_manual_urgency_override(new_details)
        update_fields.append("details")
        response_data["details"] = ticket.details

    new_ticket_type = (request.data.get("ticket_type") or "").strip().lower()
    if new_ticket_type:
        if new_ticket_type not in valid_ticket_types:
            return Response({"detail": "Invalid ticket_type."}, status=status.HTTP_400_BAD_REQUEST)
        ticket.ticket_type = new_ticket_type
        update_fields.append("ticket_type")
        response_data["ticket_type"] = new_ticket_type

    new_preferred_contact = (request.data.get("preferred_contact") or "").strip().lower()
    if new_preferred_contact:
        if new_preferred_contact not in valid_contacts:
            return Response({"detail": "Invalid preferred_contact."}, status=status.HTTP_400_BAD_REQUEST)
        ticket.preferred_contact = new_preferred_contact
        update_fields.append("preferred_contact")
        response_data["preferred_contact"] = new_preferred_contact

    if "assigned_owner" in request.data:
        ticket.assigned_owner = (request.data.get("assigned_owner") or "").strip()
        update_fields.append("assigned_owner")
        response_data["assigned_owner"] = ticket.assigned_owner

    if new_urgency and is_auto_ticket:
        ticket.details = _details_with_manual_urgency_override(ticket.details or original_details, new_urgency)
        if "details" not in update_fields:
            update_fields.append("details")
        response_data["details"] = _strip_manual_urgency_override(ticket.details)

    if not update_fields:
        return Response({"detail": "No valid fields to update."}, status=status.HTTP_400_BAD_REQUEST)

    if _append_ticket_activity_notes(ticket, activity_messages, _request_actor_label(request)):
        update_fields.append("notes")
        response_data["notesCount"] = _ticket_case_note_count(ticket.notes)

    ticket.updated_at = timezone.now()
    update_fields.append("updated_at")
    ticket.save(update_fields=update_fields)
    _clear_wellbeing_runtime_caches()

    return Response(response_data)


# get tickets
@api_view(["GET"])
@permission_classes([IsAuthenticated])
def support_tickets_list(request):
    user = request.user
    profile = getattr(user, "profile", None)
    role = (getattr(profile, "role", "") or "").strip().lower()

    if role not in ["qa", "coach"]:
        return Response({"detail": "Forbidden"}, status=status.HTTP_403_FORBIDDEN)

    # Attachments can contain large data URLs; the list only needs their count.
    base_qs = (SupportTicket.objects.using("wellbeing")
               .filter(is_archived__in=[False, None]).defer("evidence")
               .annotate(evidence_count_db=RawSQL(
                   "CASE WHEN jsonb_typeof(evidence::jsonb) = 'array' "
                   "THEN jsonb_array_length(evidence::jsonb) ELSE 0 END", [],
                   output_field=IntegerField(),
               )))

    coach_email_filter = (request.query_params.get("coach_email") or "").strip().lower()
    cache_key = (
        role,
        (getattr(user, "email", "") or "").strip().lower() if role == "coach" else coach_email_filter,
    )
    cached = _SUPPORT_TICKETS_LIST_CACHE.get(cache_key)
    now = time.monotonic()
    if cached and now < cached.get("expires_at", 0):
        return Response(cached["data"])

    qs = base_qs.order_by("-created_at", "-id")

    if role == "coach":
        coach_email = (getattr(user, "email", "") or "").strip().lower()
        if coach_email:
            qs = qs.filter(_support_ticket_coach_filter(coach_email))
        else:
            qs = qs.none()
    else:
        qs = qs.filter(_support_ticket_coach_filter(coach_email_filter))

    rows = list(qs)
    rows_by_id = {row.id: row for row in rows}
    ticket_record_ids = [
        row.wellbeing_record_id
        for row in rows
        if getattr(row, "wellbeing_record_id", None)
    ]
    ticket_emails = [
        (getattr(row, "email", "") or "").strip()
        for row in rows
        if (getattr(row, "email", "") or "").strip()
    ]
    monitoring_filter = Q()
    if ticket_record_ids:
        monitoring_filter |= Q(id__in=ticket_record_ids)
    ticket_email_values = _email_lookup_values(ticket_emails)
    if ticket_email_values:
        monitoring_filter |= Q(learner_email__in=ticket_email_values)
    monitoring_records = (
        list(
            WellbeingSafeguardingMonitoringSystem.objects.using("wellbeing")
            .only(
                "id",
                "learner_name",
                "learner_email",
                "programme",
                "coach_name",
                "coach_email",
                "total_score",
                "safeguarding_vulnerability_score",
                "trigger_count",
            )
            .filter(monitoring_filter)
        )
        if monitoring_filter
        else []
    )
    monitoring_records.sort(key=lambda item: getattr(item, "id", 0) or 0, reverse=True)
    monitoring_by_id = {item.id: item for item in monitoring_records}
    monitoring_by_email = {}
    for item in monitoring_records:
        email = (getattr(item, "learner_email", "") or "").strip().lower()
        if email and email not in monitoring_by_email:
            monitoring_by_email[email] = item

    auto_records = {}
    for row in rows:
        row_learner_record = monitoring_by_id.get(getattr(row, "wellbeing_record_id", None))
        if not row_learner_record:
            row_learner_record = monitoring_by_email.get((getattr(row, "email", "") or "").strip().lower())
        row_details = _strip_manual_urgency_override(getattr(row, "details", "") or "")
        if (
            row_learner_record
            and row_details.startswith("Auto-generated ticket from wellbeing survey.")
        ):
            auto_records[row_learner_record.id] = row_learner_record
    auto_question_map = _load_ticket_risk_inputs(auto_records)

    tickets = []
    total = 0
    open_count = 0
    red_risk = 0
    escalated = 0
    closed = 0

    for row in rows:
        learner_record = monitoring_by_id.get(getattr(row, "wellbeing_record_id", None))
        if not learner_record:
            learner_record = monitoring_by_email.get((getattr(row, "email", "") or "").strip().lower())

        stored_urgency = (getattr(row, "urgency", "") or "").strip().lower()
        urgency = stored_urgency
        ticket_type = (getattr(row, "ticket_type", "") or "").strip()
        subject = (getattr(row, "subject", "") or "").strip()
        raw_details = getattr(row, "details", "") or ""
        manual_urgency_override = _extract_manual_urgency_override(raw_details)
        stored_details = _strip_manual_urgency_override(raw_details)
        is_auto_wellbeing_ticket = (
            learner_record
            and stored_details.startswith("Auto-generated ticket from wellbeing survey.")
        )
        details_override = None
        if is_auto_wellbeing_ticket:
            submission_json = getattr(learner_record, "submission_json", None)
            if submission_json:
                triggered_questions = compute_true_triggered_questions_from_submission(
                    submission_json,
                    auto_question_map,
                )
            else:
                triggered_questions = extract_triggered_questions(getattr(learner_record, "triggered_questions", None))

            context = derive_auto_ticket_context(learner_record, triggered_questions)
            urgency = manual_urgency_override or context["urgency"]
            # Always respect the stored ticket_type — re-computation is only for urgency/risk.
            # A new safeguarding finding should create a new ticket, not mutate an existing one.
            ticket_type = (getattr(row, "ticket_type", "") or "wellbeing").strip()
            subject = "Safeguarding risk review required" if ticket_type == "safeguarding" else "Wellbeing follow-up required"
            details_override = build_auto_ticket_details_from_monitoring(
                learner_record,
                triggered_questions,
                urgency_override=manual_urgency_override,
            )
        status_value = (getattr(row, "status", "") or "").strip().lower()

        risk = "green"
        if urgency in ["urgent", "high"]:
            risk = "red"
        elif urgency in ["medium", "moderate"]:
            risk = "amber"

        if is_active_ticket_status(status_value):
            open_count += 1
        if status_value == "escalated":
            escalated += 1
        if status_value in CLOSED_TICKET_STATUSES:
            closed += 1
        if risk == "red":
            red_risk += 1

        total += 1

        # Decode "Name||Role" from created_by field
        raw_created_by = (getattr(row, "created_by", "") or "").strip()
        submitted_by = (getattr(row, "submitted_by", "") or "").strip()
        learner_full_name = (getattr(row, "full_name", "") or "").strip()

        if not raw_created_by and submitted_by:
            # Ticket submitted by the learner themselves — created_by is empty
            display_source = submitted_by.capitalize()
            display_created_by = learner_full_name or submitted_by.capitalize()
        elif raw_created_by.lower() in ("system", "automatic"):
            display_created_by = raw_created_by.capitalize()
            display_source = "System"
        elif "||" in raw_created_by:
            cb_parts = raw_created_by.split("||", 1)
            name_part = cb_parts[0].strip()
            role_part = cb_parts[1].strip() if len(cb_parts) > 1 else "Coach"
            # If stored name is an email, show just the local part formatted as a name
            if "@" in name_part:
                name_part = name_part.split("@")[0].replace(".", " ").replace("_", " ").title()
            display_created_by = name_part or "-"
            display_source = role_part or "Coach"
        else:
            name_part = raw_created_by
            if "@" in name_part:
                name_part = name_part.split("@")[0].replace(".", " ").replace("_", " ").title()
            display_created_by = name_part or "-"
            display_source = "Coach" if name_part else "-"

        details = details_override or stored_details
        programme = (getattr(learner_record, "programme", "") or "").strip() if learner_record else ""
        coach_name = (
            (getattr(row, "coach_name", "") or "").strip()
            or ((getattr(learner_record, "coach_name", "") or "").strip() if learner_record else "")
        )
        coach_email = (
            (getattr(row, "coach_email", "") or "").strip().lower()
            or ((getattr(learner_record, "coach_email", "") or "").strip().lower() if learner_record else "")
        )

        tickets.append({
            "id": row.id,
            "ticketCode": f"TKT-{row.id:03d}",
            "wellbeingRecordId": getattr(row, "wellbeing_record_id", None),
            "learnerName": (getattr(row, "full_name", "") or "").strip(),
            "learnerEmail": (getattr(row, "email", "") or "").strip(),
            "programme": programme,
            "coachName": coach_name,
            "coachEmail": coach_email,
            "type": ticket_type or "Support",
            "risk": risk,
            "createdAt": safe_dt_iso(getattr(row, "created_at", None)),
            "createdBy": display_created_by,
            "source": display_source,
            "status": status_value or "open",
            "daysOpen": 0,
            "daysToClose": getattr(row, "days_to_close", None),
            "closedAt": safe_dt_iso(getattr(row, "updated_at", None)) if status_value in {"closed", "outcome recorded"} else None,
            "subject": subject,
            "details": details,
            "urgency": urgency or "medium",
            "preferredContact": (getattr(row, "preferred_contact", "") or "").strip(),
            "notes": [],
            "evidence": [],
            "notesCount": _ticket_case_note_count(getattr(row, "notes", None)),
            "evidenceCount": row.evidence_count_db,
            "assignedOwner": (getattr(row, "assigned_owner", "") or "").strip(),
        })

    now_dt = timezone.now()
    now = now_dt.date()

    cur_month = now_dt.month
    cur_year  = now_dt.year
    last_month      = cur_month - 1 if cur_month > 1 else 12
    last_month_year = cur_year if cur_month > 1 else cur_year - 1

    # AVG CLOSE TIME: days from created_at to close, per month bucket
    # all_close_vals  — every closed ticket (for overall avg shown on card)
    # close_buckets   — grouped by month (for delta: this month vs last month)
    all_close_vals = []
    close_buckets  = {}   # {YYYY-MM: [days, ...]}

    CLOSED_STATUSES = {"closed", "outcome recorded"}

    for item in tickets:
        created_at_str = item.get("createdAt")
        try:
            created_date = datetime.fromisoformat(created_at_str.replace("Z", "+00:00")).date() if created_at_str else now
        except Exception:
            created_date = now

        status_val = (item.get("status") or "").strip().lower()
        if status_val in CLOSED_STATUSES:
            # Freeze days counter: prefer days_to_close, then updated_at-created_at, never today
            frozen = item.get("daysToClose")
            if frozen is None:
                closed_at_str = item.get("closedAt")
                if closed_at_str:
                    try:
                        closed_date = datetime.fromisoformat(closed_at_str.replace("Z", "+00:00")).date()
                        frozen = max((closed_date - created_date).days, 0)
                    except Exception:
                        frozen = 0
                else:
                    frozen = 0
            item["daysOpen"] = frozen
        else:
            item["daysOpen"] = max((now - created_date).days, 0)

        if status_val not in CLOSED_STATUSES:
            continue

        # Prefer explicit days_to_close field; fall back to updated_at - created_at
        dtc = item.get("daysToClose")
        if dtc is not None and dtc >= 0:
            close_val = dtc
        else:
            raw_row = rows_by_id.get(item.get("id"))
            updated_at_raw = getattr(raw_row, "updated_at", None) if raw_row else None
            if updated_at_raw:
                try:
                    updated_date = updated_at_raw.date() if hasattr(updated_at_raw, "date") else \
                        datetime.fromisoformat(str(updated_at_raw).replace("Z", "+00:00")).date()
                    close_val = max((updated_date - created_date).days, 0)
                except Exception:
                    close_val = None
            else:
                close_val = None

        if close_val is None:
            continue

        all_close_vals.append(close_val)
        mk = f"{created_date.year}-{created_date.month:02d}"
        close_buckets.setdefault(mk, []).append(close_val)

    def _avg_list(vals):
        return round(sum(vals) / len(vals), 1) if vals else None

    def _avg_bucket(bucket, year, month):
        key = f"{year}-{month:02d}"
        vals = bucket.get(key, [])
        return round(sum(vals) / len(vals), 1) if vals else None

    def _delta(cur, last):
        if cur is None or last is None:
            return None
        return round(cur - last, 1)

    avg_close_all  = _avg_list(all_close_vals)
    avg_close_cur  = _avg_bucket(close_buckets, cur_year,        cur_month)
    avg_close_last = _avg_bucket(close_buckets, last_month_year, last_month)

    data = {
        "summary": {
            "total":         total,
            "open":          open_count,
            "redRisk":       red_risk,
            "escalated":     escalated,
            "closed":        closed,
            "avgCloseDays":  avg_close_all,
            "avgCloseDelta": _delta(avg_close_cur, avg_close_last),
        },
        "tickets": tickets,
    }
    _SUPPORT_TICKETS_LIST_CACHE[cache_key] = {
        "expires_at": time.monotonic() + 30,
        "data": data,
    }
    return Response(data)


def _check_ticket_access(request, ticket_id):
    user = request.user
    profile = getattr(user, "profile", None)
    role = (getattr(profile, "role", "") or "").strip().lower()

    if role not in ["coach", "qa"]:
        return None, Response({"detail": "Forbidden"}, status=status.HTTP_403_FORBIDDEN)

    ticket = SupportTicket.objects.using("wellbeing").filter(id=ticket_id).first()
    if not ticket:
        return None, Response({"detail": "Ticket not found"}, status=status.HTTP_404_NOT_FOUND)

    ticket.refresh_from_db(using="wellbeing")

    if role == "coach":
        coach_email = (getattr(user, "email", "") or "").strip().lower()
        if not coach_email:
            return None, Response({"detail": "Forbidden"}, status=status.HTTP_403_FORBIDDEN)
        if not SupportTicket.objects.using("wellbeing").filter(
            _support_ticket_coach_filter(coach_email),
            id=ticket.id,
        ).exists():
            return None, Response({"detail": "Forbidden"}, status=status.HTTP_403_FORBIDDEN)

    return ticket, None


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def archive_ticket(request, ticket_id):
    ticket, err = _check_ticket_access(request, ticket_id)
    if err:
        return err
    ticket.is_archived = True
    ticket.save(using="wellbeing", update_fields=["is_archived"])
    _clear_wellbeing_runtime_caches()
    return Response({"detail": "Ticket archived"})


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def restore_ticket(request, ticket_id):
    ticket, err = _check_ticket_access(request, ticket_id)
    if err:
        return err
    ticket.is_archived = False
    ticket.save(using="wellbeing", update_fields=["is_archived"])
    _clear_wellbeing_runtime_caches()
    return Response({"detail": "Ticket restored"})


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def archived_tickets_list(request):
    user = request.user
    profile = getattr(user, "profile", None)
    role = (getattr(profile, "role", "") or "").strip().lower()

    if role not in ["qa", "coach"]:
        return Response({"detail": "Forbidden"}, status=status.HTTP_403_FORBIDDEN)

    base_qs = SupportTicket.objects.using("wellbeing").filter(is_archived=True)
    qs = base_qs.order_by("-created_at", "-id")

    if role == "coach":
        coach_email = (getattr(user, "email", "") or "").strip().lower()
        qs = qs.filter(_support_ticket_coach_filter(coach_email)) if coach_email else qs.none()
    else:
        coach_email_filter = (request.query_params.get("coach_email") or "").strip().lower()
        qs = qs.filter(_support_ticket_coach_filter(coach_email_filter))

    tickets = []
    for row in qs:
        raw_created_by = (getattr(row, "created_by", "") or "").strip()
        if "||" in raw_created_by:
            display_created_by = raw_created_by.split("||", 1)[0].strip() or "-"
        else:
            display_created_by = raw_created_by or "-"

        tickets.append({
            "id": row.id,
            "ticketCode": f"TKT-{row.id:03d}",
            "learnerName": (getattr(row, "full_name", "") or "").strip(),
            "learnerEmail": (getattr(row, "email", "") or "").strip(),
            "coachName": (getattr(row, "coach_name", "") or "").strip(),
            "coachEmail": (getattr(row, "coach_email", "") or "").strip().lower(),
            "type": (getattr(row, "ticket_type", "") or "").strip() or "Support",
            "urgency": (getattr(row, "urgency", "") or "").strip() or "medium",
            "status": (getattr(row, "status", "") or "").strip() or "open",
            "subject": (getattr(row, "subject", "") or "").strip(),
            "createdAt": safe_dt_iso(getattr(row, "created_at", None)),
            "createdBy": display_created_by,
            "assignedOwner": (getattr(row, "assigned_owner", "") or "").strip(),
        })

    return Response({"tickets": tickets})


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def ticket_survey_responses(request, ticket_id):
    ticket, err = _check_ticket_access(request, ticket_id)
    if err:
        return err

    learner = None
    if ticket.wellbeing_record_id:
        learner = WellbeingSafeguardingMonitoringSystem.objects.using("wellbeing").filter(
            id=ticket.wellbeing_record_id
        ).first()
    if not learner and ticket.email:
        learner = WellbeingSafeguardingMonitoringSystem.objects.using("wellbeing").filter(
            learner_email__iexact=ticket.email.strip()
        ).first()

    if not learner:
        return Response({"responses": []})

    question_map = _active_question_map()
    responses = extract_survey_responses_for_report(
        getattr(learner, "submission_json", None),
        question_map,
    )
    return Response({"responses": responses})


@api_view(["GET", "POST"])
@permission_classes([IsAuthenticated])
def ticket_notes(request, ticket_id):
    ticket, err = _check_ticket_access(request, ticket_id)
    if err:
        return err

    notes = _ensure_list(ticket.notes)

    if request.method == "GET":
        return Response(notes)

    note_text = (request.data.get("note") or "").strip()
    if not note_text:
        return Response({"detail": "note is required"}, status=status.HTTP_400_BAD_REQUEST)

    new_note = {
        "id": uuid.uuid4().hex,
        "note": note_text,
        "created_by": (getattr(request.user, "email", "") or "").strip(),
        "created_at": timezone.now().isoformat(),
    }
    notes.append(new_note)
    ticket.notes = notes
    ticket.updated_at = timezone.now()
    ticket.save(update_fields=["notes", "updated_at"])
    _clear_wellbeing_runtime_caches()

    return Response(new_note, status=status.HTTP_201_CREATED)


@api_view(["GET", "POST"])
@permission_classes([IsAuthenticated])
def ticket_evidence(request, ticket_id):
    ticket, err = _check_ticket_access(request, ticket_id)
    if err:
        return err

    evidence = _ensure_list(ticket.evidence)

    if request.method == "GET":
        return Response(evidence)

    description = (request.data.get("description") or "").strip()
    file_url = (request.data.get("file_url") or "").strip()
    file_name = (request.data.get("file_name") or "").strip()
    mime_type = (request.data.get("mime_type") or "").strip()
    data_url = (request.data.get("data_url") or "").strip()

    new_ev = {
        "id": uuid.uuid4().hex,
        "description": description,
        "file_url": file_url,
        "url": file_url,
        "file_name": file_name,
        "mime_type": mime_type,
        "data_url": data_url,
        "created_by": (getattr(request.user, "email", "") or "").strip(),
        "created_at": timezone.now().isoformat(),
    }
    evidence.append(new_ev)
    ticket.evidence = evidence
    ticket.updated_at = timezone.now()
    ticket.save(update_fields=["evidence", "updated_at"])
    _clear_wellbeing_runtime_caches()

    return Response(new_ev, status=status.HTTP_201_CREATED)


def _parse_json_field(value):
    """Safely parse a JSON field that may be a string, dict, or None."""
    if value is None:
        return {}
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            result = json.loads(value)
            return result if isinstance(result, dict) else {}
        except (json.JSONDecodeError, ValueError):
            return {}
    return {}


def _first_present(*values):
    for value in values:
        if value is not None and value != "":
            return value
    return None


def _normalise_onboarding_risk(value):
    v = (str(value or "").strip().lower()).replace("_", " ")
    if v == "very high":
        return "Very High"
    if v in {"high", "red"}:
        return "High"
    if v in {"moderate", "medium", "amber"}:
        return "Moderate"
    if v in {"low", "green"}:
        return "Low"
    return ""


def _onboarding_risk_rank(level):
    v = _normalise_onboarding_risk(level)
    if v == "Very High":
        return 4
    if v == "High":
        return 3
    if v == "Moderate":
        return 2
    if v == "Low":
        return 1
    return 0


def _onboarding_system_tier_from_risk(level):
    v = _normalise_onboarding_risk(level)
    if v == "Very High":
        return 4
    if v == "High":
        return 3
    if v == "Moderate":
        return 2
    if v == "Low":
        return 1
    return None


def _normalise_onboarding_tier(value):
    if value is None or value == "":
        return None
    try:
        tier = int(value)
    except (TypeError, ValueError):
        return None
    return tier if tier in {1, 2, 3, 4} else None


def _is_inclusion_admin(user, role: str) -> bool:
    return role in {"qa", "admin"} or getattr(user, "is_staff", False) or getattr(user, "is_superuser", False)


def _normalise_inclusion_org(value):
    return re.sub(r"[^a-z0-9]+", "", (value or "").strip().lower())


def _is_excluded_inclusion_org(value):
    return _normalise_inclusion_org(value) == "kentbusinesscollege"


def _exclude_inclusion_internal_org(qs):
    return qs.exclude(organization_name__iregex=r"^\s*kent\s*business\s*college\s*$")


def _onboarding_tier_label(tier):
    return {
        1: "Awareness",
        2: "Adaptation",
        3: "Structured Support",
        4: "Complex / Safeguarding",
    }.get(_normalise_onboarding_tier(tier), "")


def _ticket_flag_webhook_url(area="inclusion"):
    area_key = str(area or "").strip().upper().replace("-", "_").replace(" ", "_")
    env_keys = [
        f"N8N_{area_key}_FLAG_WEBHOOK_URL",
        "N8N_TICKET_FLAG_WEBHOOK_URL",
        "N8N_FLAG_TICKET_WEBHOOK_URL",
    ]
    for env_key in env_keys:
        value = os.getenv(env_key, "").strip()
        if value:
            return value
    return ""


def _post_inclusion_flag_webhook(webhook_url, payload):
    try:
        response = requests.post(
            webhook_url,
            json=payload,
            headers={"Content-Type": "application/json"},
            timeout=8,
        )
        response.raise_for_status()
    except requests.RequestException as exc:
        logger.warning("Inclusion flag webhook failed for report %s: %s", payload.get("report_id", ""), exc)


def _trigger_inclusion_flag_webhook(report, request, original_status, new_status):
    webhook_url = _ticket_flag_webhook_url("inclusion")
    if not webhook_url:
        return {"queued": False, "reason": "not_configured"}

    summary = _serialize_onboarding_report(report)
    frontend_url = os.getenv("FRONTEND_URL", "").strip().rstrip("/")
    dashboard_url = f"{frontend_url}/coach-wellbeing?view=inclusion-dashboard" if frontend_url else ""
    actor_email = (getattr(request.user, "email", "") or "").strip()
    actor_username = (getattr(request.user, "username", "") or "").strip()

    payload = {
        "event": "inclusion_ticket_flagged",
        "ticket_type": "inclusion",
        "ticket_id": str(getattr(report, "id", "")),
        "report_id": str(getattr(report, "id", "")),
        "learner_name": summary.get("learner_name", ""),
        "learner_email": summary.get("learner_email", "") or summary.get("academic_email", ""),
        "academic_email": summary.get("academic_email", ""),
        "programme": summary.get("programme", ""),
        "organisation": summary.get("organization_name", ""),
        "coach_name": summary.get("coach_name", ""),
        "coach_email": summary.get("coach_email", ""),
        "manager_name": summary.get("manager_name", ""),
        "manager_email": summary.get("manager_email", ""),
        "risk": summary.get("overall_risk_level", ""),
        "system_tier": summary.get("system_tier"),
        "system_tier_label": _onboarding_tier_label(summary.get("system_tier")),
        "progress_tier": summary.get("progress_tier"),
        "progress_tier_label": _onboarding_tier_label(summary.get("progress_tier")),
        "previous_status": original_status or "active",
        "status": new_status,
        "flagged_by": _request_actor_label(request),
        "flagged_by_email": actor_email or actor_username,
        "flagged_at": timezone.now().isoformat(),
        "dashboard_url": dashboard_url,
    }

    threading.Thread(
        target=_post_inclusion_flag_webhook,
        args=(webhook_url, payload),
        daemon=True,
    ).start()
    return {"queued": True}


def _onboarding_risk_from_percentage(value):
    pct = _number_or_none(value)
    if pct is None:
        return ""
    if pct >= 75:
        return "Very High"
    if pct >= 50:
        return "High"
    if pct >= 25:
        return "Moderate"
    return "Low"


def _score_display_parts(value):
    text = str(value or "").strip()
    if "/" not in text:
        return None, None
    left, right = text.split("/", 1)
    return _number_or_none(left.strip()), _number_or_none(right.strip())


def _onboarding_section_metrics(section):
    data = section.get("data") if isinstance(section, dict) else {}
    if not isinstance(data, dict):
        data = {}
    score = data.get("score") if isinstance(data.get("score"), dict) else {}
    ui = data.get("ui") if isinstance(data.get("ui"), dict) else {}
    raw = data.get("raw") if isinstance(data.get("raw"), dict) else {}
    raw_ai = raw.get("aiOutput") if isinstance(raw.get("aiOutput"), dict) else {}
    display_score, display_max = _score_display_parts(
        _first_present(ui.get("scoreDisplay"), data.get("scoreDisplay"), raw_ai.get("scoreDisplay"))
    )

    total = _number_or_none(_first_present(
        score.get("total"),
        score.get("score"),
        score.get("overallScore"),
        score.get("overall_score"),
        data.get("total"),
        data.get("score"),
        data.get("overallScore"),
        data.get("overall_score"),
        raw_ai.get("total"),
        raw_ai.get("totalScore"),
        raw_ai.get("total_score"),
        raw_ai.get("score"),
        raw_ai.get("overallScore"),
        raw_ai.get("overall_score"),
        display_score,
    ))
    max_score = _number_or_none(_first_present(
        score.get("max"),
        score.get("maxScore"),
        score.get("max_score"),
        score.get("overallMaxScore"),
        score.get("overall_max_score"),
        data.get("max"),
        data.get("maxScore"),
        data.get("max_score"),
        data.get("overallMaxScore"),
        data.get("overall_max_score"),
        raw_ai.get("max"),
        raw_ai.get("maxScore"),
        raw_ai.get("max_score"),
        raw_ai.get("overallMaxScore"),
        raw_ai.get("overall_max_score"),
        display_max,
    ))
    pct = _number_or_none(_first_present(
        score.get("adjustedPercentage"),
        score.get("adjusted_percentage"),
        score.get("rawPercentage"),
        score.get("raw_percentage"),
        score.get("percentage"),
        data.get("adjustedPercentage"),
        data.get("adjusted_percentage"),
        data.get("rawPercentage"),
        data.get("raw_percentage"),
        data.get("percentage"),
        raw_ai.get("adjustedPercentage"),
        raw_ai.get("adjusted_percentage"),
        raw_ai.get("rawPercentage"),
        raw_ai.get("raw_percentage"),
        raw_ai.get("percentage"),
    ))
    if pct is None and total is not None and max_score:
        pct = round((total / max_score) * 100)

    risk = _normalise_onboarding_risk(_first_present(
        score.get("riskLevel"),
        score.get("risk_level"),
        score.get("overallRiskLevel"),
        score.get("overall_risk_level"),
        score.get("risk"),
        data.get("riskLevel"),
        data.get("risk_level"),
        data.get("overallRiskLevel"),
        data.get("overall_risk_level"),
        ui.get("badge"),
        ui.get("riskBadge"),
        ui.get("riskLevel"),
        raw_ai.get("riskLevel"),
        raw_ai.get("risk_level"),
        raw_ai.get("overallRiskLevel"),
        raw_ai.get("overall_risk_level"),
        raw_ai.get("risk"),
        data.get("badge"),
        section.get("badge") if isinstance(section, dict) else None,
    )) or _onboarding_risk_from_percentage(pct)

    return {
        "score": total,
        "max": max_score,
        "percentage": pct,
        "risk": risk,
    }


def _derive_onboarding_overview(overview, section_progress):
    done_sections = [
        section for section in section_progress
        if isinstance(section, dict) and section.get("done") and section.get("data")
    ]
    metrics = [_onboarding_section_metrics(section) for section in done_sections]
    scored = [
        item for item in metrics
        if item.get("score") is not None and item.get("max")
    ]

    total_score = None
    max_score = None
    percentage = None
    if scored:
        total_score = sum(float(item["score"]) for item in scored)
        max_score = sum(float(item["max"]) for item in scored)
        percentage = round((total_score / max_score) * 100) if max_score else None

    highest_risk = ""
    for item in metrics:
        risk = item.get("risk") or ""
        if _onboarding_risk_rank(risk) > _onboarding_risk_rank(highest_risk):
            highest_risk = risk

    overview = overview if isinstance(overview, dict) else {}
    risk = _normalise_onboarding_risk(_first_present(
        overview.get("overallRiskLevel"),
        overview.get("riskLevel"),
        highest_risk,
    ))

    return {
        "overallRiskLevel": risk,
        "overallScore": _compact_number(_first_present(overview.get("overallScore"), total_score)),
        "overallMaxScore": _compact_number(_first_present(overview.get("overallMaxScore"), max_score)),
        "percentage": _compact_number(_first_present(
            overview.get("rawPercentage"),
            overview.get("adjustedPercentage"),
            overview.get("percentage"),
            percentage,
        )),
    }


def _extract_onboarding_overview_fast(master_report):
    if not master_report:
        return {}
    if isinstance(master_report, dict):
        overview = master_report.get("overview")
        return overview if isinstance(overview, dict) else {}

    text = str(master_report)
    match = re.search(r'"overview"\s*:\s*\{(?P<body>.*?)\}\s*,\s*"', text, flags=re.S)
    if not match:
        match = re.search(r'"overview"\s*:\s*\{(?P<body>.*?)\}', text, flags=re.S)
    if not match:
        return {}
    body = match.group("body")

    def number_value(name):
        item = re.search(rf'"{re.escape(name)}"\s*:\s*(-?\d+(?:\.\d+)?)', body)
        if not item:
            return None
        return _compact_number(item.group(1))

    def string_value(name):
        item = re.search(rf'"{re.escape(name)}"\s*:\s*"([^"]*)"', body)
        return item.group(1) if item else None

    return {
        "overallRiskLevel": string_value("overallRiskLevel") or string_value("riskLevel"),
        "overallScore": number_value("overallScore"),
        "overallMaxScore": number_value("overallMaxScore"),
        "rawPercentage": number_value("rawPercentage"),
        "adjustedPercentage": number_value("adjustedPercentage"),
        "percentage": number_value("percentage"),
    }


ONBOARDING_SECTION_COLS = [
    ("technology_report", "Technology"),
    ("visual_hearing_report", "Visual & Hearing"),
    ("dyslexia_report", "Dyslexia"),
    ("adhd_report", "ADHD"),
    ("social_anxiety_report", "Social Anxiety"),
    ("mood_learning_capacity_report", "Mood & Learning"),
]


def _onboarding_assigned_owner_from_notes(notes):
    if not isinstance(notes, list):
        return {"name": "", "email": ""}

    for note in reversed(notes):
        if not isinstance(note, dict):
            continue
        if _is_activity_note(note):
            continue

        created_by = (note.get("created_by") or "").strip()
        if not created_by:
            continue

        email = created_by.lower() if "@" in created_by else ""
        raw_name = created_by.split("@", 1)[0] if email else created_by
        name = _title_from_local_part(raw_name) or created_by
        return {"name": name, "email": email}

    return {"name": "", "email": ""}


def _serialize_onboarding_report(r, include_detail=False):
    if isinstance(r, InclusionTicket):
        return _serialize_inclusion_ticket(r, include_detail=include_detail)
    master = _parse_json_field(r.master_report)
    overview = master.get("overview", {}) if isinstance(master, dict) else {}
    if not isinstance(overview, dict):
        overview = {}

    section_progress = []
    response_section_progress = []
    completed_count = 0
    for col, label in ONBOARDING_SECTION_COLS:
        raw = getattr(r, col, None)
        if raw:
            completed_count += 1
            parsed = _parse_json_field(raw)
            ui = parsed.get("ui", {}) if isinstance(parsed, dict) else {}
            badge = ui.get("badge", "") if isinstance(ui, dict) else ""
            summary_text = ui.get("summary", "") or ui.get("shortSummary", "") if isinstance(ui, dict) else ""
            full_item = {
                "label": label,
                "badge": badge,
                "summary": summary_text,
                "done": True,
                "data": parsed,
            }
            section_progress.append(full_item)
            response_section_progress.append({
                **full_item,
                "data": parsed if include_detail else None,
            })
        else:
            empty_item = {
                "label": label,
                "badge": None,
                "summary": None,
                "done": False,
                "data": None,
            }
            section_progress.append(empty_item)
            response_section_progress.append(empty_item)

    derived_overview = _derive_onboarding_overview(overview, section_progress)
    system_tier = _onboarding_system_tier_from_risk(derived_overview.get("overallRiskLevel"))
    progress_tier = _normalise_onboarding_tier(getattr(r, "progress_tier", None))

    assigned_owner = _onboarding_assigned_owner_from_notes(r.notes)

    return {
        "id": r.id,
        "learner_id": r.learner_id,
        "learner_name": r.learner_name or "",
        "learner_email": r.learner_email or "",
        "academic_email": r.academic_email or "",
        "programme": r.programme or "",
        "organization_name": r.organization_name or "",
        "coach_name": r.coach_name or "",
        "coach_email": r.coach_email or "",
        "manager_name": r.manager_name or "",
        "manager_email": r.manager_email or "",
        "overall_risk_level": derived_overview.get("overallRiskLevel") or "",
        "system_tier": system_tier,
        "progress_tier": progress_tier,
        "overall_score": derived_overview.get("overallScore"),
        "overall_max_score": derived_overview.get("overallMaxScore"),
        "percentage": derived_overview.get("percentage"),
        "completed_reports": completed_count,
        "expected_reports": len(ONBOARDING_SECTION_COLS),
        "section_progress": response_section_progress,
        "master_report": master if include_detail else {},
        "status": r.status or "active",
        "assigned_owner": assigned_owner["name"],
        "assigned_owner_email": assigned_owner["email"],
        "notes_count": len(r.notes) if isinstance(r.notes, list) else 0,
        "evidence_count": len(r.evidence) if isinstance(r.evidence, list) else 0,
        "created_at": r.created_at.isoformat() if r.created_at else None,
        "updated_at": r.updated_at.isoformat() if r.updated_at else None,
    }


def _serialize_onboarding_report_summary(r):
    is_dict = isinstance(r, dict)
    get_value = r.get if is_dict else lambda key, default=None: getattr(r, key, default)
    overview = _extract_onboarding_overview_fast(get_value("master_report"))

    section_progress = []
    metric_section_progress = []
    completed_count = 0
    for col, label in ONBOARDING_SECTION_COLS:
        raw_section = get_value(col)
        done = bool(raw_section) or bool(get_value(f"{col}_done", 0))
        if done:
            completed_count += 1
        section_badge = _normalise_onboarding_risk(_first_present(
            get_value(f"{col}_ui_badge"),
            get_value(f"{col}_raw_risk_level"),
        ))
        parsed_section = _parse_json_field(raw_section) if raw_section else {}
        if not parsed_section and done:
            parsed_section = {
                "ui": {
                    "badge": section_badge,
                    "scoreDisplay": get_value(f"{col}_score_display"),
                    "adjustedPercentage": get_value(f"{col}_ui_adjusted_percentage"),
                },
                "raw": {
                    "aiOutput": {
                        "riskLevel": section_badge,
                        "totalScore": get_value(f"{col}_raw_total_score"),
                        "maxScore": get_value(f"{col}_raw_max_score"),
                    }
                },
            }
        section_progress.append({
            "label": label,
            "badge": section_badge if done else None,
            "summary": None,
            "done": done,
            "data": None,
        })
        metric_section_progress.append({
            "label": label,
            "badge": None,
            "summary": None,
            "done": done,
            "data": parsed_section if parsed_section else None,
        })

    derived_overview = _derive_onboarding_overview(overview, metric_section_progress)
    if not derived_overview.get("overallRiskLevel"):
        derived_overview = {
            **derived_overview,
            "percentage": derived_overview.get("percentage"),
            "overallScore": completed_count,
            "overallMaxScore": len(ONBOARDING_SECTION_COLS),
        }
    notes = get_value("notes") or []
    evidence = get_value("evidence") or []
    created_at = get_value("created_at")
    updated_at = get_value("updated_at")

    assigned_owner = _onboarding_assigned_owner_from_notes(notes)
    system_tier = _onboarding_system_tier_from_risk(derived_overview.get("overallRiskLevel"))
    progress_tier = _normalise_onboarding_tier(get_value("progress_tier"))

    return {
        "id": get_value("id"),
        "learner_id": get_value("learner_id"),
        "learner_name": get_value("learner_name") or "",
        "learner_email": get_value("learner_email") or "",
        "academic_email": get_value("academic_email") or "",
        "programme": get_value("programme") or "",
        "organization_name": get_value("organization_name") or "",
        "coach_name": get_value("coach_name") or "",
        "coach_email": get_value("coach_email") or "",
        "manager_name": get_value("manager_name") or "",
        "manager_email": get_value("manager_email") or "",
        "overall_risk_level": derived_overview.get("overallRiskLevel") or "",
        "system_tier": system_tier,
        "progress_tier": progress_tier,
        "overall_score": derived_overview.get("overallScore"),
        "overall_max_score": derived_overview.get("overallMaxScore"),
        "percentage": derived_overview.get("percentage"),
        "completed_reports": completed_count,
        "expected_reports": len(ONBOARDING_SECTION_COLS),
        "section_progress": section_progress,
        "master_report": {},
        "status": get_value("status") or "active",
        "assigned_owner": assigned_owner["name"],
        "assigned_owner_email": assigned_owner["email"],
        "notes_count": len(notes) if isinstance(notes, list) else 0,
        "evidence_count": len(evidence) if isinstance(evidence, list) else 0,
        "created_at": created_at.isoformat() if created_at else None,
        "updated_at": updated_at.isoformat() if updated_at else None,
    }


def _serialize_inclusion_ticket(ticket, include_detail=False):
    owner = _onboarding_assigned_owner_from_notes(ticket.notes)
    manual = {
        "subject": ticket.subject, "category": ticket.category,
        "source_report_id": ticket.source_report_id, "created_by": ticket.created_by,
        "preferred_contact": ticket.preferred_contact,
        "incident_date": ticket.incident_date.isoformat() if ticket.incident_date else None,
        "incident_time": ticket.incident_time.isoformat() if ticket.incident_time else None,
    }
    if include_detail:
        manual["details"] = ticket.details
    return {
        "id": str(ticket.id),
        **{field: getattr(ticket, field) for field in (
            "learner_id", "learner_name", "learner_email", "academic_email", "programme",
            "organization_name", "coach_name", "coach_email", "manager_name", "manager_email",
            "status", "progress_tier",
        )},
        "manual_ticket": manual,
        "overall_risk_level": ticket.risk_level,
        "system_tier": _onboarding_system_tier_from_risk(ticket.risk_level),
        "overall_score": None, "overall_max_score": None, "percentage": None,
        "completed_reports": None, "expected_reports": None, "section_progress": [],
        "master_report": {},
        "assigned_owner": owner["name"], "assigned_owner_email": owner["email"],
        "notes_count": len(ticket.notes or []), "evidence_count": len(ticket.evidence or []),
        "created_at": ticket.created_at.isoformat(), "updated_at": ticket.updated_at.isoformat(),
    }


INCLUSION_FILE_TYPES = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
    ".gif": "image/gif", ".webp": "image/webp", ".pdf": "application/pdf",
    ".doc": "application/msword",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xls": "application/vnd.ms-excel",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".ppt": "application/vnd.ms-powerpoint",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".txt": "text/plain", ".csv": "text/csv",
}


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def inclusion_ticket_learners(request):
    role = (getattr(getattr(request.user, "profile", None), "role", "") or "").strip().lower()
    if not _is_inclusion_admin(request.user, role) and role != "coach":
        return Response({"detail": "Forbidden"}, status=403)
    coach_email = (request.query_params.get("coach_email") or "").strip().lower()
    if role == "coach":
        coach_email = (getattr(request.user, "email", "") or "").strip().lower()
        if not coach_email:
            return Response({"detail": "Coach email not found"}, status=400)
    try:
        members = read_roster(coach_email)
    except DatabaseError:
        logger.exception("Could not load inclusion ticket learners")
        return Response({"detail": "Could not load learners. Please try again."}, status=503)
    learners = [{
        "id": str(member["id"]), "learner_name": member["full_name"] or "",
        "learner_email": member["email"] or "", "programme": member["programme"] or "",
        "coach_name": member["coach_name"] or "", "coach_email": (member["coach_email"] or "").strip().lower(),
    } for member in members]
    response = Response({"learners": learners})
    response["Cache-Control"] = "no-store"
    return response


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def create_inclusion_ticket(request):
    role = (getattr(getattr(request.user, "profile", None), "role", "") or "").lower()
    if not _is_inclusion_admin(request.user, role) and role != "coach":
        return Response({"detail": "Forbidden"}, status=status.HTTP_403_FORBIDDEN)
    serializer = InclusionTicketCreateSerializer(data=request.data)
    if not serializer.is_valid():
        message = " ".join(f"{key.replace('_', ' ').capitalize()}: {' '.join(map(str, errors))}"
                           for key, errors in serializer.errors.items())
        return Response({"detail": message}, status=status.HTTP_400_BAD_REQUEST)
    data = dict(serializer.validated_data)
    roster_id = data.pop("roster_learner_id", "")
    source_id = data.pop("source_report_id", None)
    member = None
    if roster_id:
        coach_email = (getattr(request.user, "email", "") or "").strip().lower() if role == "coach" else ""
        if role == "coach" and not coach_email:
            return Response({"detail": "Coach email not found"}, status=400)
        try:
            member = next((row for row in read_roster(coach_email) if str(row["id"]) == roster_id), None)
        except DatabaseError:
            return Response({"detail": "Could not verify the current caseload. Please try again."}, status=503)
        if not member:
            return Response({"detail": "Learner is not in your current caseload."}, status=403)
        # Existing screening metadata is optional; it never determines membership.
        source_filter = Q()
        email = (member["email"] or "").strip()
        if email:
            source_filter |= Q(learner_email__iexact=email) | Q(academic_email__iexact=email)
        if member["aptem_id"] is not None:
            source_filter |= Q(learner_id=member["aptem_id"])
        source = (LearnerInclusivenessReport.objects.using("wellbeing").filter(source_filter)
                  .order_by("-created_at").first()) if source_filter else None
    else:
        # Keep compatibility with already-open forms using a screening report ID.
        source, error = _check_onboarding_report_access(request, str(source_id))
        if error is not None:
            return error
        if isinstance(source, InclusionTicket):
            return Response({"detail": "Choose a learner screening report."}, status=400)
    snapshot = {field: getattr(source, field, None) or (None if field == "learner_id" else "")
                for field in ("learner_id", "learner_email", "learner_name", "academic_email",
                              "previous_emails", "programme", "organization_name", "coach_name",
                              "coach_email", "manager_name", "manager_email")}
    if member:
        snapshot.update(learner_id=member["aptem_id"], learner_name=member["full_name"] or "",
                        learner_email=(member["email"] or "").strip(), programme=member["programme"] or "",
                        coach_name=member["coach_name"] or "", coach_email=(member["coach_email"] or "").strip().lower())
    source_report_id = str(source.id) if source else ""
    identity = {"roster_learner_id": roster_id} if roster_id else {"source_report_id": source_report_id}
    ticket_id = data.pop("ticket_id")
    actor = getattr(request.user, "email", "") or request.user.username
    existing = InclusionTicket.objects.using("wellbeing").filter(id=ticket_id).first()
    if existing:
        if existing.created_by != actor or any(getattr(existing, key) != value for key, value in identity.items()):
            return Response({"detail": "Ticket reference already in use."}, status=status.HTTP_409_CONFLICT)
        return Response({"report": _serialize_inclusion_ticket(existing, include_detail=True)})

    files = request.FILES.getlist("files")
    if len(files) > 10 or sum(f.size for f in files) > 25 * 1024 * 1024:
        return Response({"detail": "Attach up to 10 files, with a total size of 25 MB."}, status=400)
    for file in files:
        extension = os.path.splitext(file.name)[1].lower()
        if extension not in INCLUSION_FILE_TYPES or (file.content_type not in ALLOWED_EVIDENCE_TYPES
                                                    and file.content_type not in ("", "application/octet-stream")):
            return Response({"detail": f"Unsupported file: {file.name}. Use images, PDF, Office, CSV or TXT."}, status=400)
        if not file.size or file.size > 10 * 1024 * 1024:
            return Response({"detail": f"{file.name}: files must be non-empty and no larger than 10 MB."}, status=400)

    description = data.pop("evidence_description", "")
    storage = FileSystemStorage(location=settings.MEDIA_ROOT, base_url=settings.MEDIA_URL)
    saved_paths = []
    try:
        with transaction.atomic(using="wellbeing"):
            # A stable client reference makes retrying a timed-out submission safe.
            ticket = InclusionTicket.objects.using("wellbeing").create(
                id=ticket_id, source_report_id=source_report_id, roster_learner_id=roster_id,
                created_by=actor, **data, **snapshot,
            )
            evidence = []
            for file in files:
                filename = get_valid_filename(os.path.basename(file.name))
                path = storage.save(f"evidence/inclusion/{ticket.id}/{uuid.uuid4().hex}_{filename}", file)
                saved_paths.append(path)
                evidence.append({
                    "id": str(uuid.uuid4()), "description": description, "file_name": file.name,
                    "file_url": request.build_absolute_uri(storage.url(path)), "mime_type": INCLUSION_FILE_TYPES[os.path.splitext(file.name)[1].lower()],
                    "size": file.size, "created_by": actor, "created_at": timezone.now().isoformat(),
                })
            ticket.evidence = evidence
            ticket.save(using="wellbeing", update_fields=["evidence", "updated_at"])
    except Exception as exc:
        for path in saved_paths:
            try:
                storage.delete(path)
            except OSError:
                logger.exception("Could not clean up failed inclusion upload")
        if isinstance(exc, IntegrityError):
            existing = InclusionTicket.objects.using("wellbeing").filter(id=ticket_id, created_by=actor, **identity).first()
            if existing:
                return Response({"report": _serialize_inclusion_ticket(existing, include_detail=True)})
        logger.exception("Inclusion ticket creation failed")
        return Response({"detail": "Could not save the ticket and evidence. Please try again."}, status=500)
    _clear_onboarding_reports_cache()
    return Response({"report": _serialize_inclusion_ticket(ticket, include_detail=True)}, status=201)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def onboarding_reports_list(request):
    user = request.user
    profile = getattr(user, "profile", None)
    role = (getattr(profile, "role", "") or "").strip().lower()

    is_admin = _is_inclusion_admin(user, role)
    if not is_admin and role != "coach":
        return Response({"detail": "Forbidden"}, status=status.HTTP_403_FORBIDDEN)

    try:
        coach_email_filter = (request.query_params.get("coach_email") or "").strip().lower()
        if role == "coach":
            coach_email_filter = (getattr(user, "email", "") or "").strip().lower()
            if not coach_email_filter:
                return Response({"detail": "Coach email not found"}, status=status.HTTP_400_BAD_REQUEST)
        archived_param = (request.query_params.get("archived") or "").strip().lower()
        show_archived = archived_param in {"1", "true", "yes"}
        base_qs = _exclude_inclusion_internal_org(LearnerInclusivenessReport.objects.using("wellbeing"))
        if show_archived:
            base_qs = base_qs.filter(is_archived=True)
        else:
            base_qs = base_qs.filter(is_archived__in=[False, None])
        assignment_index = inclusion_assignment_index()
        base_qs = filter_inclusion_queryset(base_qs, assignment_index)
        assignments = {
            str(row["id"]): inclusion_assignment(row, assignment_index)
            for row in base_qs.values("id", "learner_id", "learner_email", "academic_email", "previous_emails")
        }

        qs = base_qs.only(
            "id",
            "learner_id",
            "learner_name",
            "learner_email",
            "academic_email",
            "programme",
            "organization_name",
            "coach_name",
            "coach_email",
            "manager_name",
            "manager_email",
            "status",
            "is_archived",
            "progress_tier",
            "notes",
            "evidence",
            "created_at",
            "updated_at",
        )
        if coach_email_filter:
            matching_ids = [report_id for report_id, owner in assignments.items()
                            if owner and owner["coach_email"] == coach_email_filter]
            qs = qs.filter(id__in=matching_ids)
        qs = qs.annotate(**{
            f"{col}_done": Case(
                When(**{f"{col}__isnull": False}, then=Value(1)),
                default=Value(0),
                output_field=IntegerField(),
            )
            for col, _label in ONBOARDING_SECTION_COLS
        })
        summary_annotations = {}
        for col, _label in ONBOARDING_SECTION_COLS:
            summary_annotations.update({
                f"{col}_ui_badge": RawSQL(f"{col} #>> %s", (["ui", "badge"],)),
                f"{col}_score_display": RawSQL(f"{col} #>> %s", (["ui", "scoreDisplay"],)),
                f"{col}_ui_adjusted_percentage": RawSQL(f"{col} #>> %s", (["ui", "adjustedPercentage"],)),
                f"{col}_raw_risk_level": RawSQL(f"{col} #>> %s", (["raw", "aiOutput", "riskLevel"],)),
                f"{col}_raw_total_score": RawSQL(f"{col} #>> %s", (["raw", "aiOutput", "totalScore"],)),
                f"{col}_raw_max_score": RawSQL(f"{col} #>> %s", (["raw", "aiOutput", "maxScore"],)),
            })
        qs = qs.annotate(**summary_annotations)
        value_fields = [
            "id",
            "learner_id",
            "learner_name",
            "learner_email",
            "academic_email",
            "programme",
            "organization_name",
            "coach_name",
            "coach_email",
            "manager_name",
            "manager_email",
            "status",
            "progress_tier",
            "notes",
            "evidence",
            "created_at",
            "updated_at",
            *[f"{col}_done" for col, _label in ONBOARDING_SECTION_COLS],
            *[
                field
                for col, _label in ONBOARDING_SECTION_COLS
                for field in [
                    f"{col}_ui_badge",
                    f"{col}_score_display",
                    f"{col}_ui_adjusted_percentage",
                    f"{col}_raw_risk_level",
                    f"{col}_raw_total_score",
                    f"{col}_raw_max_score",
                ]
            ],
        ]
        qs = qs.order_by("-created_at", "-id").values(*value_fields)
        rows = []

        for r in qs:
            owner = assignments.get(str(r["id"]))
            if owner:
                r = {**r, **owner}
            rows.append(_serialize_onboarding_report_summary(r))

        tickets = filter_inclusion_queryset(
            InclusionTicket.objects.using("wellbeing").filter(is_archived=show_archived),
            assignment_index, manual=True,
        )
        for ticket in tickets:
            owner = inclusion_assignment(ticket, assignment_index)
            if coach_email_filter and (not owner or owner["coach_email"] != coach_email_filter):
                continue
            if owner:
                ticket.coach_name, ticket.coach_email = owner["coach_name"], owner["coach_email"]
            rows.append(_serialize_inclusion_ticket(ticket))
        rows.sort(key=lambda row: (row["created_at"] or "", str(row["id"])), reverse=True)
        data = {"reports": rows, "total": len(rows)}
        return Response(data)

    except Exception as exc:
        return Response({"detail": str(exc)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def onboarding_report_detail(request, report_id: str):
    report, err = _check_onboarding_report_access(
        request,
        report_id,
        only_fields=[
            "id",
            "learner_id",
            "learner_name",
            "learner_email",
            "academic_email",
            "programme",
            "organization_name",
            "coach_name",
            "coach_email",
            "manager_name",
            "manager_email",
            "master_report",
            "technology_report",
            "visual_hearing_report",
            "dyslexia_report",
            "adhd_report",
            "social_anxiety_report",
            "mood_learning_capacity_report",
            "status",
            "progress_tier",
            "notes",
            "evidence",
            "created_at",
            "updated_at",
        ],
    )
    if err:
        return err

    return Response({"report": _serialize_onboarding_report(report, include_detail=True)})


@api_view(["GET", "POST"])
@permission_classes([IsAuthenticated])
def onboarding_report_notes(request, report_id: str):
    report, err = _check_onboarding_report_access(request, report_id)
    if err:
        return err

    if request.method == "GET":
        return Response({"notes": list(report.notes or [])})

    note_text = (request.data.get("note") or "").strip()
    if not note_text:
        return Response({"detail": "Note is required"}, status=status.HTTP_400_BAD_REQUEST)

    notes = list(report.notes or [])
    new_note = {
        "id": str(uuid.uuid4()),
        "note": note_text,
        "created_by": getattr(request.user, "email", "") or request.user.username,
        "created_at": timezone.now().isoformat(),
    }
    notes.append(new_note)
    report.notes = notes
    report.updated_at = timezone.now()
    report.save(using="wellbeing", update_fields=["notes", "updated_at"])
    _clear_onboarding_reports_cache()
    return Response(new_note, status=status.HTTP_201_CREATED)


@api_view(["GET", "POST"])
@permission_classes([IsAuthenticated])
def onboarding_report_evidence(request, report_id: str):
    report, err = _check_onboarding_report_access(request, report_id)
    if err:
        return err

    if request.method == "GET":
        return Response({"evidence": list(report.evidence or [])})

    evidence_list = list(report.evidence or [])
    new_entry = {
        "id": str(uuid.uuid4()),
        "description": (request.data.get("description") or "").strip(),
        "file_url": request.data.get("file_url") or "",
        "file_name": request.data.get("file_name") or "",
        "mime_type": request.data.get("mime_type") or "",
        "data_url": request.data.get("data_url") or "",
        "created_by": getattr(request.user, "email", "") or request.user.username,
        "created_at": timezone.now().isoformat(),
    }
    evidence_list.append(new_entry)
    report.evidence = evidence_list
    report.updated_at = timezone.now()
    report.save(using="wellbeing", update_fields=["evidence", "updated_at"])
    _clear_onboarding_reports_cache()
    return Response(new_entry, status=status.HTTP_201_CREATED)


@api_view(["PATCH"])
@permission_classes([IsAuthenticated])
def update_onboarding_report(request, report_id: str):
    _report, err = _check_onboarding_report_access(request, report_id)
    if err:
        return err

    profile = getattr(request.user, "profile", None)
    role = (getattr(profile, "role", "") or "").strip().lower()
    original_status = (getattr(_report, "status", "") or "active").strip().lower()

    update_kwargs = {}
    requested_status = None
    if "status" in request.data:
        requested_status = (str(request.data.get("status") or "")).strip().lower()
        update_kwargs["status"] = requested_status
    if "progress_tier" in request.data:
        if role != "coach" and not _is_inclusion_admin(request.user, role):
            return Response({"detail": "Only admin or coach users can update progress tier"}, status=status.HTTP_403_FORBIDDEN)
        raw_tier = request.data.get("progress_tier")
        if raw_tier is None or raw_tier == "":
            update_kwargs["progress_tier"] = None
        else:
            progress_tier = _normalise_onboarding_tier(raw_tier)
            if progress_tier is None:
                return Response({"detail": "progress_tier must be 1, 2, 3, 4, or null"}, status=status.HTTP_400_BAD_REQUEST)
            update_kwargs["progress_tier"] = progress_tier

    if update_kwargs:
        for field, value in update_kwargs.items():
            setattr(_report, field, value)
        _report.updated_at = timezone.now()
        _report.save(using="wellbeing", update_fields=[*update_kwargs, "updated_at"])
        _clear_onboarding_reports_cache()
        webhook_result = None
        if requested_status == "flagged" and original_status != "flagged":
            webhook_result = _trigger_inclusion_flag_webhook(_report, request, original_status, requested_status)

    response_data = {"id": report_id, **update_kwargs}
    if update_kwargs and webhook_result is not None:
        response_data["flag_webhook"] = webhook_result
    return Response(response_data)


def _check_onboarding_report_access(request, report_id: str, only_fields=None):
    profile = getattr(request.user, "profile", None)
    role = (getattr(profile, "role", "") or "").strip().lower()
    if not _is_inclusion_admin(request.user, role) and role != "coach":
        return None, Response({"detail": "Forbidden"}, status=status.HTTP_403_FORBIDDEN)
    try:
        qs = LearnerInclusivenessReport.objects.using("wellbeing")
        if only_fields:
            qs = qs.only(*(set(only_fields) | {"learner_id", "learner_email", "academic_email", "previous_emails"}))
        report = qs.get(id=report_id)
    except LearnerInclusivenessReport.DoesNotExist:
        try:
            ticket_id = uuid.UUID(str(report_id))
            report = InclusionTicket.objects.using("wellbeing").get(id=ticket_id)
        except (ValueError, InclusionTicket.DoesNotExist):
            return None, Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)
    if _is_excluded_inclusion_org(getattr(report, "organization_name", "")):
        return None, Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)
    assignment_index = inclusion_assignment_index()
    is_manual = isinstance(report, InclusionTicket)
    model = InclusionTicket if is_manual else LearnerInclusivenessReport
    if not filter_inclusion_queryset(
        model.objects.using("wellbeing").filter(pk=report.pk), assignment_index, manual=is_manual,
    ).exists():
        return None, Response({"detail": "Learner is not in the active caseload."}, status=404)
    owner = inclusion_assignment(report, assignment_index)
    if role == "coach":
        coach_email = (getattr(request.user, "email", "") or "").strip().lower()
        if not coach_email or not owner or coach_email != owner["coach_email"]:
            return None, Response({"detail": "Forbidden"}, status=status.HTTP_403_FORBIDDEN)
    if owner:
        report.coach_name = owner["coach_name"]
        report.coach_email = owner["coach_email"]
    return report, None


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def archive_onboarding_report(request, report_id: str):
    report, err = _check_onboarding_report_access(request, report_id)
    if err:
        return err
    report.is_archived = True
    report.save(using="wellbeing", update_fields=["is_archived"])
    _clear_onboarding_reports_cache()
    return Response({"detail": "Inclusion dashboard report archived"})


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def restore_onboarding_report(request, report_id: str):
    report, err = _check_onboarding_report_access(request, report_id)
    if err:
        return err
    report.is_archived = False
    report.save(using="wellbeing", update_fields=["is_archived"])
    _clear_onboarding_reports_cache()
    return Response({"detail": "Inclusion dashboard report restored"})


# ─── Microsoft OAuth ──────────────────────────────────────────────────────────

import secrets
import urllib.parse
import urllib.request
import urllib.error
import json as _json
from datetime import timedelta
from django.shortcuts import redirect as _redirect
from django.http import HttpResponse as _HttpResponse

_MS_SCOPES = " ".join([
    "offline_access", "openid", "profile", "User.Read",
    "Calendars.Read", "OnlineMeetings.Read",
    "OnlineMeetingArtifact.Read.All", "OnlineMeetingTranscript.Read.All",
])


def _connect_ms_settings(request):
    redirect_uri = os.getenv("MS_CONNECT_REDIRECT_URI", "").strip()
    if not redirect_uri:
        redirect_uri = request.build_absolute_uri("/tasks-api/microsoft/callback/")

    return {
        "client_id": os.getenv("MS_CONNECT_CLIENT_ID", "").strip(),
        "client_secret": os.getenv("MS_CONNECT_CLIENT_SECRET", "").strip(),
        "tenant_auth": os.getenv("MS_CONNECT_TENANT_AUTH", "organizations").strip() or "organizations",
        "tenant_token": os.getenv("MS_CONNECT_TENANT_ID", "").strip(),
        "redirect_uri": redirect_uri,
        "frontend_url": os.getenv("FRONTEND_URL", "http://localhost:5173").strip() or "http://localhost:5173",
    }


def _connect_ms_frontend_redirect(request, *, success=False, error=""):
    cfg = _connect_ms_settings(request)
    params = {"success": "1"} if success else {"error": error or "Microsoft connection failed"}
    return _redirect(f"{cfg['frontend_url'].rstrip('/')}/connect-microsoft?{urllib.parse.urlencode(params)}")


def _ms_post(url, data: dict):
    payload = urllib.parse.urlencode(data).encode()
    req = urllib.request.Request(url, data=payload, method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    with urllib.request.urlopen(req, timeout=30) as resp:
        return _json.loads(resp.read().decode())


def _ms_get(url, access_token: str):
    req = urllib.request.Request(url)
    req.add_header("Authorization", f"Bearer {access_token}")
    with urllib.request.urlopen(req, timeout=30) as resp:
        return _json.loads(resp.read().decode())


@api_view(["GET"])
@permission_classes([AllowAny])
def connect_microsoft(request):
    cfg = _connect_ms_settings(request)
    if not cfg["client_id"] or not cfg["client_secret"]:
        return _connect_ms_frontend_redirect(
            request,
            error="Microsoft connection is not configured on the server.",
        )

    coach_id_raw = (request.GET.get("coach_id") or "").strip()
    try:
        coach_id = int(coach_id_raw)
        if coach_id <= 0:
            raise ValueError()
    except (ValueError, TypeError):
        return _HttpResponse("Invalid coach_id", status=400)

    coach = Coach.objects.using("transcript").filter(id=coach_id).first()
    if not coach:
        return _connect_ms_frontend_redirect(request, error="Coach ID was not found.")

    state = f"coach_{coach_id}_{secrets.token_urlsafe(16)}"
    redirect_uri = cfg["redirect_uri"]
    expires_at = timezone.now() + timedelta(minutes=10)

    MicrosoftOAuthState.objects.using("transcript").filter(coach_id=coach_id).delete()
    MicrosoftOAuthState.objects.using("transcript").create(
        coach_id=coach_id,
        state=state,
        redirect_uri=redirect_uri,
        expires_at=expires_at,
        used=False,
    )

    params = {
        "client_id": cfg["client_id"],
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "scope": _MS_SCOPES,
        "response_mode": "query",
        "state": state,
    }
    oauth_url = (
        f"https://login.microsoftonline.com/{cfg['tenant_auth']}/oauth2/v2.0/authorize?"
        + urllib.parse.urlencode(params)
    )
    return _redirect(oauth_url)


@api_view(["GET"])
@permission_classes([AllowAny])
def microsoft_callback(request):
    code  = (request.GET.get("code")  or "").strip()
    state = (request.GET.get("state") or "").strip()
    oauth_error = (request.GET.get("error_description") or request.GET.get("error") or "").strip()

    if oauth_error:
        return _connect_ms_frontend_redirect(request, error=oauth_error)

    if not code or not state:
        return _connect_ms_frontend_redirect(request, error="Missing code or state from Microsoft.")

    state_row = MicrosoftOAuthState.objects.using("transcript").filter(state=state).first()
    if not state_row:
        return _connect_ms_frontend_redirect(request, error="Invalid or expired Microsoft connection link.")

    if state_row.used or state_row.expires_at < timezone.now():
        return _connect_ms_frontend_redirect(request, error="Invalid or expired Microsoft connection link.")

    try:
        cfg = _connect_ms_settings(request)
        token_url = f"https://login.microsoftonline.com/{cfg['tenant_token']}/oauth2/v2.0/token"
        token_json = _ms_post(token_url, {
            "client_id":     cfg["client_id"],
            "client_secret": cfg["client_secret"],
            "redirect_uri":  state_row.redirect_uri,
            "code":          code,
            "grant_type":    "authorization_code",
        })
    except urllib.error.HTTPError as exc:
        try:
            detail = _json.loads(exc.read().decode()).get("error_description")
        except Exception:
            detail = ""
        return _connect_ms_frontend_redirect(request, error=detail or "Failed to exchange code for token.")
    except Exception:
        return _connect_ms_frontend_redirect(request, error="Failed to exchange code for token.")

    access_token = token_json.get("access_token", "")
    if not access_token:
        return _connect_ms_frontend_redirect(request, error="Microsoft did not return an access token.")

    try:
        me = _ms_get("https://graph.microsoft.com/v1.0/me", access_token)
    except Exception:
        me = {}

    now = timezone.now()
    expires_in = int(token_json.get("expires_in", 3600))
    token_expires_at = now + timedelta(seconds=expires_in)

    try:
        conn = MicrosoftConnection.objects.using("transcript").get(coach_id=state_row.coach_id)
        conn.microsoft_user_id = me.get("id")
        conn.microsoft_email   = me.get("mail") or me.get("userPrincipalName")
        conn.access_token      = token_json.get("access_token")
        conn.refresh_token     = token_json.get("refresh_token")
        conn.token_type        = token_json.get("token_type")
        conn.scope             = token_json.get("scope")
        conn.expires_at        = token_expires_at
        conn.last_refreshed_at = now
        conn.is_active         = True
        conn.status            = "connected"
        conn.updated_at        = now
        conn.save(using="transcript", update_fields=[
            "microsoft_user_id", "microsoft_email", "access_token",
            "refresh_token", "token_type", "scope", "expires_at",
            "last_refreshed_at", "is_active", "status", "updated_at",
        ])
    except MicrosoftConnection.DoesNotExist:
        MicrosoftConnection.objects.using("transcript").create(
            coach_id           = state_row.coach_id,
            microsoft_user_id  = me.get("id"),
            microsoft_email    = me.get("mail") or me.get("userPrincipalName"),
            tenant_id          = None,
            access_token       = token_json.get("access_token"),
            refresh_token      = token_json.get("refresh_token"),
            token_type         = token_json.get("token_type"),
            scope              = token_json.get("scope"),
            expires_at         = token_expires_at,
            connected_at       = now,
            last_refreshed_at  = now,
            is_active          = True,
            status             = "connected",
            created_at         = now,
            updated_at         = now,
        )

    state_row.used = True
    state_row.save(using="transcript", update_fields=["used"])

    return _connect_ms_frontend_redirect(request, success=True)

