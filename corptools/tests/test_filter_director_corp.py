# Standard Library
from collections import defaultdict
from datetime import timedelta
from unittest.mock import patch

# Django
from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

# Alliance Auth
from allianceauth.authentication.models import CharacterOwnership
from allianceauth.eveonline.models import (
    EveAllianceInfo,
    EveCharacter,
    EveCorporationInfo,
)
from allianceauth.tests.auth_utils import AuthUtils

# AA Example App
from corptools import app_settings
from corptools import models as ct_models
from corptools.admin import DirectorCorpAuditFilterForm
from corptools.models.filters import FilterResult, UserFilterBase


def _ts(hours_ago):
    return (timezone.now() - timedelta(hours=hours_ago)).isoformat()


class DirectorFixtures(TestCase):
    """
    Corps:
      100 Alpha Corp   - audited, tracking + structures fresh
      200 Bravo Corp   - audited, tracking fresh, structures 48h old
      300 Charlie Corp - no CorporationAudit
      400 Delta Corp   - alliance 10, audited, tracking fresh, structures never
    """

    @classmethod
    def setUpTestData(cls):
        cls.alliance = EveAllianceInfo.objects.create(
            alliance_id=10, alliance_name="Test Alliance 10",
            alliance_ticker="TA10", executor_corp_id=400)

        cls.corps = {}
        for cid, name, alliance in [
            (100, "Alpha Corp", None),
            (200, "Bravo Corp", None),
            (300, "Charlie Corp", None),
            (400, "Delta Corp", cls.alliance),
        ]:
            cls.corps[cid] = EveCorporationInfo.objects.create(
                corporation_id=cid, corporation_name=name,
                corporation_ticker=name[:4].upper(), member_count=1,
                alliance=alliance)

        ct_models.CorporationAudit.objects.create(
            corporation=cls.corps[100],
            update_timestamps={"tracking": _ts(1), "structures": _ts(1)})
        ct_models.CorporationAudit.objects.create(
            corporation=cls.corps[200],
            update_timestamps={"tracking": _ts(1), "structures": _ts(48)})
        ct_models.CorporationAudit.objects.create(
            corporation=cls.corps[400],
            update_timestamps={"tracking": _ts(1)})

        cls._next_char_id = 1000

        cls.u_none = cls._user("none", [(100, False)])
        cls.u_good = cls._user("good", [(100, True)])
        cls.u_mixed = cls._user("mixed", [(100, True), (200, True)])
        cls.u_noaudit = cls._user("noaudit", [(300, True)])
        cls.u_dup = cls._user("dup", [(200, True), (200, True)])
        cls.u_nondir_alt = cls._user("nondiralt", [(100, True), (300, False)])
        cls.u_multi = cls._user("multi", [(300, True), (200, True)])
        cls.u_alliance = cls._user("alliance", [(400, True), (300, True)])
        cls.u_no_audit_char = cls._user("noauditchar", [(300, None)])

    @classmethod
    def _user(cls, name, chars):
        """
        chars: [(corp_id, director)], first entry is the main.
        director None means the character has no CharacterAudit at all.
        """
        user = AuthUtils.create_user(f"dir_{name}")
        for i, (cid, director) in enumerate(chars):
            corp = cls.corps[cid]
            cls._next_char_id += 1
            char_id = cls._next_char_id
            kwargs = {}
            if corp.alliance:
                kwargs = dict(
                    alliance_id=corp.alliance.alliance_id,
                    alliance_name=corp.alliance.alliance_name,
                    alliance_ticker=corp.alliance.alliance_ticker)
            char = EveCharacter.objects.create(
                character_id=char_id, character_name=f"{name} {i}",
                corporation_id=cid, corporation_name=corp.corporation_name,
                corporation_ticker=corp.corporation_ticker, **kwargs)
            CharacterOwnership.objects.create(
                user=user, character=char, owner_hash=f"dir{char_id}")
            if i == 0:
                user.profile.main_character = char
                user.profile.save()
            if director is not None:
                audit = ct_models.CharacterAudit.objects.create(character=char)
                ct_models.CharacterRoles.objects.create(
                    character=audit, director=director)
        return user

    def _filter(self, **kwargs):
        kwargs.setdefault("sections", ["tracking", "structures"])
        return ct_models.DirectorCorpAuditFilter.objects.create(
            name="Director Corps", description="Audit your corps", **kwargs)

    def _all_users(self):
        return User.objects.filter(username__startswith="dir_")


