# Standard Library
from datetime import timedelta

# Django
from django.test import TestCase
from django.utils import timezone

# Alliance Auth
from allianceauth.tests.auth_utils import AuthUtils

# AA Example App
from corptools import models as ct_models
from corptools.tests.test_filter_skills_assets import OwnershipFixtures


def _ago(days):
    return timezone.now() - timedelta(days=days)


class LoginCorpAgeFixtures(OwnershipFixtures):
    """
    Payload: {"login": days ago or None (no tracking data),
              "history": [(corp_id, days ago, record_id)]} or "noaudit".
    Characters' current corp is the corp in the user's chars list.
      active   - main (701) logged in 2d ago, joined 701 100d ago after
                 702 from 400d ago; alt (701) logged in 40d ago
      stale    - main (701) logged in 45d ago, joined 701 10d ago after
                 702 from 200d ago
      altonly  - main (701) no login data, in 701 for 50d;
                 alt (702) logged in 1d ago
      notoken  - main has an audit but no login data and no history
      mismatch - main currently 701, but latest history says 702 (350d)
      nochars  - owns no characters
      nomain   - logged in 1d ago, in 701 for 500d, no main set
    """
    prefix = "lc_"

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.names = {
            cid: ct_models.EveName.objects.create(
                eve_id=cid, name=f"Corp {cid}", category="corporation")
            for cid in (701, 702)
        }
        cls.u_active = cls._user("active", [
            (701, {"login": 2, "history": [(702, 400, 1), (701, 100, 2)]}),
            (701, {"login": 40, "history": []})])
        cls.u_stale = cls._user("stale", [
            (701, {"login": 45, "history": [(702, 200, 3), (701, 10, 4)]})])
        cls.u_altonly = cls._user("altonly", [
            (701, {"login": None, "history": [(701, 50, 5)]}),
            (702, {"login": 1, "history": []})])
        cls.u_notoken = cls._user("notoken", [
            (701, {"login": None, "history": []})])
        cls.u_mismatch = cls._user("mismatch", [
            (701, {"login": None, "history": [(702, 350, 6)]})])
        cls.u_nochars = AuthUtils.create_user("lc_nochars")
        cls.u_nomain = cls._user("nomain", [
            (701, {"login": 1, "history": [(701, 500, 7)]})], main=False)

        for char, payload in cls.payloads.values():
            stamps, last_login = {}, None
            if payload["login"] is not None:
                stamps["login"] = timezone.now().isoformat()
                last_login = _ago(payload["login"])
            audit = ct_models.CharacterAudit.objects.create(
                character=char, update_timestamps=stamps,
                last_known_login=last_login)
            for cid, days, record_id in payload["history"]:
                ct_models.CorporationHistory.objects.create(
                    character=audit, corporation_id=cid,
                    corporation_name=cls.names[cid], record_id=record_id,
                    start_date=_ago(days))

    def message(self, result, user):
        return str(result[user.id]["message"])


class TestLastLoginfilter(LoginCorpAgeFixtures):

    def _filter(self, **kwargs):
        kwargs.setdefault("days_since_login", 30)
        return ct_models.LastLoginfilter.objects.create(
            name="Login", description="Logged in", **kwargs)

    def test_days_since_login(self):
        result = self.assert_paths_agree(self._filter())
        self.assertEqual(self.checks(result), {
            "active": True, "stale": False, "altonly": True,
            "notoken": False, "mismatch": False, "nochars": False,
            "nomain": True})
        self.assertTrue(self.message(result, self.u_active).endswith(
            " - 2 Days Ago"))
        self.assertTrue(self.message(result, self.u_stale).endswith(
            " - 45 Days Ago"))
        self.assertEqual(result[self.u_notoken.id],
                         {"message": "No Data", "check": False})

    def test_no_data_pass(self):
        result = self.assert_paths_agree(self._filter(no_data_pass=True))
        self.assertEqual(result[self.u_notoken.id],
                         {"message": "No Data", "check": True})
        self.assertTrue(result[self.u_nochars.id]["check"])
        self.assertFalse(result[self.u_stale.id]["check"])

    def test_main_corp_only(self):
        _filter = self._filter(main_corp_only=True)
        result = _filter.audit_filter([self.u_active, self.u_altonly])
        self.assertTrue(result[self.u_active.id]["check"])
        # The alt is outside the main's corp, and the main has no data.
        self.assertEqual(result[self.u_altonly.id],
                         {"message": "No Data", "check": False})

    # New behaviour from here on.

    def test_main_corp_only_without_main(self):
        # Used to crash the whole report (None.corporation_id).
        result = self.assert_paths_agree(self._filter(main_corp_only=True))
        self.assertEqual(result[self.u_nomain.id],
                         {"message": "No Data", "check": False})

    def test_reversed(self):
        result = self.assert_paths_agree(self._filter(reversed_logic=True))
        self.assertEqual(self.checks(result), {
            "active": False, "stale": True, "altonly": False,
            "notoken": False, "mismatch": False, "nochars": False,
            "nomain": False})

    def test_no_data_pass_is_not_reversed(self):
        result = self._filter(
            reversed_logic=True, no_data_pass=True).audit_filter(
            [self.u_notoken, self.u_active])
        self.assertTrue(result[self.u_notoken.id]["check"])
        self.assertFalse(result[self.u_active.id]["check"])

    def test_scope(self):
        result = self.assert_paths_agree(self._filter(character_scope="main"))
        self.assertEqual(result[self.u_altonly.id],
                         {"message": "No Data", "check": False})
        result = self.assert_paths_agree(self._filter(character_scope="alts"))
        self.assertTrue(self.message(result, self.u_active).endswith(
            " - 40 Days Ago"))


