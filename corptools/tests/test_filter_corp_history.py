# Standard Library
from datetime import timedelta

# Django
from django.contrib import admin
from django.test import TestCase
from django.utils import timezone

# Alliance Auth
from allianceauth.eveonline.models import EveCorporationInfo
from allianceauth.tests.auth_utils import AuthUtils

# AA Example App
from corptools import models as ct_models
from corptools.tests.test_filter_skills_assets import OwnershipFixtures

HOSTILE, HOSTILE2, HOME, OTHER = 801, 802, 701, 702


def _ago(days):
    return timezone.now() - timedelta(days=days)


def _d(days):
    return _ago(days).date().isoformat()


class CorpHistoryFixtures(OwnershipFixtures):
    """
    Payload: [(corp_id, started days ago)] oldest first, so each stint
    ends when the next starts and the last is current. "noaudit" = none.
      past      - Hostile 400d->200d ago, then Home
      recent    - Hostile 400d->20d ago, then Home
      current   - Home 400d->100d ago, then Hostile (current)
      alt       - main Home only; alt (corp 702) Hostile2 300d->250d
      clean     - Home only
      twice     - Hostile 900d->800d, Home, Hostile 50d->10d, Home
      nohistory - audit, but no history rows
      nochars   - owns no characters
      nomain    - Hostile 600d->500d, then Home; no main set
    """
    prefix = "ch_"

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.hostile = EveCorporationInfo.objects.create(
            corporation_id=HOSTILE, corporation_name="Hostile Corp",
            corporation_ticker="HOST", member_count=1)
        cls.hostile2 = EveCorporationInfo.objects.create(
            corporation_id=HOSTILE2, corporation_name="Hostile Two",
            corporation_ticker="HOS2", member_count=1)
        names = {
            cid: ct_models.EveName.objects.create(
                eve_id=cid, name=name, category="corporation")
            for cid, name in ((HOSTILE, "Hostile Corp"),
                              (HOSTILE2, "Hostile Two"),
                              (HOME, "Home Corp"), (OTHER, "Other Corp"))
        }

        cls.u_past = cls._user("past", [(701, [(HOSTILE, 400), (HOME, 200)])])
        cls.u_recent = cls._user(
            "recent", [(701, [(HOSTILE, 400), (HOME, 20)])])
        cls.u_current = cls._user(
            "current", [(701, [(HOME, 400), (HOSTILE, 100)])])
        cls.u_alt = cls._user("alt", [
            (701, [(HOME, 500)]),
            (702, [(HOSTILE2, 300), (OTHER, 250)])])
        cls.u_clean = cls._user("clean", [(701, [(HOME, 500)])])
        cls.u_twice = cls._user("twice", [(701, [
            (HOSTILE, 900), (HOME, 800), (HOSTILE, 50), (HOME, 10)])])
        cls.u_nohistory = cls._user("nohistory", [(701, [])])
        cls.u_nochars = AuthUtils.create_user("ch_nochars")
        cls.u_nomain = cls._user(
            "nomain", [(701, [(HOSTILE, 600), (HOME, 500)])], main=False)

        record_id = 0
        for char, stints in cls.payloads.values():
            audit = ct_models.CharacterAudit.objects.create(character=char)
            for corp_id, days in stints:
                record_id += 1
                ct_models.CorporationHistory.objects.create(
                    character=audit, corporation_id=corp_id,
                    corporation_name=names[corp_id], record_id=record_id,
                    start_date=_ago(days))


