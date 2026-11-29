from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase

from .learner_views import _coach_learner_scope, _learner_email_allowed, learner_result_tickets
from django.test import RequestFactory


class WhoIAmCaseloadTests(SimpleTestCase):
    def test_current_roster_controls_list_history_and_review_scope(self):
        user = SimpleNamespace(email=" New.Coach@example.com ")
        members = [{"email": " Student@example.com ", "full_name": " Learner Name "}]
        def roster(coach_email="", *, learner_email=None):
            return members if learner_email is None or learner_email.lower() == "student@example.com" else []
        with patch("accounts.learner_views.read_roster", side_effect=roster) as read:
            self.assertEqual(_coach_learner_scope(user), ({"student@example.com"}, {"learner name"}))
            read.assert_called_with("new.coach@example.com")
            self.assertTrue(_learner_email_allowed(user, "coach", "STUDENT@example.com"))
            self.assertFalse(_learner_email_allowed(user, "coach", "other@example.com"))
            read.assert_called_with("new.coach@example.com", learner_email="other@example.com")

    def test_removed_assignment_does_not_fall_back_to_historical_owner(self):
        with patch("accounts.learner_views.read_roster", return_value=[]):
            self.assertFalse(_learner_email_allowed(SimpleNamespace(email="old@example.com"), "coach", "student@example.com"))

    def test_missing_coach_email_does_not_read_all_learners(self):
        with patch("accounts.learner_views.read_roster") as read:
            self.assertEqual(_coach_learner_scope(SimpleNamespace(email="")), (set(), set()))
            read.assert_not_called()

    def test_qa_list_and_detail_also_require_active_roster_membership(self):
        user = SimpleNamespace(is_authenticated=True, email="admin@example.com", profile=SimpleNamespace(role="qa"))
        request = RequestFactory().get("/api/accounts/learner-result-tickets/")
        request.user = user
        members = [{"email": "active@example.com", "full_name": "Active Learner"}]
        with patch("accounts.learner_views.read_roster", return_value=members) as roster, \
             patch("accounts.learner_views.build_learner_dataset", return_value={"learners": []}) as build:
            self.assertEqual(learner_result_tickets(request).status_code, 200)
            roster.assert_called_once_with()
            build.assert_called_once_with({"active@example.com"}, {"active learner"})
        with patch("accounts.learner_views.read_roster", return_value=[]) as roster:
            self.assertFalse(_learner_email_allowed(user, "qa", "excluded@example.com"))
            roster.assert_called_once_with("", learner_email="excluded@example.com")