class TestTimeInCorpFilter(LoginCorpAgeFixtures):

    def _filter(self, **kwargs):
        kwargs.setdefault("days_in_corp", 60)
        return ct_models.TimeInCorpFilter.objects.create(
            name="Time", description="Time in corp", **kwargs)

    def test_main_current_corp(self):
        result = self.assert_paths_agree(self._filter())
        self.assertEqual(self.checks(result), {
            "active": True, "stale": False, "altonly": False,
            "notoken": False, "mismatch": False, "nochars": False,
            "nomain": False})
        self.assertTrue(self.message(result, self.u_active).startswith(
            "100 days (Since: "))
        self.assertTrue(self.message(result, self.u_stale).startswith(
            "10 days (Until: "))

    def test_specific_corp(self):
        result = self.assert_paths_agree(
            self._filter(corp=self.corp2))
        self.assertTrue(result[self.u_active.id]["check"])
        self.assertTrue(result[self.u_stale.id]["check"])
        self.assertFalse(result[self.u_altonly.id]["check"])
        # No main-corp check when a corp is chosen.
        self.assertTrue(result[self.u_mismatch.id]["check"])

    def test_reversed(self):
        result = self.assert_paths_agree(self._filter(reversed_logic=True))
        self.assertEqual(self.checks(result), {
            "active": False, "stale": True, "altonly": True,
            "notoken": False, "mismatch": False, "nochars": False,
            "nomain": False})

    # New behaviour from here on.

    def test_no_data_message(self):
        result = self._filter().audit_filter(self._users())
        for user in (self.u_notoken, self.u_mismatch, self.u_nochars,
                     self.u_nomain):
            self.assertEqual(result[user.id],
                             {"message": "No Corp History", "check": False},
                             user.username)

    def test_accepts_a_list(self):
        # Used to crash: audit_filter called users.values_list().
        result = self._filter().audit_filter([self.u_active])
        self.assertTrue(result[self.u_active.id]["check"])


class TestCharacterAgeFilter(LoginCorpAgeFixtures):

    def _filter(self, **kwargs):
        kwargs.setdefault("min_age", 300)
        return ct_models.CharacterAgeFilter.objects.create(
            name="Age", description="Age", **kwargs)

    def test_min_age(self):
        result = self.assert_paths_agree(self._filter())
        self.assertEqual(self.checks(result), {
            "active": True, "stale": False, "altonly": False,
            "notoken": False, "mismatch": True, "nochars": False,
            "nomain": False})
        self.assertTrue(self.message(result, self.u_active).startswith(
            "400 days old (Since: "))
        self.assertTrue(self.message(result, self.u_stale).startswith(
            "200 days old (Until: "))
        self.assertEqual(result[self.u_notoken.id],
                         {"message": "No Audit", "check": False})

    def test_reversed(self):
        result = self.assert_paths_agree(self._filter(reversed_logic=True))
        self.assertEqual(self.checks(result), {
            "active": False, "stale": True, "altonly": True,
            "notoken": False, "mismatch": False, "nochars": False,
            "nomain": False})

    # New behaviour from here on.

    def test_accepts_a_list(self):
        # Used to crash: audit_filter called users.annotate().
        result = self._filter().audit_filter([self.u_active, self.u_nochars])
        self.assertTrue(result[self.u_active.id]["check"])
        self.assertEqual(result[self.u_nochars.id],
                         {"message": "No Audit", "check": False})


class TestLoginCorpAgeRegistration(TestCase):

    def test_registered_with_secure_groups(self):
        # AA Example App
        from corptools.auth_hooks import filters
        for model in (ct_models.LastLoginfilter, ct_models.TimeInCorpFilter,
                      ct_models.CharacterAgeFilter):
            self.assertIn(model, filters())


class TestMissingUserLookup(LoginCorpAgeFixtures):
    """Results are a defaultdict, as the filters always returned."""

    def test_unknown_user_gets_no_data(self):
        result = ct_models.CharacterAgeFilter.objects.create(
            name="Age", description="Age", min_age=1, reversed_logic=True,
        ).audit_filter([self.u_active])
        self.assertEqual(result[999999], {
                         "message": "No Audit", "check": False})

    def test_unknown_user_follows_no_data_pass(self):
        result = ct_models.LastLoginfilter.objects.create(
            name="Login", description="Login", no_data_pass=True,
        ).audit_filter([self.u_active])
        self.assertEqual(result[999999], {"message": "No Data", "check": True})
