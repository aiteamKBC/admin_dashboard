from types import SimpleNamespace
from unittest.mock import MagicMock, patch
import json

from django.db import DatabaseError
from django.db.utils import ConnectionHandler
from django.db.models import Q
from django.test import SimpleTestCase, RequestFactory
from rest_framework.test import APIRequestFactory, force_authenticate

from .current_caseload import count_active_learners, read_roster, current_monitoring_rows
from .models import WellbeingSafeguardingMonitoringSystem as Monitoring, SupportTicket
from .views import (coach_wellbeing_dashboard, coach_options, support_tickets_list,
                    _load_ticket_risk_inputs, compute_true_triggered_questions_from_submission)


class ActiveLearnerCountTests(SimpleTestCase):
    def setUp(self):
        # Execute the real count query against an isolated fixture, never a live DB.
        self.db = ConnectionHandler({
            "default": {},
            "learners": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"},
        })["learners"]
        with self.db.cursor() as cursor:
            cursor.execute("ATTACH DATABASE ':memory:' AS Learner")
            cursor.execute('''CREATE TABLE "Learner"."learners" (
                id INTEGER PRIMARY KEY, lifecycle_status TEXT, programme_status TEXT,
                email TEXT, email_normalized TEXT, coach_email TEXT,
                full_name TEXT DEFAULT 'Learner', coach_name TEXT DEFAULT 'Coach',
                programme TEXT DEFAULT 'Programme', aptem_id INTEGER
            )''')
        self.addCleanup(self.db.connection.close)
        connection_patch = patch("tasks.current_caseload.connections", {"learners": self.db})
        connection_patch.start()
        self.addCleanup(connection_patch.stop)

    def add_learner(self, learner_id, *, lifecycle="active", programme="Active",
                    email="learner@example.com", normalized_email=None, coach="coach@example.com"):
        with self.db.cursor() as cursor:
            cursor.execute('''INSERT INTO "Learner"."learners"
                (id, lifecycle_status, programme_status, email, email_normalized, coach_email)
                VALUES (%s, %s, %s, %s, %s, %s)''',
                [learner_id, lifecycle, programme, email, normalized_email, coach])

    def test_programme_controls_count_regardless_of_lifecycle_status(self):
        self.add_learner(1, lifecycle="inactive")
        self.add_learner(2, lifecycle=None, programme=" ACTIVE ")
        self.add_learner(3, programme="Completed")
        self.add_learner(4, programme="Withdrawn")
        self.add_learner(5, programme=None)
        self.add_learner(6, programme="")
        self.assertEqual(count_active_learners(), 2)
        self.assertEqual([row["id"] for row in read_roster()], [1, 2])

    def test_designated_ids_are_excluded_even_with_external_emails(self):
        for learner_id in (208, 211, 248, 644, 647, 652, 683, 718, 737, 738, 1111, 1112, 1117,
                           1208, 1209, 1233, 1239, 1240, 1241, 1242, 1243, 1250, 1251, 1254, 1255):
            self.add_learner(learner_id)
        self.add_learner(249)
        self.assertEqual(count_active_learners(), 1)
        self.assertEqual([row["id"] for row in read_roster()], [249])

    def test_internal_emails_are_excluded_across_case_and_domains(self):
        self.add_learner(1, email="staff@kentbusinesscollege.net")
        self.add_learner(2, email="Staff@KENTBUSINESSCOLLEGE.COM")
        self.add_learner(3, email="staff@learn.kentbusinesscollege.org")
        self.add_learner(4, email=None, normalized_email="staff@kentbusinesscollege.org")
        self.add_learner(5, normalized_email="STAFF@KENTBUSINESSCOLLEGE.NET")
        self.add_learner(6)
        self.add_learner(7, email=None)
        self.assertEqual(count_active_learners(), 2)
        self.assertEqual([row["id"] for row in read_roster()], [6, 7])

    def test_selected_coach_applies_with_status_and_account_exclusions(self):
        self.add_learner(1, coach=" Coach@Example.com ")
        self.add_learner(2, coach="other@example.com")
        self.add_learner(3, programme="Completed")
        self.add_learner(4, email="staff@kentbusinesscollege.net")
        self.add_learner(211)
        self.assertEqual(count_active_learners(" COACH@example.com "), 1)
        self.assertEqual(count_active_learners("other@example.com"), 1)
        self.assertEqual(count_active_learners("missing@example.com"), 0)
        self.assertEqual(count_active_learners(), 2)
        self.assertEqual([row["id"] for row in read_roster(" COACH@example.com ")], [1])

    def test_monitoring_and_summary_use_the_same_eligible_roster(self):
        self.add_learner(1, lifecycle="inactive")
        self.add_learner(2, email="second@example.com")
        self.add_learner(3, programme="Completed")
        self.add_learner(4, email="test@kentbusinesscollege.com")
        self.add_learner(211)
        with patch("tasks.current_caseload.WellbeingSafeguardingMonitoringSystem.objects"):
            rows = current_monitoring_rows()
        self.assertEqual(len(rows), count_active_learners())
        self.assertEqual({row.learner_email for row in rows}, {"learner@example.com", "second@example.com"})

    def test_coach_options_only_include_coaches_with_eligible_learners(self):
        self.add_learner(1, coach="real@example.com")
        self.add_learner(2, programme="Completed", coach="inactive@example.com")
        self.add_learner(3, email="staff@kentbusinesscollege.org", coach="internal@example.com")
        self.add_learner(211, coach="test@example.com")
        request = APIRequestFactory().get("/tasks-api/coach-options/")
        force_authenticate(request, user=SimpleNamespace(is_authenticated=True, profile=SimpleNamespace(role="qa")))
        with patch("tasks.views.connections", {"learners": self.db}):
            response = coach_options(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual([row["value"] for row in response.data], ["real@example.com"])

    def test_count_needs_no_monitoring_record_and_empty_roster_is_zero(self):
        self.assertEqual(count_active_learners(), 0)
        self.add_learner(1)
        self.add_learner(2)
        # Even duplicate emails are separate canonical roster IDs.
        self.assertEqual(count_active_learners(), 2)

    def test_who_i_am_qa_list_history_and_review_exclude_ineligible_learners(self):
        from accounts import learner_views
        self.add_learner(1, email="active@example.com", lifecycle="inactive")
        self.add_learner(2, email="inactive@example.com", programme="Completed")
        self.add_learner(3, email="staff@kentbusinesscollege.net")
        self.add_learner(211, email="test@example.com")
        assessment_columns = ", ".join(f'"{name}" TEXT' for name in learner_views.COLUMN_TO_KEY)
        with self.db.cursor() as cursor:
            cursor.execute(f'''CREATE TABLE self_assessment_quiz_responses (
                id INTEGER PRIMARY KEY, learner_id INTEGER, learner_name TEXT, learner_email TEXT,
                created_at TEXT, updated_at TEXT, "Reviewed" TEXT, "Status" TEXT,
                career_recommendations TEXT, skills_to_develop TEXT, {assessment_columns}
            )''')
            for learner_id, email in [(1, " ACTIVE@example.com "), (2, "inactive@example.com"),
                                      (3, "staff@kentbusinesscollege.net"), (211, "test@example.com")]:
                cursor.execute('''INSERT INTO self_assessment_quiz_responses
                    (id, learner_id, learner_name, learner_email) VALUES (%s, %s, %s, %s)''',
                    [learner_id, learner_id, "Learner", email])
        user = SimpleNamespace(is_authenticated=True, email="admin@example.com", profile=SimpleNamespace(role="qa"))
        request = RequestFactory().get("/api/accounts/learner-result-tickets/")
        request.user = user
        with patch("accounts.learner_views.connections", {"wellbeing": self.db}):
            response = learner_views.learner_result_tickets(request)
        self.assertEqual(response.status_code, 200)
        data = json.loads(response.content)
        self.assertEqual([row["email"].strip().lower() for row in data["learners"]], ["active@example.com"])
        for email in ("inactive@example.com", "staff@kentbusinesscollege.net", "test@example.com"):
            history = RequestFactory().get("/history/", {"email": email})
            review = RequestFactory().post("/review/", {"email": email, "reviewStatus": "Reviewed"}, content_type="application/json")
            history.user = review.user = user
            with self.subTest(email=email), patch("accounts.learner_views.connections") as responses:
                self.assertEqual(learner_views.learner_history(history).status_code, 403)
                self.assertEqual(learner_views.update_learner_review(review).status_code, 403)
                responses.__getitem__.assert_not_called()

    def test_inclusion_filters_reports_and_manual_tickets_by_active_roster_identity(self):
        from .current_caseload import inclusion_assignment_index, filter_inclusion_queryset
        from .models import LearnerInclusivenessReport, InclusionTicket
        self.add_learner(1, email="active@example.com")
        self.add_learner(2, email="inactive@example.com", programme="Completed")
        self.add_learner(211, email="test@example.com")
        with patch("tasks.current_caseload.WellbeingSafeguardingMonitoringSystem.objects"):
            index = inclusion_assignment_index()
        with self.db.cursor() as cursor:
            for table in ("learner_inclusiveness_reports", "inclusion_tickets"):
                cursor.execute(f'''CREATE TABLE {table} (
                    id TEXT PRIMARY KEY, learner_id INTEGER, learner_email TEXT, academic_email TEXT,
                    previous_emails TEXT, roster_learner_id TEXT DEFAULT ''
                )''')
            for report_id, email, academic, previous in (
                ("active", " ACTIVE@example.com ", None, None),
                ("academic", "old@example.com", "active@example.com", None),
                ("previous", "old@example.com", None, "old@example.com; ACTIVE@example.com"),
                ("inactive", "inactive@example.com", None, None),
                ("test", "test@example.com", None, None),
                ("substring", "old@example.com", None, "notactive@example.com"),
            ):
                cursor.execute('''INSERT INTO learner_inclusiveness_reports
                    (id, learner_email, academic_email, previous_emails) VALUES (%s, %s, %s, %s)''',
                    [report_id, email, academic, previous])
            for ticket_id, roster_id, email in (("active", "1", "old@example.com"),
                                                ("excluded", "211", "active@example.com"),
                                                ("legacy", "", "active@example.com")):
                cursor.execute('''INSERT INTO inclusion_tickets
                    (id, roster_learner_id, learner_email) VALUES (%s, %s, %s)''', [ticket_id, roster_id, email])

        def ids(qs):
            sql, params = qs.order_by().values_list("id", flat=True).query.get_compiler(connection=self.db).as_sql()
            with self.db.cursor() as cursor:
                cursor.execute(sql, params)
                return {row[0] for row in cursor.fetchall()}

        self.assertEqual(ids(filter_inclusion_queryset(LearnerInclusivenessReport.objects.all(), index)),
                         {"active", "academic", "previous"})
        self.assertEqual(ids(filter_inclusion_queryset(InclusionTicket.objects.all(), index, manual=True)),
                         {"active", "legacy"})


class ActiveLearnerDashboardTests(SimpleTestCase):
    def setUp(self):
        self.user = SimpleNamespace(is_authenticated=True, email="coach@example.com",
                                    profile=SimpleNamespace(role="qa"))
        for target in ("SupportTicket", "SafeguardingWellbeingAutomation"):
            mock_patch = patch(f"tasks.views.{target}.objects")
            mock_patch.start()
            self.addCleanup(mock_patch.stop)
        questions_patch = patch("tasks.views._active_question_map", return_value={})
        questions_patch.start()
        self.addCleanup(questions_patch.stop)

    def call(self, params=None):
        request = APIRequestFactory().get("/tasks-api/coach-wellbeing-dashboard/", params or {})
        force_authenticate(request, user=self.user)
        return coach_wellbeing_dashboard(request)

    def test_both_dashboard_formats_return_active_count_separately_from_total(self):
        rows = [Monitoring(id=1, learner_email="learner@example.com"), Monitoring(id=2)]
        for compact in ("1", "0"):
            with self.subTest(compact=compact), \
                 patch("tasks.views.current_monitoring_rows", return_value=rows), \
                 patch("tasks.views.count_active_learners", return_value=1) as count, \
                 patch("tasks.views.threading.Thread") as thread:
                response = self.call({"compact": compact})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.data["summary"]["activeLearners"], 1)
                self.assertEqual(response.data["summary"]["caseload"], 2)
                self.assertEqual(len(response.data["learners"]), 2)
                count.assert_called_once_with("")
                thread.assert_not_called()

    def test_admin_scope_and_coach_scope_reach_the_count_query(self):
        for role, requested, expected in (
            ("qa", " Other@Example.com ", "other@example.com"),
            ("coach", "other@example.com", "coach@example.com"),
        ):
            self.user.profile.role = role
            with self.subTest(role=role), \
                 patch("tasks.views.current_monitoring_rows", return_value=[]), \
                 patch("tasks.views.count_active_learners", return_value=0) as count:
                response = self.call({"compact": "1", "coach_email": requested})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.data["summary"]["activeLearners"], 0)
                count.assert_called_once_with(expected)

    def test_count_failure_returns_error_instead_of_showing_total_as_active(self):
        with patch("tasks.views.current_monitoring_rows", return_value=[Monitoring(id=1)]), \
             patch("tasks.views.count_active_learners", side_effect=DatabaseError("Unavailable")):
            self.assertEqual(self.call({"compact": "1"}).status_code, 503)

    def test_forbidden_role_does_not_query_the_roster(self):
        self.user.profile.role = "learner"
        with patch("tasks.views.current_monitoring_rows") as roster, \
             patch("tasks.views.count_active_learners") as count:
            self.assertEqual(self.call().status_code, 403)
            roster.assert_not_called()
            count.assert_not_called()

    def test_ticket_list_keeps_open_tickets_without_fetching_attachment_contents(self):
        source = SupportTicket(id=280, full_name="Active Learner", email="learner@example.com",
                               status="action in progress", urgency="medium", is_archived=False,
                               evidence=[{"data_url": "large attachment"}], notes=[])
        fields = [field.attname for field in source._meta.concrete_fields if field.attname != "evidence"]
        ticket = SupportTicket.from_db("wellbeing", fields, [getattr(source, field) for field in fields])
        ticket.evidence_count_db = 1
        query = MagicMock()
        for method in ("filter", "defer", "annotate", "order_by"):
            getattr(query, method).return_value = query
        query.__iter__.side_effect = lambda: iter([ticket])
        with patch("tasks.views.SupportTicket.objects") as tickets, \
             patch("tasks.views._support_ticket_coach_filter", return_value=Q()), \
             patch("tasks.views.WellbeingSafeguardingMonitoringSystem.objects"), \
             patch("tasks.views._SUPPORT_TICKETS_LIST_CACHE", {}):
            tickets.using.return_value = query
            request = APIRequestFactory().get("/tasks-api/support-tickets/list/")
            force_authenticate(request, user=self.user)
            response = support_tickets_list(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["summary"]["open"], 1)
        self.assertEqual(response.data["tickets"][0]["id"], 280)
        self.assertEqual(response.data["tickets"][0]["evidenceCount"], 1)
        self.assertIn("evidence", ticket.get_deferred_fields())

    def test_ticket_risk_inputs_are_batched_and_do_not_load_deferred_survey_fields(self):
        records = {key: Monitoring.from_db("wellbeing", ["id"], [key]) for key in (1, 2)}
        submission = {"answers": [{"question_id": 5, "raw_answer": 8, "question_text": "Risk question"}]}
        question = SimpleNamespace(is_trigger=True, min_score=1, max_score=10, is_reverse_scored=False)
        with patch("tasks.views._active_question_map", return_value={5: question}) as questions, \
             patch("tasks.views.WellbeingSafeguardingMonitoringSystem.objects") as monitoring:
            query = monitoring.using.return_value
            query.filter.return_value.annotate.return_value.values.return_value = [
                {"id": 1, "ticket_submission": submission, "triggered_questions": None},
                {"id": 2, "ticket_submission": None, "triggered_questions": [{"score": 7}]},
            ]
            question_map = _load_ticket_risk_inputs(records)
        questions.assert_called_once_with()
        query.filter.assert_called_once_with(id__in=[1, 2])
        self.assertEqual(compute_true_triggered_questions_from_submission(records[1].submission_json, question_map)[0]["riskScore"], 8)
        self.assertEqual(records[2].triggered_questions, [{"score": 7}])
        self.assertIsNone(records[2].submission_json)

    def test_manual_ticket_list_needs_no_risk_input_queries(self):
        with patch("tasks.views._active_question_map") as questions, \
             patch("tasks.views.WellbeingSafeguardingMonitoringSystem.objects") as monitoring:
            self.assertEqual(_load_ticket_risk_inputs({}), {})
        questions.assert_not_called()
        monitoring.using.assert_not_called()