class TestDirectorCorpAuditFilter(DirectorFixtures):

    def test_default_window_and_messages(self):
        result = self._filter().audit_filter(self._all_users())

        self.assertEqual(result[self.u_none.id],
                         {"message": "No Director Corps", "check": True})
        self.assertEqual(result[self.u_no_audit_char.id],
                         {"message": "No Director Corps", "check": True})
        self.assertEqual(result[self.u_good.id],
                         {"message": "All Director Corps Audited", "check": True})
        self.assertEqual(result[self.u_mixed.id],
                         {"message": "Bravo Corp (Structures)", "check": False})
        self.assertEqual(result[self.u_noaudit.id],
                         {"message": "Charlie Corp (No Audit)", "check": False})
        self.assertEqual(
            result[self.u_alliance.id],
            {"message": "Charlie Corp (No Audit), Delta Corp (Structures)",
             "check": False})

    def test_non_director_alt_is_ignored(self):
        result = self._filter().audit_filter(self._all_users())
        self.assertTrue(result[self.u_nondir_alt.id]["check"])

    def test_failing_corps_are_sorted_and_deduplicated(self):
        result = self._filter().audit_filter(self._all_users())
        self.assertEqual(result[self.u_dup.id]["message"],
                         "Bravo Corp (Structures)")
        self.assertEqual(result[self.u_multi.id]["message"],
                         "Bravo Corp (Structures), Charlie Corp (No Audit)")

    def test_all_selected_sections_must_be_fresh(self):
        result = self._filter(sections=["tracking"]).audit_filter(
            self._all_users())
        self.assertTrue(result[self.u_mixed.id]["check"])
        self.assertTrue(result[self.u_dup.id]["check"])
        # No audit still fails whatever sections are picked.
        self.assertFalse(result[self.u_noaudit.id]["check"])

    def test_window_is_configurable(self):
        result = self._filter(max_age_hours=72).audit_filter(self._all_users())
        self.assertTrue(result[self.u_mixed.id]["check"])

        result = self._filter(max_age_hours=12).audit_filter(self._all_users())
        self.assertFalse(result[self.u_mixed.id]["check"])

    def test_missing_section_fails_with_any_window(self):
        # check_date() treats missing as 99 days old, this filter must not.
        _filter = self._filter(sections=["structures"], max_age_hours=100000)
        result = _filter.audit_filter(self._all_users())
        self.assertTrue(result[self.u_mixed.id]["check"])
        self.assertEqual(
            result[self.u_alliance.id]["message"],
            "Charlie Corp (No Audit), Delta Corp (Structures)")

    def test_pass_if_no_director_off(self):
        result = self._filter(pass_if_no_director=False).audit_filter(
            self._all_users())
        self.assertEqual(result[self.u_none.id],
                         {"message": "No Director Corps", "check": False})
        self.assertTrue(result[self.u_good.id]["check"])

    def test_reversed_logic(self):
        result = self._filter(reversed_logic=True).audit_filter(
            self._all_users())
        self.assertFalse(result[self.u_none.id]["check"])
        self.assertFalse(result[self.u_good.id]["check"])
        self.assertTrue(result[self.u_mixed.id]["check"])
        self.assertEqual(result[self.u_mixed.id]["message"],
                         "Bravo Corp (Structures)")

    def test_reversed_logic_with_no_director_fail(self):
        result = self._filter(
            reversed_logic=True, pass_if_no_director=False
        ).audit_filter(self._all_users())
        self.assertTrue(result[self.u_none.id]["check"])

    def test_corps_filter_scope(self):
        _filter = self._filter()
        _filter.corps_filter.add(self.corps[100], self.corps[400])
        result = _filter.audit_filter(self._all_users())

        self.assertTrue(result[self.u_mixed.id]["check"])
        self.assertEqual(result[self.u_noaudit.id]["message"],
                         "No Director Corps")
        self.assertEqual(result[self.u_alliance.id]["message"],
                         "Delta Corp (Structures)")

    def test_alliances_filter_scope(self):
        _filter = self._filter()
        _filter.alliances_filter.add(self.alliance)
        result = _filter.audit_filter(self._all_users())

        self.assertEqual(result[self.u_alliance.id],
                         {"message": "Delta Corp (Structures)", "check": False})
        self.assertEqual(result[self.u_mixed.id]["message"],
                         "No Director Corps")
        self.assertTrue(result[self.u_mixed.id]["check"])

    def test_process_filter_and_process_field_match_audit_filter(self):
        _filter = self._filter()
        users = self._all_users()
        bulk = _filter.audit_filter(users)
        self.assertEqual(_filter.process_field(users), bulk)
        for user in users:
            self.assertEqual(_filter.process_filter(user),
                             bulk[user.id]["check"], user.username)

    def test_admin_form_requires_sections(self):
        data = {
            "name": "x", "description": "y", "max_age_hours": 24,
            "pass_if_no_director": True, "character_scope": "all",
        }
        form = DirectorCorpAuditFilterForm(data={**data, "sections": []})
        self.assertFalse(form.is_valid())
        self.assertIn("sections", form.errors)

        form = DirectorCorpAuditFilterForm(data={**data, "max_age_hours": 0,
                                                 "sections": ["tracking"]})
        self.assertFalse(form.is_valid())
        self.assertIn("max_age_hours", form.errors)

        form = DirectorCorpAuditFilterForm(data={**data,
                                                 "sections": ["tracking"]})
        self.assertTrue(form.is_valid(), form.errors)

    def test_registered_with_secure_groups(self):
        # AA Example App
        from corptools.auth_hooks import filters
        self.assertIn(ct_models.DirectorCorpAuditFilter, filters())

    def test_admin_alliance_picker_avoids_autocomplete(self):
        # AA core's alliance autocomplete is broken (searches "ticker"),
        # so the alliance M2M must use a plain filter_horizontal picker.
        # Django
        from django.contrib import admin
        from django.contrib.admin.widgets import (
            AutocompleteSelectMultiple,
            FilteredSelectMultiple,
        )
        from django.test import RequestFactory

        # AA Example App
        from corptools.admin import (
            DirectorCorpAuditFilterAdmin,
            rolesFilterAdmin,
        )

        request = RequestFactory().get("/")
        request.user = User.objects.create_superuser("dir_admin", "", "pw")
        for admin_cls, model in [
            (DirectorCorpAuditFilterAdmin, ct_models.DirectorCorpAuditFilter),
            (rolesFilterAdmin, ct_models.Rolefilter),
        ]:
            form = admin_cls(model, admin.site).get_form(request)()
            alliances = form.fields["alliances_filter"].widget.widget
            corps = form.fields["corps_filter"].widget.widget
            self.assertIsInstance(alliances, FilteredSelectMultiple)
            self.assertIsInstance(corps, AutocompleteSelectMultiple)


