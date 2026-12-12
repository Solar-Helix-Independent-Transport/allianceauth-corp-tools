# Standard Library
from datetime import timedelta
from unittest.mock import patch

# Django
from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

# Alliance Auth
from allianceauth.authentication.models import CharacterOwnership
from allianceauth.eveonline.models import EveCharacter, EveCorporationInfo
from allianceauth.tests.auth_utils import AuthUtils

# AA Example App
from corptools import app_settings
from corptools import models as ct_models


def _ts(days_ago):
    return (timezone.now() - timedelta(days=days_ago)).isoformat()


FRESH = 0
STALE = app_settings.CT_CHAR_MAX_INACTIVE_DAYS + 5

# Names of characters FullyLoadedFilter should treat as active. Patching
# is_active keeps these tests independent of which modules a site enables.
ACTIVE = {"loaded 0", "loaded 1", "partial 0", "stale 0", "corp2 0"}


def _fake_is_active(audit, *args, **kwargs):
    return audit.character.character_name in ACTIVE


class AuditLoadedFixtures(TestCase):
    """
    Users (first character is the main):
      loaded  - two characters, both active, skills+assets fresh
      partial - main active + fresh, alt inactive with assets missing
      stale   - main active but skills+assets stale
      noaudit - one character with no CharacterAudit
      nochars - owns no characters at all
      corp2   - main in corp 2, active + fresh; alt in corp 1 with no audit
    """

    @classmethod
    def setUpTestData(cls):
        cls.corp1 = EveCorporationInfo.objects.create(
            corporation_id=501, corporation_name="Corp One",
            corporation_ticker="ONE", member_count=1)
        cls.corp2 = EveCorporationInfo.objects.create(
            corporation_id=502, corporation_name="Corp Two",
            corporation_ticker="TWO", member_count=1)
        cls._next_id = 5000

        fresh = {"skills": _ts(FRESH), "assets": _ts(FRESH)}
        cls.u_loaded = cls._user("loaded", [(501, fresh), (501, fresh)])
        cls.u_partial = cls._user(
            "partial", [(501, fresh), (501, {"skills": _ts(FRESH)})])
        cls.u_stale = cls._user(
            "stale", [(501, {"skills": _ts(STALE), "assets": _ts(STALE)})])
        cls.u_noaudit = cls._user("noaudit", [(501, None)])
        cls.u_nochars = AuthUtils.create_user("al_nochars")
        cls.u_corp2 = cls._user("corp2", [(502, fresh), (501, None)])

    @classmethod
    def _user(cls, name, chars):
        """chars: [(corp_id, update_timestamps or None for no audit)]"""
        user = AuthUtils.create_user(f"al_{name}")
        for i, (cid, timestamps) in enumerate(chars):
            corp = cls.corp1 if cid == 501 else cls.corp2
            cls._next_id += 1
            char = EveCharacter.objects.create(
                character_id=cls._next_id, character_name=f"{name} {i}",
                corporation_id=cid, corporation_name=corp.corporation_name,
                corporation_ticker=corp.corporation_ticker)
            CharacterOwnership.objects.create(
                user=user, character=char, owner_hash=f"al{cls._next_id}")
            if i == 0:
                user.profile.main_character = char
                user.profile.save()
            if timestamps is not None:
                ct_models.CharacterAudit.objects.create(
                    character=char, update_timestamps=timestamps)
        return user

    def _users(self):
        return User.objects.filter(username__startswith="al_")

    def assert_paths_agree(self, _filter):
        """secure groups (process_filter) and auth reports must match."""
        bulk = _filter.audit_filter(self._users())
        for user in self._users():
            self.assertEqual(_filter.process_filter(user),
                             bulk[user.id]["check"], user.username)
        return bulk