class TestCorporationHistoryFilter(CorpHistoryFixtures):

    def _filter(self, corps=None, **kwargs):
        _filter = ct_models.CorporationHistoryFilter.objects.create(
            name="History", description="Corp history", **kwargs)
        _filter.corporations.add(
            *(corps if corps is not None else [self.hostile]))
        return _filter

    def test_defaults(self):
        _filter = self._filter()
        self.assertEqual(_filter.look_back_days, 0)
        self.assertTrue(_filter.include_current)
        self.assertEqual(_filter.character_scope, "all")
        self.assertFalse(_filter.reversed_logic)

    def test_ever_including_current(self):
        result = self.assert_paths_agree(self._filter())
        self.assertEqual(self.checks(result), {
            "past": True, "recent": True, "current": True, "alt": False,
            "clean": False, "twice": True, "nohistory": False,
            "nochars": False, "nomain": True})
        self.assertEqual(result[self.u_past.id]["message"],
                         f"past 0: Hostile Corp ({_d(400)} → {_d(200)})")
        self.assertEqual(result[self.u_current.id]["message"],
                         f"current 0: Hostile Corp ({_d(100)} → now)")
        self.assertEqual(result[self.u_clean.id]["message"], "")

    def test_every_matching_stint_listed_in_order(self):
        result = self._filter().audit_filter([self.u_twice])
        self.assertEqual(
            result[self.u_twice.id]["message"],
            f"twice 0: Hostile Corp ({_d(900)} → {_d(800)})<br>"
            f"twice 0: Hostile Corp ({_d(50)} → {_d(10)})")

    def test_exclude_current(self):
        result = self.assert_paths_agree(self._filter(include_current=False))
        # Currently in Hostile, never before: a real fail, not no data.
        self.assertEqual(result[self.u_current.id],
                         {"message": "", "check": False})
        self.assertTrue(result[self.u_past.id]["check"])
        self.assertTrue(result[self.u_recent.id]["check"])

    def test_look_back_window_uses_overlap(self):
        result = self.assert_paths_agree(self._filter(look_back_days=90))
        self.assertEqual(self.checks(result), {
            # Left 200d ago: outside the window.
            "past": False,
            # Joined 400d ago but left 20d ago: overlaps the window.
            "recent": True,
            # Joined 100d ago and still there: overlaps the window.
            "current": True,
            "alt": False, "clean": False,
            # The 50d->10d stint overlaps, the 900d->800d one doesn't.
            "twice": True,
            "nohistory": False, "nochars": False, "nomain": False})
        self.assertEqual(result[self.u_twice.id]["message"],
                         f"twice 0: Hostile Corp ({_d(50)} → {_d(10)})")

    def test_window_without_current(self):
        result = self.assert_paths_agree(
            self._filter(look_back_days=90, include_current=False))
        self.assertFalse(result[self.u_current.id]["check"])
        self.assertTrue(result[self.u_recent.id]["check"])

    def test_window_edge(self):
        # recent left Hostile 20 days ago.
        result = self._filter(look_back_days=21).audit_filter([self.u_recent])
        self.assertTrue(result[self.u_recent.id]["check"])
        result = self._filter(look_back_days=19).audit_filter([self.u_recent])
        self.assertFalse(result[self.u_recent.id]["check"])

    def test_any_listed_corp(self):
        result = self.assert_paths_agree(
            self._filter([self.hostile, self.hostile2]))
        self.assertTrue(result[self.u_alt.id]["check"])
        self.assertEqual(result[self.u_alt.id]["message"],
                         f"alt 1: Hostile Two ({_d(300)} → {_d(250)})")

    def test_scope(self):
        corps = [self.hostile, self.hostile2]
        result = self.assert_paths_agree(
            self._filter(corps, character_scope="main"))
        self.assertFalse(result[self.u_alt.id]["check"])
        self.assertTrue(result[self.u_past.id]["check"])

        result = self.assert_paths_agree(
            self._filter(corps, character_scope="alts"))
        self.assertTrue(result[self.u_alt.id]["check"])
        # Only a main, so no alt in scope: no data.
        self.assertEqual(result[self.u_past.id],
                         {"message": "No Corp History", "check": False})
        # No main, so every character is an alt.
        self.assertTrue(result[self.u_nomain.id]["check"])

        _filter = self._filter(corps)
        _filter.corps_filter.add(self.corp2)  # characters now in Other Corp
        result = self.assert_paths_agree(_filter)
        self.assertTrue(result[self.u_alt.id]["check"])
        self.assertEqual(result[self.u_past.id]["message"], "No Corp History")

    def test_reversed(self):
        result = self.assert_paths_agree(self._filter(reversed_logic=True))
        self.assertEqual(self.checks(result), {
            "past": False, "recent": False, "current": False, "alt": True,
            "clean": True, "twice": False,
            # No history always fails, even reversed.
            "nohistory": False, "nochars": False, "nomain": False})

    def test_no_history(self):
        for reversed_logic in (False, True):
            result = self._filter(reversed_logic=reversed_logic).audit_filter(
                self._users())
            for user in (self.u_nohistory, self.u_nochars):
                self.assertEqual(
                    result[user.id],
                    {"message": "No Corp History", "check": False},
                    (user.username, reversed_logic))

    def test_unconfigured_fails_everyone(self):
        for reversed_logic in (False, True):
            result = self.assert_paths_agree(
                self._filter(corps=[], reversed_logic=reversed_logic))
            self.assertFalse(any(self.checks(result).values()))
            self.assertEqual(result[self.u_past.id]["message"],
                             "No Corp History")

    def test_unsaved_instance(self):
        # Unsaved filters have no corporations, so everyone is no data.
        result = ct_models.CorporationHistoryFilter(
            name="x", description="y").audit_filter([self.u_past])
        self.assertFalse(result[self.u_past.id]["check"])


class TestCorporationHistoryRegistration(TestCase):

    def test_registered_with_secure_groups(self):
        # AA Example App
        from corptools.auth_hooks import filters
        self.assertIn(ct_models.CorporationHistoryFilter, filters())

    def test_admin_searches_corporations(self):
        # AA Example App
        from corptools.admin import CorporationHistoryFilterAdmin
        model_admin = CorporationHistoryFilterAdmin(
            ct_models.CorporationHistoryFilter, admin.site)
        self.assertIn("corporations", model_admin.autocomplete_fields)
        self.assertIn("corps_filter", model_admin.autocomplete_fields)
        self.assertIn("alliances_filter", model_admin.filter_horizontal)