class TestScopedFilterBase(DirectorFixtures):
    """
    ScopedFilterBase behaviour, exercised through DirectorCorpAuditFilter.
    u_mixed: main in Alpha (fresh), alt in Bravo (stale structures).
    """

    def _disabled_module(self):
        return (
            patch.object(ct_models.DirectorCorpAuditFilter,
                         "required_modules", ("CT_CHAR_MAIL_MODULE",)),
            patch.object(app_settings, "CT_CHAR_MAIL_MODULE", False),
        )

    def test_scope_main_only(self):
        result = self._filter(character_scope="main").audit_filter(
            self._all_users())
        self.assertEqual(result[self.u_mixed.id],
                         {"message": "All Director Corps Audited", "check": True})

    def test_scope_alts_only(self):
        result = self._filter(character_scope="alts").audit_filter(
            self._all_users())
        self.assertEqual(result[self.u_mixed.id],
                         {"message": "Bravo Corp (Structures)", "check": False})
        # Only the main is a director, so no alt is in scope.
        self.assertEqual(result[self.u_nondir_alt.id],
                         {"message": "No Director Corps", "check": True})

    def test_scope_without_main_character(self):
        user = self._user("nomain", [(300, True)])
        user.profile.main_character = None
        user.profile.save()

        alts = self._filter(character_scope="alts").audit_filter([user])
        self.assertEqual(alts[user.id]["message"], "Charlie Corp (No Audit)")

        main = self._filter(character_scope="main").audit_filter([user])
        self.assertEqual(main[user.id]["message"], "No Director Corps")

    def test_scope_combines_with_corp_filter(self):
        _filter = self._filter(character_scope="alts")
        _filter.corps_filter.add(self.corps[100])
        result = _filter.audit_filter(self._all_users())
        # Bravo alt is out of corp scope, Alpha main is out of alt scope.
        self.assertEqual(result[self.u_mixed.id]["message"],
                         "No Director Corps")

    def test_accepts_queryset_list_and_single_user(self):
        _filter = self._filter()
        from_qs = _filter.audit_filter(self._all_users())
        from_list = _filter.audit_filter(list(self._all_users()))
        self.assertEqual(from_qs, from_list)
        self.assertEqual(_filter.audit_filter([self.u_mixed])[self.u_mixed.id],
                         from_qs[self.u_mixed.id])

    def test_module_disabled_always_fails(self):
        for reversed_logic in (False, True):
            _filter = self._filter(reversed_logic=reversed_logic)
            p1, p2 = self._disabled_module()
            with p1, p2:
                result = _filter.audit_filter(self._all_users())
            for user in (self.u_mixed, self.u_good, self.u_none):
                self.assertEqual(
                    result[user.id],
                    {"message": "Module Disabled", "check": False},
                    (user.username, reversed_logic))

    def test_hook_skips_filters_with_disabled_modules(self):
        # AA Example App
        from corptools.auth_hooks import filters
        with patch.object(ct_models.DirectorCorpAuditFilter,
                          "required_modules", ("CT_CHAR_MAIL_MODULE",)):
            with patch.object(app_settings, "CT_CHAR_MAIL_MODULE", False):
                self.assertNotIn(ct_models.DirectorCorpAuditFilter, filters())
            with patch.object(app_settings, "CT_CHAR_MAIL_MODULE", True):
                self.assertIn(ct_models.DirectorCorpAuditFilter, filters())
        # Filters not built on the base are always registered.
        self.assertIn(ct_models.Rolefilter, filters())

    def test_no_data_always_fails(self):
        for reversed_logic in (False, True):
            _filter = self._filter(reversed_logic=reversed_logic)
            with patch.object(
                ct_models.DirectorCorpAuditFilter, "evaluate",
                return_value={
                    self.u_good.id: FilterResult(None, "Token Expired")},
            ):
                result = _filter.audit_filter([self.u_good, self.u_none])
            # Explicit no data keeps its message, a missing user gets the
            # default one, and both fail whichever way the logic points.
            self.assertEqual(result[self.u_good.id],
                             {"message": "Token Expired", "check": False})
            self.assertEqual(result[self.u_none.id],
                             {"message": "No Data", "check": False})

    def test_no_director_is_a_real_result_not_no_data(self):
        # Reversed inverts "No Director Corps" because it isn't no data.
        result = self._filter(reversed_logic=True).audit_filter(
            [self.u_none])
        self.assertEqual(result[self.u_none.id],
                         {"message": "No Director Corps", "check": False})
        result = self._filter(
            reversed_logic=True, pass_if_no_director=False
        ).audit_filter([self.u_none])
        self.assertEqual(result[self.u_none.id],
                         {"message": "No Director Corps", "check": True})

    def test_process_filter_fails_closed_on_error(self):
        _filter = self._filter()
        with patch.object(ct_models.DirectorCorpAuditFilter, "evaluate",
                          side_effect=RuntimeError("boom")):
            self.assertFalse(_filter.process_filter(self.u_good))

    def test_base_defaults(self):
        # AA Example App
        from corptools.models.filters import ScopedFilterBase
        names = {f.name for f in ScopedFilterBase._meta.get_fields()}
        self.assertNotIn("no_data_pass", names)
        self.assertTrue(self._filter().pass_if_no_director)
        self.assertFalse(self._filter().reversed_logic)
        self.assertEqual(self._filter().character_scope, "all")

    def test_unsaved_instance_works(self):
        # allianceauth-fat-filters builds filters in code without saving.
        unsaved = ct_models.DirectorCorpAuditFilter(
            name="x", description="y", sections=["tracking", "structures"])
        self.assertIsNone(unsaved.pk)
        self.assertEqual(unsaved.audit_filter(self._all_users()),
                         self._filter().audit_filter(self._all_users()))