@patch.object(ct_models.CharacterAudit, "is_active", _fake_is_active)
class TestFullyLoadedFilter(AuditLoadedFixtures):

    def _filter(self, **kwargs):
        return ct_models.FullyLoadedFilter.objects.create(
            name="Loaded", description="Audit loaded", **kwargs)

    def test_results(self):
        result = self.assert_paths_agree(self._filter())
        self.assertEqual(result[self.u_loaded.id],
                         {"message": "All Characters Loaded", "check": True})
        self.assertEqual(result[self.u_partial.id],
                         {"message": "partial 1", "check": False})
        self.assertEqual(result[self.u_stale.id],
                         {"message": "All Characters Loaded", "check": True})
        self.assertEqual(result[self.u_noaudit.id],
                         {"message": "noaudit 0", "check": False})
        self.assertEqual(result[self.u_corp2.id],
                         {"message": "corp2 1", "check": False})

    def test_reversed(self):
        result = self.assert_paths_agree(self._filter(reversed_logic=True))
        self.assertFalse(result[self.u_loaded.id]["check"])
        self.assertTrue(result[self.u_partial.id]["check"])
        self.assertTrue(result[self.u_noaudit.id]["check"])
        self.assertEqual(result[self.u_partial.id]["message"], "partial 1")

    def test_count_message_only(self):
        result = self._filter(count_message_only=True).audit_filter(
            self._users())
        self.assertEqual(result[self.u_partial.id],
                         {"message": 1, "check": False})
        self.assertEqual(result[self.u_loaded.id]["message"],
                         "All Characters Loaded")

    def test_lists_every_failing_character(self):
        user = self._user("twobad", [(501, None), (501, None)])
        result = self._filter().audit_filter([user])
        self.assertEqual(
            sorted(result[user.id]["message"].split(", ")),
            ["twobad 0", "twobad 1"])

    # Deliberate change: no characters used to pass in secure groups and
    # fail in auth reports (or pass there too when reversed).
    def test_no_characters_always_fails(self):
        for reversed_logic in (False, True):
            result = self.assert_paths_agree(
                self._filter(reversed_logic=reversed_logic))
            self.assertEqual(result[self.u_nochars.id],
                             {"message": "No Characters", "check": False},
                             reversed_logic)

    def test_scope_main_only(self):
        result = self._filter(character_scope="main").audit_filter(
            self._users())
        self.assertTrue(result[self.u_partial.id]["check"])
        self.assertTrue(result[self.u_corp2.id]["check"])

    def test_scope_alts_only(self):
        result = self._filter(character_scope="alts").audit_filter(
            self._users())
        self.assertFalse(result[self.u_partial.id]["check"])
        # Only a main, so nothing in scope: no data, which always fails.
        self.assertEqual(result[self.u_stale.id],
                         {"message": "No Characters", "check": False})

    def test_corp_scope(self):
        _filter = self._filter()
        _filter.corps_filter.add(self.corp2)
        result = _filter.audit_filter(self._users())
        self.assertEqual(result[self.u_corp2.id],
                         {"message": "All Characters Loaded", "check": True})
        self.assertEqual(result[self.u_loaded.id]["check"], False)

    def test_unsaved_instance(self):
        # allianceauth-fat-filters builds this filter without saving it.
        result = ct_models.FullyLoadedFilter(
            name="fl", description="fl").audit_filter([self.u_partial])
        self.assertEqual(result[self.u_partial.id],
                         {"message": "partial 1", "check": False})


class TestUpdateSectionFilter(AuditLoadedFixtures):

    def _filter(self, **kwargs):
        kwargs.setdefault("sections", ["skills", "assets"])
        return ct_models.UpdateSectionFilter.objects.create(
            name="Sections", description="Sections loaded", **kwargs)

    def test_results(self):
        result = self.assert_paths_agree(self._filter())
        self.assertEqual(result[self.u_loaded.id],
                         {"message": "All Sections Loaded", "check": True})
        self.assertEqual(result[self.u_partial.id],
                         {"message": "partial 1", "check": False})
        self.assertEqual(result[self.u_stale.id],
                         {"message": "stale 0", "check": False})
        self.assertEqual(result[self.u_noaudit.id],
                         {"message": "noaudit 0", "check": False})
        self.assertEqual(result[self.u_corp2.id],
                         {"message": "corp2 1", "check": False})

    def test_reversed(self):
        result = self.assert_paths_agree(self._filter(reversed_logic=True))
        self.assertFalse(result[self.u_loaded.id]["check"])
        self.assertTrue(result[self.u_partial.id]["check"])
        self.assertTrue(result[self.u_stale.id]["check"])

    def test_single_section(self):
        result = self._filter(sections=["skills"]).audit_filter(self._users())
        self.assertTrue(result[self.u_partial.id]["check"])
        self.assertFalse(result[self.u_stale.id]["check"])

    def test_empty_sections_only_needs_an_audit(self):
        result = self._filter(sections=[]).audit_filter(self._users())
        self.assertTrue(result[self.u_stale.id]["check"])
        self.assertFalse(result[self.u_noaudit.id]["check"])

    def test_failing_characters_sorted_and_unique(self):
        user = self._user("zz", [(501, None), (501, None)])
        result = self._filter().audit_filter([user])
        self.assertEqual(result[user.id]["message"], "zz 0, zz 1")

    # Deliberate change: reversed used to pass users with no characters.
    def test_no_characters_always_fails(self):
        for reversed_logic in (False, True):
            result = self.assert_paths_agree(
                self._filter(reversed_logic=reversed_logic))
            self.assertEqual(result[self.u_nochars.id],
                             {"message": "No Characters", "check": False},
                             reversed_logic)

    def test_scope_main_only(self):
        result = self._filter(character_scope="main").audit_filter(
            self._users())
        self.assertTrue(result[self.u_partial.id]["check"])

    def test_corp_scope(self):
        _filter = self._filter()
        _filter.corps_filter.add(self.corp2)
        result = _filter.audit_filter(self._users())
        self.assertTrue(result[self.u_corp2.id]["check"])
        self.assertEqual(result[self.u_noaudit.id],
                         {"message": "No Characters", "check": False})


class TestAuditLoadedRegistration(TestCase):

    def test_registered_with_secure_groups(self):
        # AA Example App
        from corptools.auth_hooks import filters
        self.assertIn(ct_models.FullyLoadedFilter, filters())
        self.assertIn(ct_models.UpdateSectionFilter, filters())