class _CharacterCountFilter(UserFilterBase):
    """Test-only filter: passes users with at least min_chars characters."""
    min_chars = 2

    class Meta:
        app_label = "corptools"
        managed = False

    def evaluate(self, users):
        counts = defaultdict(int)
        for uid in CharacterOwnership.objects.filter(
                user__in=users).values_list("user_id", flat=True):
            counts[uid] += 1
        return {uid: FilterResult(n >= self.min_chars, f"{n} characters")
                for uid, n in counts.items()}


class TestUserFilterBase(DirectorFixtures):
    """The unscoped base, used unsaved the way other apps build filters."""

    def test_has_no_scope_fields(self):
        names = {f.name for f in _CharacterCountFilter._meta.get_fields()}
        self.assertNotIn("no_data_pass", names)
        self.assertIn("reversed_logic", names)
        self.assertNotIn("character_scope", names)
        self.assertNotIn("corps_filter", names)

    def test_results_and_no_data(self):
        nochars = AuthUtils.create_user("dir_nochars")
        result = _CharacterCountFilter(name="x", description="y").audit_filter(
            [self.u_good, self.u_mixed, nochars])
        self.assertEqual(result[self.u_good.id],
                         {"message": "1 characters", "check": False})
        self.assertEqual(result[self.u_mixed.id],
                         {"message": "2 characters", "check": True})
        self.assertEqual(result[nochars.id],
                         {"message": "No Data", "check": False})

    def test_reversed_never_passes_no_data(self):
        nochars = AuthUtils.create_user("dir_nochars")
        _filter = _CharacterCountFilter(
            name="x", description="y", reversed_logic=True)
        result = _filter.audit_filter([self.u_good, self.u_mixed, nochars])
        self.assertTrue(result[self.u_good.id]["check"])
        self.assertFalse(result[self.u_mixed.id]["check"])
        self.assertFalse(result[nochars.id]["check"])

    def test_process_filter_and_field(self):
        _filter = _CharacterCountFilter(name="x", description="y")
        self.assertTrue(_filter.process_filter(self.u_mixed))
        self.assertFalse(_filter.process_filter(self.u_good))
        self.assertEqual(_filter.process_field([self.u_mixed]),
                         _filter.audit_filter([self.u_mixed]))

    def test_module_disabled(self):
        _filter = _CharacterCountFilter(name="x", description="y")
        with patch.object(_CharacterCountFilter, "required_modules",
                          ("CT_CHAR_MAIL_MODULE",)), \
                patch.object(app_settings, "CT_CHAR_MAIL_MODULE", False):
            self.assertFalse(_CharacterCountFilter.is_available())
            result = _filter.audit_filter([self.u_mixed])
        self.assertEqual(result[self.u_mixed.id],
                         {"message": "Module Disabled", "check": False})
